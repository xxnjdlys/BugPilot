"""iOS 安装包预览：按端登记、隔离构建、断网签名/描述文件校验与无线 OTA 安装短期令牌。

与微信小程序和 Android 预览并存：每个问题在每个构建端至多一个排队、构建或就绪的运行，
停止、重建与清理只作用于所选的端。管理员也可以在发布复测时附上一份已签名的 `.ipa`
（须使用 Development、Ad Hoc 或 Enterprise 描述文件签名，App Store 分发包不支持真机直装）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath
import plistlib
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

from .. import db, detect, host, isolation, notify, projects, repair
from ..models import BuildPreview, IosPreview, IosProject
from . import android, shared, wechat
from .shared import Cancelled, PreviewError

BUILDER = "ios"
NAME = "iOS"
ACTIVE = ("queued", "building", "uploading", "ready")
ORIGIN_LABEL = {"auto": "修复后自动构建", "manual": "管理员手动"}
OTA_METHODS = ("development", "ad-hoc", "enterprise")
EXPORT_METHOD_LABELS = {
    "development": "Development",
    "ad-hoc": "Ad Hoc",
    "enterprise": "Enterprise",
}
BUNDLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*(?:\.[A-Za-z0-9][A-Za-z0-9-]*)+")
MAX_IPA = 512 * 1024 * 1024
MAX_IPA_ENTRIES = 40_000
MAX_IPA_UNPACKED_FILE = 512 * 1024 * 1024
MAX_IPA_UNPACKED_TOTAL = 1536 * 1024 * 1024
STAGED_SECONDS = 24 * 3600
OTA_TOKEN_SECONDS = 300
INSPECT_TIMEOUT = 120

WORKER = "ios-worker"
RUN_SECONDS = 2400
INSTALL_SECONDS, BUILD_SECONDS = 900, 1500
SOURCE_FILES, SOURCE_FILE, SOURCE_TOTAL = 20000, 32 * 1024 * 1024, 256 * 1024 * 1024

IOS_CONTROL = re.compile(
    r"(?:^|/)(?:Podfile|Podfile\.lock|[^/]+\.podspec|Info\.plist|[^/]+\.entitlements|"
    r"ExportOptions[^/]*\.plist)$"
    r"|(?:^|/)[^/]+\.xcodeproj(?:/|$)"
    r"|(?:^|/)[^/]+\.xcworkspace(?:/|$)"
    r"|(?:^|/)(?:scripts|native)/"
)
_TEAM_ID_RE = re.compile(r"^TeamIdentifier=(?!not set\b)([A-Za-z0-9._-]+)$", re.M)
_CERT_DIGEST_RE = re.compile(
    r"(?:Certificate SHA-256|SHA-256 digest):\s*([0-9a-fA-F]{64})", re.I
)
_guard = shared.Guard(lambda: shared.previews_root() / "ios", WORKER)


def config(conn: sqlite3.Connection, pid: str):
    return conn.execute(
        "SELECT * FROM build_configs WHERE project_id=? AND platform=?",
        (pid, BUILDER),
    ).fetchone()


def is_configured(cfg) -> bool:
    """A bare row without `package_name` (Bundle ID) is a reserved placeholder slot."""
    return bool(cfg is not None and cfg["package_name"])


def enabled(conn: sqlite3.Connection, pid: str) -> bool:
    row = config(conn, pid)
    return bool(row and row["enabled"] and is_configured(row))


def _repos(conn, pid: str) -> list[dict]:
    row = conn.execute("SELECT repos FROM projects WHERE id=?", (pid,)).fetchone()
    return json.loads(row["repos"]) if row else []


def _latest_repair(conn, pid: str, number: int):
    return conn.execute(
        "SELECT * FROM runs WHERE project_id=? AND number=? AND result='modified' "
        "ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()


def project_info(conn, row, repos: list) -> IosProject:
    """Admin-facing switches and readiness; members get None from db.project()."""
    single = len(repos) == 1
    value = IosProject(single_repo=single)
    cfg = config(conn, row["id"])
    if is_configured(cfg):
        value.configured = True
        value.enabled = bool(cfg["enabled"])
        value.auto_build = bool(cfg["auto_build"])
        value.bundle_id = cfg["package_name"]
        value.build_ready = bool(cfg["command"])
        value.restore = shared.listed_json(cfg["restore"])
        value.watch = shared.listed_json(cfg["watch"])
    value.reasons = [] if single else ["iOS 预览仅支持单仓库项目"]
    return value


def views(conn, pid: str, number: int | None) -> list[BuildPreview]:
    """Return the iOS platform view for an issue, or the project when number is None."""
    cfg = config(conn, pid)
    if cfg is None:
        return []
    if not is_configured(cfg):
        if not cfg["enabled"]:
            return []
        return [
            BuildPreview(
                platform=BUILDER,
                enabled=bool(cfg["enabled"]),
                auto=bool(cfg["auto_build"]),
                status="idle",
                run_id=None,
                error="",
                reserved=True,
            )
        ]

    run = conn.execute(
        "SELECT r.id, r.result, r.error, r.stage, b.step, b.origin, i.label, "
        "i.version_name, i.build_number, i.size, i.sha256, i.bundle_id, i.team_id, "
        "i.cert_sha256, i.export_method, i.device_count, i.profile_expires_at, "
        "i.ready_at, i.removed_at FROM runs r "
        "LEFT JOIN build_runs b ON b.run_id=r.id LEFT JOIN ipas i ON i.run_id=r.id "
        "WHERE r.project_id=? AND r.number IS ? AND ("
        "(r.stage='build' AND b.platform='ios') OR (r.stage='release' AND i.run_id IS NOT NULL)) "
        "ORDER BY r.id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    detail = None
    status = "idle"
    if run and run["stage"] == "release":
        live = run["result"] == "released" and not run["removed_at"]
        status = "ready" if live else "stopped"
        method = (
            run["export_method"]
            if run["export_method"] in OTA_METHODS
            else "development"
        )
        detail = IosPreview(
            source="upload",
            label=run["label"],
            version_name=run["version_name"],
            build_number=run["build_number"],
            size=run["size"],
            sha256=run["sha256"],
            bundle_id=run["bundle_id"],
            team_id=run["team_id"],
            cert_sha256=run["cert_sha256"],
            export_method=method,
            device_count=run["device_count"],
            profile_expires_at=run["profile_expires_at"],
            ready_at=run["ready_at"],
            download_url=f"/api/projects/{pid}/runs/{run['id']}/ipa" if live else "",
            qr_url=f"/api/projects/{pid}/runs/{run['id']}/ipa/qr.png" if live else "",
        )
    elif run:
        status = run["result"]
        origin_val = run["origin"] if run["origin"] in ORIGIN_LABEL else "manual"
        detail = IosPreview(step=run["step"], origin=origin_val)
        if run["ready_at"] and not run["removed_at"]:
            method = (
                run["export_method"]
                if run["export_method"] in OTA_METHODS
                else "development"
            )
            detail = IosPreview(
                step=run["step"],
                origin=origin_val,
                source="build",
                label=run["label"],
                version_name=run["version_name"],
                build_number=run["build_number"],
                size=run["size"],
                sha256=run["sha256"],
                bundle_id=run["bundle_id"],
                team_id=run["team_id"],
                cert_sha256=run["cert_sha256"],
                export_method=method,
                device_count=run["device_count"],
                profile_expires_at=run["profile_expires_at"],
                ready_at=run["ready_at"],
                download_url=f"/api/projects/{pid}/runs/{run['id']}/ipa",
                qr_url=f"/api/projects/{pid}/runs/{run['id']}/ipa/qr.png",
            )
    if not cfg["enabled"] and status != "ready":
        return []
    return [
        BuildPreview(
            platform=BUILDER,
            enabled=bool(cfg["enabled"]),
            auto=bool(cfg["auto_build"]),
            status=status,
            run_id=run["id"] if run else None,
            error=run["error"] if run else "",
            reserved=False,
            ios=detail,
        )
    ]


def label(run_id: int) -> str:
    return f"iOS 预览 #{run_id}"


def enqueue(
    conn,
    pid: str,
    number: int,
    *,
    platform: str = BUILDER,
    origin: str,
    actor: str,
    retire: list[Path] | None = None,
) -> int | None:
    """Persist a queued iOS build run inside the caller's write transaction."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise PreviewError("隔离预览副本内不能构建安装包")
    if platform != BUILDER:
        raise PreviewError("不支持的构建端")
    cfg = config(conn, pid)
    if cfg is not None and not is_configured(cfg):
        raise PreviewError(
            "iOS 预览尚未支持构建：请先在 Mac 上用 bugpilot ios set 登记 Bundle ID 与签名证书"
        )
    if not cfg or not cfg["enabled"]:
        raise PreviewError("项目未启用 iOS 预览")
    if not cfg["command"]:
        raise PreviewError(
            "项目未登记构建命令，请先在 Mac 上用 bugpilot ios set --build-command 登记"
        )
    if origin == "auto" and not cfg["auto_build"]:
        return None
    repos = _repos(conn, pid)
    if len(repos) != 1:
        raise PreviewError("iOS 预览仅支持单仓库项目")
    bug = conn.execute(
        "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()
    states = ("modified",) if origin == "auto" else ("modified", "retest")
    if not bug or bug["status"] not in states:
        raise PreviewError("只有已修改或待复测的 Bug 可以构建安装包")
    run = _latest_repair(conn, pid, number)
    commits = json.loads(run["commits"]) if run else []
    fix = repair.commit_oid(commits[0], repos[0]["name"]) if len(commits) == 1 else ""
    if not run or not fix or not run["branch"].startswith("bugpilot/"):
        raise PreviewError("找不到唯一的修复提交")
    now = db.now()
    old = conn.execute(
        "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.project_id=? AND r.number=? AND b.platform='ios' "
        "AND r.result IN ('queued','building','uploading','ready')",
        (pid, number),
    ).fetchone()
    if old:
        conn.execute(
            "UPDATE runs SET result='stopped', finished_at=? WHERE id=?",
            (now, old["id"]),
        )
        db.event(
            conn,
            pid,
            number,
            "build",
            actor,
            f"{label(old['id'])} 已被新运行替换",
        )
        removed = _remove(conn, [old["id"]], now)
        if retire is not None:
            retire.extend(removed)
    uploaded_removed = remove_uploads(conn, pid, number)
    if retire is not None:
        retire.extend(uploaded_removed)
    conn.execute(
        "UPDATE bugs SET status='modified', test_version='' "
        "WHERE project_id=? AND number=? AND status='retest'",
        (pid, number),
    )
    detail = f"{ORIGIN_LABEL[origin]}，提交 {fix[:8]}"
    run_id = conn.execute(
        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,tests,"
        "branch,commits) VALUES(?,?,'build','queued',?,?,?,'[]',?,?)",
        (
            pid,
            number,
            now,
            int(time.time()),
            f"iOS 构建 · 提交 {fix[:8]} · {ORIGIN_LABEL[origin]}",
            run["branch"],
            json.dumps([f"{repos[0]['name']}: {fix}"]),
        ),
    ).lastrowid
    conn.execute(
        "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,?,?)",
        (run_id, BUILDER, origin),
    )
    db.event(
        conn,
        pid,
        number,
        "build",
        actor,
        f"iOS 构建 #{run_id} 已加入队列（{detail}）",
    )
    from ..preview import settle

    settle(conn, pid, number)
    return run_id


def enqueue_auto(
    conn,
    pid: str,
    number: int,
    actor: str = "Worker",
    retire: list[Path] | None = None,
) -> int | None:
    """Inside the transaction that records a finished repair; touches Git only when `--watch` is set."""
    cfg = config(conn, pid)
    watch = shared.listed_json(cfg["watch"]) if cfg else []
    if (
        is_configured(cfg)
        and cfg["enabled"]
        and cfg["auto_build"]
        and cfg["command"]
        and watch
    ):
        repos = _repos(conn, pid)
        bug = conn.execute(
            "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
        ).fetchone()
        run = _latest_repair(conn, pid, number) if len(repos) == 1 else None
        commits = json.loads(run["commits"]) if run else []
        fix = (
            repair.commit_oid(commits[0], repos[0]["name"])
            if len(repos) == 1 and len(commits) == 1
            else ""
        )
        if (
            len(repos) == 1
            and bug
            and bug["status"] == "modified"
            and run
            and fix
            and run["branch"].startswith("bugpilot/")
        ):
            changed = shared.changed_files(Path(repos[0]["path"]), fix)
            if changed is not None and not shared.matches_watch(changed, watch):
                db.event(
                    conn,
                    pid,
                    number,
                    "build",
                    actor,
                    f"已跳过 iOS 自动构建：本次修复未改动监听路径（{'、'.join(watch)}）",
                )
                return None
    try:
        return enqueue(conn, pid, number, origin="auto", actor=actor, retire=retire)
    except PreviewError:
        return None


def stop_run(
    conn, pid: str, number: int | None, run_id: int, outcome: str, actor: str
) -> list[Path]:
    conn.execute(
        "UPDATE runs SET result='stopped', finished_at=? WHERE id=? "
        "AND result IN ('queued','building','uploading','ready')",
        (db.now(), run_id),
    )
    row = conn.execute(
        "SELECT r.commits FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=? AND b.platform='ios'",
        (run_id,),
    ).fetchone()
    if row and number is not None:
        commits = json.loads(row["commits"])
        short = repair.commit_oid(commits[0])[:8] if commits else ""
        db.event(
            conn,
            pid,
            number,
            "build",
            actor,
            f"{label(run_id)}（提交 {short}）{outcome}",
        )
    return _remove(conn, [run_id], db.now())


def _has_offered(conn, pid: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM ipas i JOIN runs r ON r.id=i.run_id "
            "WHERE r.project_id=? AND i.removed_at='' LIMIT 1",
            (pid,),
        ).fetchone()
        is not None
    )


def pending(conn, pid: str | None = None) -> list[int]:
    sql = (
        "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE b.platform='ios' AND r.result IN ('queued','building','uploading')"
    )
    args: tuple = ()
    if pid:
        sql += " AND r.project_id=?"
        args = (pid,)
    return [row[0] for row in conn.execute(sql + " ORDER BY r.id", args)]


def cancel_pending(
    conn, pid: str, *, origin: str | None, reason: str, actor: str
) -> list[int]:
    sql = (
        "SELECT r.id, r.number FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.project_id=? AND r.stage='build' AND b.platform='ios' "
        "AND r.result IN ('queued','building','uploading')"
    )
    args: tuple = (pid,)
    if origin:
        sql += " AND b.origin=?"
        args = (pid, origin)
    stopped = []
    for row in conn.execute(sql, args).fetchall():
        conn.execute(
            "UPDATE runs SET result='stopped', finished_at=?, error=? WHERE id=?",
            (db.now(), reason, row["id"]),
        )
        if row["number"] is not None:
            db.event(
                conn,
                pid,
                row["number"],
                "build",
                actor,
                f"{label(row['id'])} 已取消：{reason}",
            )
        stopped.append(row["id"])
    return stopped


def set_enabled(conn, pid: str, value: bool, actor: str) -> None:
    cfg = config(conn, pid)
    if value:
        if not is_configured(cfg):
            raise PreviewError("请先在 Mac 上用命令行登记 Bundle ID 与签名证书")
        if project_info(conn, {"id": pid}, _repos(conn, pid)).reasons:
            raise PreviewError("iOS 预览仅支持单仓库项目")
        conn.execute(
            "UPDATE build_configs SET enabled=1, updated_at=? WHERE project_id=? AND platform=?",
            (db.now(), pid, BUILDER),
        )
        return
    if cfg is not None and cfg["enabled"]:
        conn.execute(
            "UPDATE build_configs SET enabled=0, updated_at=? WHERE project_id=? AND platform=?",
            (db.now(), pid, BUILDER),
        )
        cancel_pending(
            conn, pid, origin=None, reason="项目已停用 iOS 预览", actor=actor
        )


def set_auto_build(conn, pid: str, value: bool, actor: str) -> None:
    cfg = config(conn, pid)
    if not is_configured(cfg) or not cfg["enabled"]:
        raise PreviewError("请先启用 iOS 预览")
    conn.execute(
        "UPDATE build_configs SET auto_build=?, updated_at=? WHERE project_id=? AND platform=?",
        (int(value), db.now(), pid, BUILDER),
    )
    if not value:
        cancel_pending(
            conn, pid, origin="auto", reason="已关闭修复后自动构建", actor=actor
        )


# ---- 安装包：断网签名与描述文件校验、上传暂存、OTA 短期令牌与清理 ------------------------------------


def root() -> Path:
    folder = db.home() / "ipas"
    shared.private_dir(folder)
    return folder


def ipa_path(run_id: int) -> Path:
    return root() / f"{run_id}.ipa"


def staged_path(token: str) -> Path:
    return root() / f"staged-{token}.ipa"


def discard(paths: list[Path]) -> None:
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


def tools() -> tuple[Path, Path]:
    """`(/usr/bin/codesign, /usr/bin/security)` required for offline IPA verification."""
    codesign = Path("/usr/bin/codesign")
    security_cli = Path("/usr/bin/security")
    if not (
        codesign.is_file()
        and os.access(codesign, os.X_OK)
        and security_cli.is_file()
        and os.access(security_cli, os.X_OK)
    ):
        raise PreviewError(
            "缺少校验 iOS 安装包的系统工具：需要 macOS codesign 与 security"
        )
    return codesign.resolve(), security_cli.resolve()


def _safe_extract_ipa(ipa_file: Path, destination: Path) -> Path:
    """Safely unpack `.ipa` into `destination` and return the single `Payload/*.app` bundle."""
    dest_resolved = destination.resolve()
    count = total = 0
    deferred_symlinks: list[tuple[Path, str]] = []
    try:
        with zipfile.ZipFile(ipa_file, "r") as archive:
            infos = archive.infolist()
            if not infos or len(infos) > MAX_IPA_ENTRIES:
                raise PreviewError("iOS 安装包条目为空或超出上限")
            for member in infos:
                raw_name = member.filename
                if (
                    not raw_name
                    or "\\" in raw_name
                    or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_name)
                ):
                    raise PreviewError("iOS 安装包包含不安全路径")
                trimmed = raw_name.rstrip("/")
                if not trimmed:
                    continue
                rel = PurePosixPath(trimmed)
                if rel.is_absolute() or any(
                    part in ("", ".", "..") for part in rel.parts
                ):
                    raise PreviewError("iOS 安装包包含越界路径")
                target = destination.joinpath(*rel.parts)
                unix_mode = (member.external_attr >> 16) & 0xFFFF
                is_link = stat.S_ISLNK(unix_mode)
                if member.is_dir():
                    shared.private_dir(target)
                    continue
                if is_link:
                    if member.file_size > 4096:
                        raise PreviewError("iOS 安装包包含异常符号链接")
                    link_target = archive.read(member).decode("utf-8", "strict")
                    if not link_target or Path(link_target).is_absolute():
                        raise PreviewError("iOS 安装包不允许绝对符号链接")
                    deferred_symlinks.append((target, link_target))
                    continue
                if member.file_size > MAX_IPA_UNPACKED_FILE:
                    raise PreviewError("iOS 安装包内单个文件超过 512 MiB 上限")
                count += 1
                total += member.file_size
                if count > MAX_IPA_ENTRIES or total > MAX_IPA_UNPACKED_TOTAL:
                    raise PreviewError("iOS 安装包解压文件数或总大小超过上限")
                shared.private_dir(target.parent)
                fd = os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                written = 0
                with archive.open(member, "r") as src, open(fd, "wb") as out:
                    while chunk := src.read(1 << 20):
                        written += len(chunk)
                        if written > MAX_IPA_UNPACKED_FILE:
                            raise PreviewError("iOS 安装包实际解压大小超过上限")
                        out.write(chunk)
                exec_bit = bool(unix_mode & 0o111)
                target.chmod(0o700 if exec_bit else 0o600)

        for link_path, link_target in deferred_symlinks:
            shared.private_dir(link_path.parent)
            if os.path.lexists(link_path):
                raise PreviewError("iOS 安装包内符号链接与普通文件冲突")
            candidate = (link_path.parent / link_target).resolve()
            if not candidate.is_relative_to(dest_resolved):
                raise PreviewError("iOS 安装包内符号链接指向包外路径")
            os.symlink(link_target, link_path)
    except PreviewError:
        raise
    except (zipfile.BadZipFile, OSError, UnicodeError, ValueError) as exc:
        raise PreviewError("不是有效的 iOS 安装包（ZIP 结构损坏）") from exc

    payload_dir = destination / "Payload"
    if not payload_dir.is_dir() or payload_dir.is_symlink():
        raise PreviewError("不是有效的 iOS 安装包：缺少 Payload 目录")
    apps = [
        entry
        for entry in payload_dir.iterdir()
        if entry.is_dir() and not entry.is_symlink() and entry.name.endswith(".app")
    ]
    if len(apps) != 1:
        raise PreviewError("不是有效的 iOS 安装包：Payload 下须恰好包含一个 .app 包")
    return apps[0]


def _run_inspect_tool(
    argv: list[str | Path],
    *,
    profile: str,
    scratch: Path,
    failure: str,
) -> tuple[bytes, str]:
    try:
        done = subprocess.run(
            [isolation.SANDBOX, "-p", profile, *map(str, argv)],
            cwd=scratch,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(scratch),
                "CFFIXED_USER_HOME": str(scratch),
                "TMPDIR": str(scratch),
                "LC_ALL": "C",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=INSPECT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PreviewError("校验 iOS 安装包超时") from None
    if done.returncode != 0:
        raise PreviewError(failure)
    return done.stdout, done.stderr.decode("utf-8", "replace")


def _classify_profile(profile_data: dict) -> tuple[str, int, str, set[str], str]:
    """Return `(export_method, device_count, expires_iso, profile_cert_digests, team_id)`."""
    exp = profile_data.get("ExpirationDate")
    expires_iso = ""
    if isinstance(exp, datetime):
        exp_utc = exp.replace(tzinfo=UTC) if exp.tzinfo is None else exp.astimezone(UTC)
        if exp_utc <= datetime.now(UTC):
            raise PreviewError(
                "iOS 安装包内嵌的描述文件已过期，请更新描述文件后重新构建"
            )
        expires_iso = exp_utc.isoformat(timespec="seconds")

    entitlements = profile_data.get("Entitlements")
    ent = entitlements if isinstance(entitlements, dict) else {}
    devices_raw = profile_data.get("ProvisionedDevices")
    devices = devices_raw if isinstance(devices_raw, list) else []
    all_devices = bool(profile_data.get("ProvisionsAllDevices"))
    is_dev = bool(ent.get("get-task-allow"))

    if all_devices:
        method = "enterprise"
    elif is_dev:
        method = "development"
    elif devices:
        method = "ad-hoc"
    else:
        raise PreviewError(
            "该 IPA 使用 App Store 分发描述文件签名，iPhone 无法直接扫码安装；"
            "请改用 --export-method development 或 ad-hoc 导出"
        )

    certs: set[str] = set()
    raw_certs = profile_data.get("DeveloperCertificates")
    if isinstance(raw_certs, list):
        for item in raw_certs:
            if isinstance(item, bytes) and len(item) >= 64:
                certs.add(hashlib.sha256(item).hexdigest().lower())

    teams = profile_data.get("TeamIdentifier")
    team_id = (
        str(teams[0]).strip()
        if isinstance(teams, list) and teams and isinstance(teams[0], str)
        else ""
    )
    return method, len(devices), expires_iso, certs, team_id


def inspect(path: Path, repos: list[str]) -> dict:
    """Verify an `.ipa` inside an offline Seatbelt sandbox (Info.plist + codesign + CMS profile)."""
    codesign_bin, security_bin = tools()
    with tempfile.TemporaryDirectory(prefix="bugpilot-ipa-") as tmp:
        base = Path(tmp).resolve()
        unpacked = base / "unpacked"
        scratch = base / "scratch"
        shared.private_dir(unpacked)
        shared.private_dir(scratch)
        app_dir = _safe_extract_ipa(path, unpacked)

        info_plist_path = app_dir / "Info.plist"
        if not info_plist_path.is_file() or info_plist_path.is_symlink():
            raise PreviewError("iOS 安装包缺少有效的 Info.plist")
        try:
            info_data = plistlib.loads(
                shared.read_regular(info_plist_path, 4 * 1024 * 1024)
            )
        except (OSError, plistlib.InvalidFileException, ValueError) as exc:
            raise PreviewError("无法解析 iOS 安装包的 Info.plist") from exc
        if not isinstance(info_data, dict):
            raise PreviewError("iOS 安装包 Info.plist 格式无效")

        bundle_id = str(info_data.get("CFBundleIdentifier") or "").strip()
        version_name = str(info_data.get("CFBundleShortVersionString") or "").strip()
        build_number = str(info_data.get("CFBundleVersion") or "").strip()
        app_label = str(
            info_data.get("CFBundleDisplayName") or info_data.get("CFBundleName") or ""
        ).strip()
        if not bundle_id or not BUNDLE_ID.fullmatch(bundle_id) or not version_name:
            raise PreviewError("读不出 iOS 安装包的 Bundle ID 或版本号")

        profile_path = app_dir / "embedded.mobileprovision"
        if not profile_path.is_file() or profile_path.is_symlink():
            raise PreviewError(
                "iOS 安装包缺少 embedded.mobileprovision 描述文件（可能为无签名模拟器包）"
            )

        sb_profile = shared.sandbox_profile(
            deny=shared.default_deny(repos),
            read=[unpacked, codesign_bin.parent, security_bin.parent],
            write=[scratch],
            network="none",
            allow_security_cli=True,
        )
        _run_inspect_tool(
            [codesign_bin, "--verify", "--deep", "--strict", app_dir],
            profile=sb_profile,
            scratch=scratch,
            failure="iOS 安装包的代码签名校验未通过：可能未签名或已被改动",
        )
        out_cs, err_cs = _run_inspect_tool(
            [codesign_bin, "-d", "--extract-certificates", "-vvv", app_dir],
            profile=sb_profile,
            scratch=scratch,
            failure="无法提取 iOS 安装包的签名证书信息",
        )
        leaf_cert_file = scratch / "codesign0"
        digests: list[str] = []
        if leaf_cert_file.is_file() and not leaf_cert_file.is_symlink():
            digests.append(
                hashlib.sha256(leaf_cert_file.read_bytes()).hexdigest().lower()
            )
        combined_cs = out_cs.decode("utf-8", "replace") + "\n" + err_cs
        for m in _CERT_DIGEST_RE.finditer(combined_cs):
            dig = m.group(1).lower()
            if dig not in digests:
                digests.append(dig)

        # macOS `/usr/bin/security cms -D` requires a writable keychain target when real
        # user keychains are blocked in the offline sandbox; create a throwaway empty one.
        cms_kc = scratch / "cms.keychain-db"
        subprocess.run(
            [
                isolation.SANDBOX,
                "-p",
                sb_profile,
                str(security_bin),
                "create-keychain",
                "-p",
                "",
                str(cms_kc),
            ],
            cwd=scratch,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(scratch),
                "CFFIXED_USER_HOME": str(scratch),
                "TMPDIR": str(scratch),
                "LC_ALL": "C",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=15,
            check=False,
        )
        cms_bytes, _ = _run_inspect_tool(
            [security_bin, "cms", "-D", "-i", profile_path, "-k", cms_kc],
            profile=sb_profile,
            scratch=scratch,
            failure="无法解析 iOS 安装包内嵌的描述文件签名",
        )
        try:
            profile_plist = plistlib.loads(cms_bytes)
        except (plistlib.InvalidFileException, ValueError) as exc:
            raise PreviewError("iOS 安装包描述文件内容无效") from exc
        if not isinstance(profile_plist, dict):
            raise PreviewError("iOS 安装包描述文件格式无效")

        export_method, device_count, expires_iso, prof_certs, prof_team = (
            _classify_profile(profile_plist)
        )
        if not digests and prof_certs:
            digests.extend(sorted(prof_certs))
        if not digests:
            raise PreviewError("读不出 iOS 安装包的签名证书指纹")

        team_match = _TEAM_ID_RE.search(combined_cs)
        team_id = team_match.group(1) if team_match else prof_team
        all_certs = set(digests) | prof_certs
        return {
            "bundle_id": bundle_id,
            "version_name": version_name,
            "build_number": build_number or "1",
            "label": app_label,
            "team_id": team_id,
            "cert_sha256": digests[0],
            "certs": all_certs,
            "export_method": export_method,
            "device_count": device_count,
            "profile_expires_at": expires_iso,
        }


def stage(
    conn,
    pid: str,
    user_id: int,
    path: Path,
    *,
    size: int,
    sha256: str,
    repos: list[str],
    info: dict | None = None,
) -> dict:
    cfg = config(conn, pid)
    if not is_configured(cfg):
        raise PreviewError(
            "项目未登记 iOS 预览，请先在 Mac 上用命令行登记 Bundle ID 与签名证书"
        )
    if not cfg["cert_sha256"]:
        raise PreviewError(
            "项目未登记签名证书指纹，请先在 Mac 上用 bugpilot ios set 登记"
        )
    if info is None:
        info = inspect(path, repos)
    if info["bundle_id"] != cfg["package_name"]:
        raise PreviewError(
            f"Bundle ID 不符：安装包是 {info['bundle_id']}，登记的是 {cfg['package_name']}"
        )
    if cfg["cert_sha256"] not in info["certs"]:
        raise PreviewError("签名证书与登记的不一致")
    token = secrets.token_urlsafe(18)
    target = staged_path(token)
    os.replace(path, target)
    target.chmod(0o600)
    conn.execute(
        "INSERT INTO ipa_uploads(token,project_id,user_id,size,sha256,bundle_id,"
        "version_name,build_number,label,team_id,cert_sha256,export_method,"
        "device_count,profile_expires_at,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            token,
            pid,
            user_id,
            size,
            sha256,
            info["bundle_id"],
            info["version_name"],
            info["build_number"],
            info["label"],
            info["team_id"],
            cfg["cert_sha256"],
            info["export_method"],
            info["device_count"],
            info["profile_expires_at"],
            db.now(),
        ),
    )
    return {
        "token": token,
        "bundle_id": info["bundle_id"],
        "version_name": info["version_name"],
        "build_number": info["build_number"],
        "label": info["label"],
        "team_id": info["team_id"],
        "export_method": info["export_method"],
        "device_count": info["device_count"],
        "profile_expires_at": info["profile_expires_at"],
        "size": size,
        "sha256": sha256,
    }


def sweep(conn) -> list[Path]:
    cutoff = datetime.now(UTC) - timedelta(seconds=STAGED_SECONDS)
    stale: list[Path] = []
    for row in conn.execute(
        "SELECT token FROM ipa_uploads WHERE created_at<?",
        (cutoff.isoformat(timespec="milliseconds"),),
    ).fetchall():
        conn.execute("DELETE FROM ipa_uploads WHERE token=?", (row["token"],))
        stale.append(staged_path(row["token"]))
    known = {row[0] for row in conn.execute("SELECT token FROM ipa_uploads")}
    for path in root().iterdir():
        name = path.name
        orphan = (
            name.startswith("staged-")
            and name.endswith(".ipa")
            and name[7:-4] not in known
        )
        partial = (
            name.startswith("upload-")
            and name.endswith(".part")
            and path.stat().st_mtime < cutoff.timestamp()
        )
        if orphan or partial:
            stale.append(path)
    return stale


def unstage(conn, pid: str, token: str) -> Path | None:
    cursor = conn.execute(
        "DELETE FROM ipa_uploads WHERE token=? AND project_id=?", (token, pid)
    )
    return staged_path(token) if cursor.rowcount else None


def _remove(conn, run_ids: list[int], now: str) -> list[Path]:
    files: list[Path] = []
    for run_id in run_ids:
        cursor = conn.execute(
            "UPDATE ipas SET removed_at=? WHERE run_id=? AND removed_at=''",
            (now, run_id),
        )
        conn.execute("DELETE FROM ipa_ota_tokens WHERE run_id=?", (run_id,))
        conn.execute(
            "DELETE FROM install_tokens WHERE run_id=? AND platform='ios'",
            (run_id,),
        )
        if cursor.rowcount:
            files.append(ipa_path(run_id))
    return files


def _short(commits: str) -> str:
    values = json.loads(commits)
    return repair.commit_oid(values[0])[:8] if values else ""


def remove_uploads(conn, pid: str, number: int) -> list[Path]:
    return _remove(
        conn,
        [
            row[0]
            for row in conn.execute(
                "SELECT i.run_id FROM ipas i JOIN runs r ON r.id=i.run_id "
                "WHERE r.project_id=? AND r.number=? AND i.removed_at=''",
                (pid, number),
            )
        ],
        db.now(),
    )


def attach(conn, pid: str, number: int, token: str) -> None:
    released = conn.execute(
        "SELECT id FROM runs WHERE project_id=? AND number=? AND stage='release' "
        "ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    row = conn.execute(
        "SELECT * FROM ipa_uploads WHERE token=? AND project_id=?", (token, pid)
    ).fetchone()
    path = staged_path(token)
    if released is None or row is None or not path.is_file():
        raise PreviewError("上传的 iOS 安装包已失效，请重新上传")
    conn.execute(
        "INSERT INTO ipas(run_id,size,sha256,bundle_id,version_name,build_number,label,"
        "team_id,cert_sha256,export_method,device_count,profile_expires_at,ready_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            released["id"],
            row["size"],
            row["sha256"],
            row["bundle_id"],
            row["version_name"],
            row["build_number"],
            row["label"],
            row["team_id"],
            config(conn, pid)["cert_sha256"],
            row["export_method"],
            row["device_count"],
            row["profile_expires_at"],
            db.now(),
        ),
    )
    conn.execute("DELETE FROM ipa_uploads WHERE token=?", (token,))
    target = ipa_path(released["id"])
    os.replace(path, target)
    target.chmod(0o600)


def revoke(
    conn, pid: str, number: int, run_id: int, outcome: str, actor: str
) -> list[Path]:
    # Only mark the release stopped if no sibling Android package is still live on the same release.
    has_live_apk = conn.execute(
        "SELECT 1 FROM apks WHERE run_id=? AND removed_at='' LIMIT 1", (run_id,)
    ).fetchone()
    if not has_live_apk:
        conn.execute(
            "UPDATE runs SET result='stopped', finished_at=? WHERE id=? AND stage='release' "
            "AND result='released'",
            (db.now(), run_id),
        )
    files = _remove(conn, [run_id], db.now())
    row = conn.execute(
        "SELECT r.commits, i.version_name FROM runs r JOIN ipas i ON i.run_id=r.id "
        "WHERE r.id=?",
        (run_id,),
    ).fetchone()
    if row:
        db.event(
            conn,
            pid,
            number,
            "build",
            actor,
            f"iOS 安装包 {row['version_name']}（提交 {_short(row['commits'])}）{outcome}",
        )
    return files


def relinquish(conn, pid: str, number: int, outcome: str, actor: str) -> list[Path]:
    rows = conn.execute(
        "SELECT r.commits, i.version_name FROM ipas i JOIN runs r ON r.id=i.run_id "
        "WHERE r.project_id=? AND r.number=? AND i.removed_at=''",
        (pid, number),
    ).fetchall()
    files = remove_uploads(conn, pid, number)
    for row in rows:
        db.event(
            conn,
            pid,
            number,
            "build",
            actor,
            f"iOS 安装包 {row['version_name']}（提交 {_short(row['commits'])}）{outcome}",
        )
    return files


# ---- OTA 短期签名令牌与 manifest.plist -----------------------------------------------------------------


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("ascii", "ignore")).hexdigest()


def issue_ota_token(
    conn: sqlite3.Connection, pid: str, run_id: int, user_id: int
) -> tuple[str, str]:
    """Create a 5-minute token allowing iOS `appstored` to fetch `manifest.plist` and `.ipa`."""
    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat(timespec="milliseconds")
    exp_iso = (now_dt + timedelta(seconds=OTA_TOKEN_SECONDS)).isoformat(
        timespec="milliseconds"
    )
    conn.execute("DELETE FROM ipa_ota_tokens WHERE expires_at<?", (now_iso,))
    raw_token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO ipa_ota_tokens(token_hash,run_id,project_id,user_id,created_at,expires_at) "
        "VALUES(?,?,?,?,?,?)",
        (_token_digest(raw_token), run_id, pid, user_id, now_iso, exp_iso),
    )
    return raw_token, exp_iso


def verify_ota_token(
    conn: sqlite3.Connection, pid: str, run_id: int, raw_token: str
) -> bool:
    if not raw_token or not (24 <= len(raw_token) <= 96) or not raw_token.isascii():
        return False
    digest = _token_digest(raw_token)
    now_iso = db.now()
    row = conn.execute(
        "SELECT token_hash FROM ipa_ota_tokens t "
        "WHERE token_hash=? AND project_id=? AND run_id=? AND expires_at>=? "
        f"AND {db.INSTALL_GRANT}",
        (digest, pid, run_id, now_iso),
    ).fetchone()
    if row is None or not hmac.compare_digest(row["token_hash"], digest):
        return False
    offered = conn.execute(
        "SELECT 1 FROM ipas i JOIN runs r ON r.id=i.run_id "
        "WHERE i.run_id=? AND r.project_id=? AND i.removed_at='' "
        "AND ((r.stage='release' AND r.result='released') OR (r.stage='build' AND r.result='ready'))",
        (run_id, pid),
    ).fetchone()
    return offered is not None


def render_manifest_plist(
    *, ipa_url: str, bundle_id: str, version_name: str, label: str
) -> bytes:
    """Render an Apple OTA wireless installation manifest plist (`plistlib` XML)."""
    payload = {
        "items": [
            {
                "assets": [
                    {
                        "kind": "software-package",
                        "url": ipa_url,
                    }
                ],
                "metadata": {
                    "bundle-identifier": bundle_id,
                    "bundle-version": version_name,
                    "kind": "software",
                    "title": label or bundle_id,
                },
            }
        ]
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML)


# ---- 本机描述文件与证书指纹只读发现（供 CLI 向导免弹窗选择） -----------------------------------------


def _cert_subject_summary(cert_der: bytes) -> str:
    """Extract readable Common Name from a DER X.509 certificate without external deps."""
    # PrintableString / UTF8String CNs such as "Apple Development: ..." or "iPhone Distribution: ..."
    match = re.search(
        rb"((?:Apple|iPhone) (?:Development|Distribution|Developer): [^\x00-\x1f\x7f]{3,96})",
        cert_der,
    )
    if match:
        return match.group(1).decode("utf-8", "replace").strip()
    return "Apple 开发者签名证书"


def discover_signing_candidates(bundle_id: str = "") -> list[dict[str, object]]:
    """Read-only scan of local Provisioning Profiles for OTA-capable signing certificates."""
    home = Path.home().resolve()
    security_cli = Path("/usr/bin/security")
    if not security_cli.is_file():
        return []
    local_sha1s: set[str] = set()
    try:
        id_proc = subprocess.run(
            [str(security_cli), "find-identity", "-v", "-p", "codesigning"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        for m in re.finditer(r"\b([0-9A-Fa-f]{40})\b", id_proc.stdout):
            local_sha1s.add(m.group(1).lower())
    except (OSError, subprocess.SubprocessError):
        pass

    folders = (
        home / "Library/Developer/Xcode/UserData/Provisioning Profiles",
        home / "Library/MobileDevice/Provisioning Profiles",
    )
    by_digest: dict[str, dict[str, object]] = {}
    for folder in folders:
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            entries = sorted(
                folder.iterdir(),
                key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
                reverse=True,
            )
        except OSError:
            continue
        for entry in entries[:60]:
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.suffix.lower() not in (".mobileprovision", ".provisionprofile"):
                continue
            try:
                if entry.stat().st_size > 512 * 1024:
                    continue
                proc = subprocess.run(
                    [str(security_cli), "cms", "-D", "-i", str(entry)],
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                if proc.returncode != 0 or not proc.stdout:
                    continue
                plist_data = plistlib.loads(proc.stdout)
                if not isinstance(plist_data, dict):
                    continue
                method, devices, expires_iso, _, team_id = _classify_profile(plist_data)
            except (OSError, subprocess.SubprocessError, ValueError, PreviewError):
                continue

            ent = plist_data.get("Entitlements")
            app_id = (
                str(ent.get("application-identifier") or "")
                if isinstance(ent, dict)
                else ""
            )
            prefix = f"{team_id}." if team_id else ""
            app_pattern = (
                app_id[len(prefix) :]
                if prefix and app_id.startswith(prefix)
                else app_id
            )
            if bundle_id:
                if app_pattern != bundle_id and app_pattern != "*":
                    if not (
                        app_pattern.endswith(".*")
                        and bundle_id.startswith(app_pattern[:-1])
                    ):
                        continue
            exact_match = app_pattern == bundle_id if bundle_id else False
            raw_certs = plist_data.get("DeveloperCertificates")
            if not isinstance(raw_certs, list):
                continue
            prof_name = str(plist_data.get("Name") or entry.stem)
            for cert_der in raw_certs:
                if not isinstance(cert_der, bytes) or len(cert_der) < 64:
                    continue
                digest = hashlib.sha256(cert_der).hexdigest().lower()
                sha1 = hashlib.sha1(cert_der).hexdigest().lower()
                has_key = (not local_sha1s) or (sha1 in local_sha1s)
                existing = by_digest.get(digest)
                if existing and existing.get("exact") and not exact_match:
                    continue
                subj = _cert_subject_summary(cert_der)
                by_digest[digest] = {
                    "cert_sha256": digest,
                    "subject": subj,
                    "team_id": team_id,
                    "export_method": method,
                    "profile_name": prof_name,
                    "device_count": devices,
                    "expires_at": expires_iso[:10] if expires_iso else "",
                    "exact": exact_match,
                    "in_keychain": has_key,
                }
    all_items = list(by_digest.values())
    keychain_items = [item for item in all_items if item.get("in_keychain")]
    results = keychain_items or all_items
    results.sort(
        key=lambda item: (
            0 if item.get("exact") else 1,
            0 if str(item.get("subject", "")).startswith("Apple Development:") else 1,
            0 if item.get("export_method") in ("ad-hoc", "development") else 1,
        )
    )
    return results


# ---- 执行器：从修复提交隔离构建 iOS 安装包 -------------------------------------------------------------


def run_dir(pid: str, run_id: int) -> Path:
    return shared.previews_root() / "ios" / pid / f"run-{run_id}"


def log_path(run_id: int) -> Path:
    return db.home() / "logs" / "ios" / f"run-{run_id}.log"


def cache_dir(pid: str) -> Path:
    return isolation.cache_home() / "ios" / pid


def executor_running(run_id: int | None = None) -> bool:
    return _guard.running(run_id)


def _run_row(conn, run_id: int) -> dict | None:
    row = conn.execute(
        "SELECT r.*, b.origin FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=? AND b.platform='ios'",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    value = dict(row)
    repos = _repos(conn, value["project_id"])
    commits = json.loads(value["commits"] or "[]")
    value["fix"] = (
        repair.commit_oid(commits[0], repos[0]["name"])
        if len(repos) == 1 and commits
        else ""
    )
    return value


def _unauthorized(conn, run_id: int) -> str:
    row = conn.execute(
        "SELECT r.project_id, b.origin FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=? AND b.platform='ios'",
        (run_id,),
    ).fetchone()
    if row is None:
        return "运行已删除"
    cfg = config(conn, row["project_id"])
    if not is_configured(cfg) or not cfg["enabled"]:
        return "项目已停用 iOS 预览"
    if row["origin"] == "auto" and not cfg["auto_build"]:
        return "已关闭修复后自动构建"
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return "隔离预览副本内禁止构建"
    return ""


def recipe(cfg) -> tuple[list[str], list[str], list[str]]:
    if cfg is None:
        return [], [], []
    return (
        shared.listed_json(cfg["command"]),
        shared.listed_json(cfg["restore"]),
        shared.listed_json(cfg["apk"]),
    )


_IOS_INSTALL_IMMUTABLE = re.compile(
    r"(?:^|/)(?:Podfile|Info\.plist|[^/]+\.entitlements|ExportOptions[^/]*\.plist)$"
    r"|(?:^|/)(?:scripts|native)/"
)


def _control_hashes(source: Path) -> dict[str, str]:
    """Snapshot hashes of immutable manifests and signing plists before and after dependency install.

    `pod install` legitimately writes `Flutter/Flutter.podspec`, `Podfile.lock`, and Xcode
    project/workspace integration metadata, whereas repair-commit modifications to all
    `IOS_CONTROL` paths are already blocked upfront in `_repo()`.
    """
    hashes = wechat._control_hashes(source)
    skip_dirs = {
        "node_modules",
        ".dart_tool",
        ".symlinks",
        "ephemeral",
        "Pods",
        "DerivedData",
        ".git",
    }
    for root_dir, dirs, files in os.walk(source):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        rel_dir = Path(root_dir).relative_to(source)
        for fname in files:
            rel = (rel_dir / fname).as_posix()
            if rel.startswith("./"):
                rel = rel[2:]
            if _IOS_INSTALL_IMMUTABLE.search(rel) or shared.FLUTTER_CONTROL_RE.search(
                rel
            ):
                path = Path(root_dir) / fname
                if path.is_file() and not path.is_symlink():
                    hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _repo(row: dict, git_home: Path) -> repair.Repo:
    """Validate the source commit and the build control plane. Project-level baseline
    heads may be root or merge commits, so only issue repairs have a parent diff here."""
    try:
        repo = wechat._repo(row, git_home)
    except PreviewError as exc:
        if "微信预览" in str(exc):
            raise PreviewError(str(exc).replace("微信预览", "iOS 预览")) from None
        raise
    if row["number"] is None:
        return repo
    changed = (
        repair._git(
            repo.source,
            git_home,
            "diff-tree",
            "--no-commit-id",
            "--name-only",
            "-r",
            "-z",
            f"{row['fix']}^",
            row["fix"],
        )
        .decode()
        .split("\0")
    )
    hits = sorted(
        name
        for name in changed
        if name
        and (IOS_CONTROL.search(name) or shared.FLUTTER_CONTROL_RE.search(name))
        and not shared.is_version_only_manifest_commit(
            repo.source, git_home, f"{row['fix']}^", row["fix"], name
        )
    )
    if hits:
        raise PreviewError(
            "修复提交改动了 Flutter、Xcode/CocoaPods 或构建控制面文件："
            + "、".join(hits)
        )
    return repo


def _resolve_pod() -> tuple[Path | None, list[Path]]:
    from .. import inspect_env

    home = Path.home().resolve()
    pod_str = inspect_env._which_trusted("pod", home)
    if not pod_str:
        return None, []
    pod_path = Path(pod_str)
    reads = [pod_path.parent]
    try:
        resolved = pod_path.resolve(strict=True)
        reads.append(resolved.parent)
        scope = detect._brew_scope(resolved, "cocoapods")
        if scope is not None:
            reads.append(scope)
    except (OSError, RuntimeError):
        pass
    return pod_path, reads


def _stage_signing_links(sandbox_home: Path) -> list[Path]:
    """Read-only symlink login Keychains and copy Provisioning Profiles into `sandbox_home/Library`.

    Xcode's `DVTProvisioningProfileManager` skips `Provisioning Profiles` when the directory
    itself is a symbolic link, so regular `.mobileprovision`/`.provisionprofile` files are
    staged into real directories under `sandbox_home/Library` (cleaned up right after compile).
    """
    real_home = Path.home().resolve()
    extra_reads: list[Path] = []
    kc_origin = real_home / "Library/Keychains"
    if kc_origin.exists() and not kc_origin.is_symlink():
        try:
            resolved_kc = kc_origin.resolve(strict=True)
            kc_link = sandbox_home / "Library/Keychains"
            kc_link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not os.path.lexists(kc_link):
                os.symlink(resolved_kc, kc_link)
            extra_reads.append(resolved_kc)
        except (OSError, RuntimeError):
            pass

    profile_rels = (
        "Library/Developer/Xcode/UserData/Provisioning Profiles",
        "Library/MobileDevice/Provisioning Profiles",
    )
    profile_files: list[Path] = []
    for rel in profile_rels:
        origin = real_home / rel
        if not origin.is_dir() or origin.is_symlink():
            continue
        try:
            for item in origin.iterdir():
                if (
                    not item.is_symlink()
                    and item.is_file()
                    and item.suffix.lower() in (".mobileprovision", ".provisionprofile")
                    and item.stat().st_size <= 512 * 1024
                ):
                    profile_files.append(item)
        except OSError:
            continue
    if profile_files:
        for rel in profile_rels:
            dest_dir = sandbox_home / rel
            dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            for pf in profile_files:
                target = dest_dir / pf.name
                if not target.exists():
                    shutil.copy2(pf, target)
    return extra_reads


def _ios_build_env(
    *,
    home: Path,
    tmp: Path,
    cp_cache: Path,
    flutter_sdk: Path | None = None,
    fvm_dir: Path | None = None,
    fvm_cache: Path | None = None,
    pub_cache: Path | None = None,
    pod_dir: Path | None = None,
) -> dict[str, str]:
    path_parts: list[str] = []
    if flutter_sdk is not None:
        path_parts.append(str(flutter_sdk / "bin"))
    if fvm_dir is not None:
        path_parts.append(str(fvm_dir))
    if pod_dir is not None:
        path_parts.append(str(pod_dir))
    path_parts.extend(
        ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin:/bin:/usr/sbin:/sbin")
    )
    env = {
        "PATH": ":".join(dict.fromkeys(path_parts)),
        "HOME": str(home),
        "CFFIXED_USER_HOME": str(home),
        "TMPDIR": str(tmp),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "CI": "true",
        "SSL_CERT_FILE": "/private/etc/ssl/cert.pem",
        "COCOAPODS_DISABLE_STATS": "true",
        "CP_HOME_DIR": str(cp_cache),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    dev_dir = os.environ.get("DEVELOPER_DIR", "").strip()
    if dev_dir and Path(dev_dir).is_absolute() and Path(dev_dir).is_dir():
        resolved_dev = Path(dev_dir).resolve()
        if str(resolved_dev).startswith(("/Applications/Xcode", "/Library/Developer")):
            env["DEVELOPER_DIR"] = str(resolved_dev)
    if flutter_sdk is not None and pub_cache is not None:
        pub_url, storage_url = host.resolve_pub_urls()
        env.update(
            FLUTTER_ROOT=str(flutter_sdk),
            FLUTTER_SUPPRESS_ANALYTICS="true",
            PUB_CACHE=str(pub_cache),
            PUB_HOSTED_URL=pub_url,
            FLUTTER_STORAGE_BASE_URL=storage_url,
        )
        if fvm_cache is not None:
            env["FVM_CACHE_PATH"] = str(fvm_cache)
    return env


def _mark(run_id: int, step: str) -> None:
    with db.connect(write=True) as conn:
        conn.execute("UPDATE build_runs SET step=? WHERE run_id=?", (step, run_id))


def _collect(source: Path, globs: list[str], run_id: int) -> tuple[Path, int, str]:
    shared.relative_paths(globs, "产物规则")
    found = sorted(
        {
            path
            for pattern in globs
            for path in source.glob(pattern)
            if path.is_file() and not path.is_symlink()
        }
    )
    if len(found) != 1:
        raise PreviewError(
            f"构建命令结束后按登记的产物规则找到 {len(found)} 个安装包，须恰好一个"
        )
    digest, size = hashlib.sha256(), 0
    target = ipa_path(run_id)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
    try:
        with found[0].open("rb") as origin, temp.open("xb") as out:
            while chunk := origin.read(1 << 20):
                size += len(chunk)
                if size > MAX_IPA:
                    raise PreviewError("构建出的 iOS 安装包超过 512 MiB")
                digest.update(chunk)
                out.write(chunk)
        temp.chmod(0o600)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target, size, digest.hexdigest()


def _bind(conn, row: dict, info: dict, size: int, digest: str) -> tuple[bool, bool]:
    rid, pid, number = row["id"], row["project_id"], row["number"]
    current = conn.execute("SELECT result FROM runs WHERE id=?", (rid,)).fetchone()
    if not current or current["result"] != "building" or _unauthorized(conn, rid):
        return False, False
    if number is None:
        if not shared.project_source_matches(conn, row):
            return False, False
    else:
        bug = conn.execute(
            "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
        ).fetchone()
        if not bug or bug["status"] not in ("modified", "retest"):
            return False, False
        repos, latest = _repos(conn, pid), _latest_repair(conn, pid, number)
        commits = json.loads(latest["commits"]) if latest else []
        if (
            len(repos) != 1
            or not commits
            or repair.commit_oid(commits[0], repos[0]["name"]) != row["fix"]
            or latest["branch"] != row["branch"]
        ):
            return False, False
    now = db.now()
    name = info["label"] or info["bundle_id"]
    ver_display = f"{info['version_name']} ({info['build_number']})"
    conn.execute(
        "UPDATE runs SET result='ready', finished_at=?, summary=?, heartbeat=? WHERE id=?",
        (
            now,
            f"iOS 安装包 {ver_display} · 提交 {row['fix'][:8]} · {ORIGIN_LABEL[row['origin']]}",
            int(time.time()),
            rid,
        ),
    )
    conn.execute("UPDATE build_runs SET step='ready' WHERE run_id=?", (rid,))
    conn.execute(
        "INSERT INTO ipas(run_id,size,sha256,bundle_id,version_name,build_number,label,"
        "team_id,cert_sha256,export_method,device_count,profile_expires_at,ready_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            rid,
            size,
            digest,
            info["bundle_id"],
            info["version_name"],
            info["build_number"],
            info["label"],
            info["team_id"],
            config(conn, pid)["cert_sha256"],
            info["export_method"],
            info["device_count"],
            info["profile_expires_at"],
            now,
        ),
    )
    if number is None:
        return True, False
    from ..preview import settle

    settle(conn, pid, number)
    db.event(
        conn,
        pid,
        number,
        "build",
        "Worker",
        f"iOS 安装包已就绪（{name} {ver_display}，提交 {row['fix'][:8]}）",
    )
    woke = bool(
        notify.enqueue(
            conn,
            "preview.ipa_ready",
            pid,
            number,
            detail=(
                f"iOS 安装包已就绪（{name} {ver_display}，提交 {row['fix'][:8]}），"
                "在已登记的 iPhone 上用 Safari 扫码安装"
            ),
        )
    )
    return True, woke


def _next() -> int | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
            "WHERE r.stage='build' AND b.platform='ios' AND r.result='queued' "
            "ORDER BY r.id LIMIT 1"
        ).fetchone()
    return row["id"] if row else None


def _work() -> bool:
    with db.connect() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE r.stage='build' AND b.platform='ios' "
                "AND r.result IN ('queued','building','uploading') "
                "LIMIT 1"
            ).fetchone()
        )


def wake() -> subprocess.Popen | None:
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return None
    log = db.home() / "logs" / "ios" / "worker.log"
    shared.private_dir(log.parent)
    with log.open("ab") as out:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "bugpilot", WORKER],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def tick() -> bool:
    if os.getenv("BUGPILOT_PREVIEW_ID") or not _work():
        return False
    with _guard.held() as held:
        if not held:
            return False
        with db.connect(write=True) as conn:
            recover(conn)
        janitor(held.previous)
    wake()
    return True


def recover(conn) -> None:
    reason = "执行器中断，本轮未完成；请新建运行重试"
    for row in conn.execute(
        "SELECT r.project_id, r.number, r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.stage='build' AND b.platform='ios' "
        "AND r.result IN ('building','uploading')"
    ).fetchall():
        conn.execute(
            "UPDATE runs SET result='failed', finished_at=?, error=? WHERE id=?",
            (db.now(), reason, row["id"]),
        )
        if row["number"] is not None:
            db.event(
                conn,
                row["project_id"],
                row["number"],
                "build",
                "Worker",
                f"iOS 构建 #{row['id']} {reason}",
            )


def cleanup_project(pid: str) -> None:
    for folder in (cache_dir(pid), shared.previews_root() / "ios" / pid):
        if folder.exists() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)


def _ps_with_env() -> list[tuple[int, int, bytes]]:
    """Current processes with command line + environment (`ps -ww -E`) to catch setsid daemons
    such as Xcode's `ibtoold --sending-client-environment` whose argv omits the run path."""
    try:
        listing = subprocess.run(
            ["/bin/ps", "axeww", "-o", "pid=,uid=,command="],
            capture_output=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found: list[tuple[int, int, bytes]] = []
    for line in listing.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            found.append((int(parts[0]), int(parts[1]), parts[2]))
    return found


def _path_matches_blob(blob: bytes, path: Path) -> bool:
    """True when `blob` mentions `path` on a path/token boundary (never matches run-2 to run-20)."""
    candidates = {str(path).encode()}
    try:
        candidates.add(str(path.resolve()).encode())
    except OSError:
        pass
    for needle in candidates:
        pos = blob.find(needle)
        while pos != -1:
            end = pos + len(needle)
            if end == len(blob) or blob[end : end + 1] in (
                b"/",
                b" ",
                b"\t",
                b'"',
                b"'",
                b":",
                b"\n",
            ):
                return True
            pos = blob.find(needle, pos + 1)
    return False


def _run_daemons(run: Path) -> list[int]:
    """PIDs of this user's processes still tied to `run` via argv, HOME/TMPDIR env, or open fds."""
    me = os.getpid()
    uid = os.getuid()
    pids = set(shared.leftovers(run))
    for pid, proc_uid, blob in _ps_with_env():
        if proc_uid == uid and pid != me and _path_matches_blob(blob, run):
            pids.add(pid)
    if run.is_dir() and not run.is_symlink():
        try:
            out = subprocess.run(
                ["/usr/sbin/lsof", "-nP", "-t", "+D", str(run)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout
            for token in out.split():
                if token.isdigit():
                    pid = int(token)
                    if pid != me:
                        pids.add(pid)
        except (OSError, subprocess.SubprocessError):
            pass
    return sorted(pids)


def _cleanup_daemons(run: Path, *, grace: float = 2) -> list[int]:
    """Terminate and kill escaped daemons (e.g. `ibtoold`, `XCBBuildService`) tied to `run`."""
    pids = _run_daemons(run)
    if not pids:
        return []
    return shared.end_processes(pids, grace=grace)


def _cleanup_stale_ios_daemons(*, exclude: Path | None = None) -> None:
    """Before compiling, kill any escaped daemons still holding stale Seatbelt sandboxes
    from previous iOS preview runs under `previews/ios/`, never touching desktop Xcode."""
    ios_root = shared.previews_root() / "ios"
    me = os.getpid()
    uid = os.getuid()
    pids: set[int] = set()
    for pid, proc_uid, blob in _ps_with_env():
        if proc_uid != uid or pid == me:
            continue
        if not _path_matches_blob(blob, ios_root):
            continue
        if exclude is not None and _path_matches_blob(blob, exclude):
            continue
        pids.add(pid)
    if pids:
        shared.end_processes(sorted(pids), grace=2)


def _drop(run: Path) -> None:
    if run.exists() and not run.is_symlink() and (run / shared.MARKER).is_file():
        _cleanup_daemons(run, grace=2)
        for attempt in range(3):
            try:
                shutil.rmtree(run)
                break
            except OSError:
                if attempt == 2:
                    raise
                _cleanup_daemons(run, grace=1)
                time.sleep(0.2)
    try:
        next(run.parent.iterdir())
    except StopIteration:
        run.parent.rmdir()
    except OSError:
        pass


def janitor(previous: dict) -> None:
    preview_root = shared.previews_root() / "ios"
    if not preview_root.is_dir():
        return
    with db.connect() as conn:
        states = {
            row["id"]: row["result"]
            for row in conn.execute(
                "SELECT r.id, r.result FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE b.platform='ios'"
            )
        }
    child = previous.get("child")
    if isinstance(child, int) and child > 0:
        shared.end_processes(shared.session_members(child), grace=1)
    notes = []
    for project in sorted(preview_root.iterdir()):
        if not project.is_dir() or project.is_symlink():
            continue
        for run in sorted(project.iterdir()):
            if (
                not run.is_dir()
                or run.is_symlink()
                or not re.fullmatch(r"run-\d+", run.name)
            ):
                continue
            state = states.get(int(run.name[4:]))
            try:
                if not (run / shared.MARKER).is_file():
                    raise PreviewError("缺少受管标记，未清理")
                if state not in ACTIVE:
                    _drop(run)
                elif state == "ready":
                    _cleanup_daemons(run, grace=1)
                    for name in ("source", "home", "tmp"):
                        shutil.rmtree(run / name, ignore_errors=True)
            except (OSError, PreviewError) as exc:
                notes.append(f"{run}: {exc}")
        try:
            next(project.iterdir())
        except StopIteration:
            project.rmdir()
        except OSError:
            pass
    if notes:
        log = db.home() / "logs" / "ios" / "janitor.log"
        shared.private_dir(log.parent)
        with log.open("ab") as out:
            out.write(shared.scrub(f"{db.now()} 未清理：{'；'.join(notes)}\n".encode()))


def stop(run_id: int) -> None:
    if executor_running(run_id):
        _guard.notify(run_id)
    else:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT project_id FROM runs WHERE id=?", (run_id,)
            ).fetchone()
        if row:
            _drop(run_dir(row["project_id"], run_id))
    if _work():
        wake()


def _reason(exc) -> str:
    if isinstance(exc, PreviewError):
        return shared.scrub(str(exc)[:300].encode()).decode()
    if isinstance(exc, repair.RepairError):
        return f"仓库 Git 检查未通过：{exc}"[:300]
    return f"本机执行异常（{type(exc).__name__}），请查看 bugpilot log"


class StepFailed(PreviewError):
    """A step exited non-zero."""


class Executor:
    """Holds the iOS lock and drains queued iOS builds one at a time."""

    def __init__(self):
        self.signal = threading.Event()
        self.checked = 0.0
        self.run_id = 0
        self.run_path: Path | None = None
        self.allowed = ("building",)

    def on_signal(self, signum, frame):
        self.signal.set()

    def cancelled(self) -> bool:
        now = time.monotonic()
        if not self.signal.is_set() and now - self.checked < 2:
            return False
        self.signal.clear()
        self.checked = now
        if not self.run_id:
            return False
        with db.connect() as conn:
            row = conn.execute(
                "SELECT result FROM runs WHERE id=?", (self.run_id,)
            ).fetchone()
            gone = row is None or row["result"] not in self.allowed
            return gone or bool(_unauthorized(conn, self.run_id))

    def _check(self) -> None:
        if self.cancelled():
            raise Cancelled("已取消或授权已撤销")

    def pulse(self) -> None:
        if self.run_id:
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE runs SET heartbeat=? WHERE id=?",
                    (int(time.time()), self.run_id),
                )

    def _step(self, name, argv, cwd, env, profile, log, timeout: float) -> None:
        log.write(f"\n== {name} ==\n".encode())
        leader = 0
        try:
            code, leader = shared.run_logged(
                argv,
                cwd=cwd,
                env=env,
                profile=profile,
                log=log,
                timeout=timeout,
                cancel=self.cancelled,
                pulse=self.pulse,
                on_start=lambda pid: _guard.update(self.run_id, pid),
            )
        except Cancelled as exc:
            raise Cancelled(f"{name}{exc}") from None
        finally:
            _guard.update(self.run_id, 0)
            if leader:
                shared.end_processes(shared.session_members(leader), grace=2)
            if self.run_path is not None:
                _cleanup_daemons(self.run_path, grace=2)
        if leader and shared.end_processes(shared.session_members(leader), grace=1):
            raise PreviewError("构建残留进程未退出")
        if code:
            raise StepFailed(f"{name}失败（exit {code}）")

    def build(self, run_id: int) -> None:
        row = self._claim(run_id)
        if row is None:
            return
        _guard.update(run_id)
        self.run_id = run_id
        run = run_dir(row["project_id"], run_id)
        self.run_path = run
        try:
            shared.private_dir(run.parent)
            shared.private_dir(run)
            (run / shared.MARKER).touch(mode=0o600)
            for name in ("source", "home", "tmp"):
                shared.private_dir(run / name)
            with shared.RunLog(log_path(run_id)) as log:
                log.write(
                    f"== iOS 构建 #{run_id} · {ORIGIN_LABEL[row['origin']]} · "
                    f"提交 {row['fix'][:8]} ==\n".encode()
                )
                try:
                    self._pipeline(row, run, log)
                except Cancelled as exc:
                    self._abandon(run_id, run, str(exc) or "已取消")
                except (
                    PreviewError,
                    repair.RepairError,
                    isolation.IsolationError,
                    OSError,
                    sqlite3.Error,
                    ValueError,
                    subprocess.SubprocessError,
                ) as exc:
                    self._fail(run_id, run, _reason(exc))
        finally:
            _cleanup_daemons(run, grace=1)
            self.run_path = None
            self.run_id = 0
            _guard.update(0)

    def _claim(self, run_id: int) -> dict | None:
        with db.connect(write=True) as conn:
            row = _run_row(conn, run_id)
            if row is None or row["result"] != "queued":
                return None
            reason = _unauthorized(conn, run_id)
            if reason:
                stop_run(
                    conn, row["project_id"], row["number"], run_id, reason, "Worker"
                )
                return None
            changed = conn.execute(
                "UPDATE runs SET result='building', heartbeat=? WHERE id=? AND result='queued'",
                (int(time.time()), run_id),
            ).rowcount
            return row if changed else None

    def _pipeline(self, row: dict, run: Path, log) -> None:
        pid, started = row["project_id"], time.monotonic()

        def budget(seconds: float) -> float:
            remaining = RUN_SECONDS - (time.monotonic() - started)
            if remaining <= 0:
                raise Cancelled("超过单轮时限")
            return min(seconds, remaining)

        git_home = run / "home" / "git"
        shared.private_dir(git_home)
        repo = _repo(row, git_home)
        from .. import guides

        with db.connect() as conn:
            cfg = dict(config(conn, pid))
            registered_repos = wechat._registered(conn)
            deny = shared.default_deny(registered_repos)
            repo_toolchains = dict(
                guides.load_for_project(conn, pid)
                .get(str(repo.source), {})
                .get("toolchains")
                or {}
            )
        command, restore, globs = recipe(cfg)
        if not command:
            raise PreviewError("项目未登记构建命令")
        source = run / "source"
        try:
            archive = repair._git(
                repo.source, git_home, "archive", "--format=tar", row["fix"]
            )
        except repair.RepairError as exc:
            raise PreviewError(f"无法读取修复提交快照：{exc}") from exc
        if len(archive) > SOURCE_TOTAL:
            raise PreviewError("修复提交快照超过 256 MiB 上限")
        shared.extract(
            archive,
            source,
            files=SOURCE_FILES,
            file_size=SOURCE_FILE,
            total=SOURCE_TOTAL,
        )

        home, tmp = run / "home", run / "tmp"
        cache = cache_dir(pid)
        pub_cache, cp_cache = cache / "pub", cache / "cocoapods"
        shared.private_dir(cache)
        shared.private_dir(pub_cache)
        shared.private_dir(cp_cache)

        read: list[Path] = [source, home, tmp, cp_cache]
        flutter_sdk: Path | None = None
        fvm_dir: Path | None = None
        fvm_cache: Path | None = None
        flutter_locks: list[Path] = []
        pod_exe, pod_reads = _resolve_pod()
        pod_dir = pod_exe.parent if pod_exe else None
        read.extend(pod_reads)

        has_flutter = (source / "pubspec.yaml").is_file()
        podfile_dir = (
            source / "ios"
            if (source / "ios" / "Podfile").is_file()
            else source
            if (source / "Podfile").is_file()
            else None
        )
        before = _control_hashes(source)
        _mark(row["id"], "install")

        if has_flutter:
            shared.check_pubspec_lock(source)
            (
                flutter_bin,
                flutter_sdk,
                flutter_ver,
                fvm_dir,
                fvm_reads,
                fvm_cache,
            ) = shared.resolve_flutter_toolchain(
                source, fallback_version=str(repo_toolchains.get("flutter") or "")
            )
            flutter_locks = shared.flutter_sdk_lock_literals(flutter_sdk)
            sdk_origin = (
                "FVM" if fvm_cache and flutter_sdk.is_relative_to(fvm_cache) else "本机"
            )
            log.write(f"== Flutter {flutter_ver}（{sdk_origin}） ==\n".encode())
            read.extend(
                [
                    flutter_sdk,
                    pub_cache,
                    *fvm_reads,
                    *([fvm_cache] if fvm_cache is not None else []),
                ]
            )
            install_env = _ios_build_env(
                home=home,
                tmp=tmp,
                cp_cache=cp_cache,
                flutter_sdk=flutter_sdk,
                fvm_dir=fvm_dir,
                fvm_cache=fvm_cache,
                pub_cache=pub_cache,
                pod_dir=pod_dir,
            )
            seeded_pub = shared.seed_pub_cache_from_host(
                source, pub_cache, pub_url=install_env.get("PUB_HOSTED_URL")
            )
            if seeded_pub:
                log.write(
                    f"== 已复用本机 Pub 缓存：{seeded_pub} 个依赖包 ==\n".encode()
                )
            install_profile = shared.sandbox_profile(
                deny=deny,
                read=read,
                write=[source, home, tmp, pub_cache, cp_cache],
                network="https",
                write_literals=flutter_locks,
            )
            deadline = time.monotonic() + INSTALL_SECONDS
            for attempt in (1, 2, 3):
                try:
                    self._step(
                        "依赖安装",
                        [
                            flutter_bin,
                            "--suppress-analytics",
                            "pub",
                            "get",
                            "--enforce-lockfile",
                        ],
                        source,
                        install_env,
                        install_profile,
                        log,
                        budget(deadline - time.monotonic()),
                    )
                    break
                except StepFailed:
                    if attempt == 3 or deadline - time.monotonic() < 60:
                        raise
                    log.write(f"== Flutter 依赖安装重试 {attempt + 1}/3 ==\n".encode())
            if shared.flutter_needs_l10n(source):
                self._step(
                    "生成本地化代码",
                    [flutter_bin, "--suppress-analytics", "gen-l10n"],
                    source,
                    install_env,
                    shared.sandbox_profile(
                        deny=deny,
                        read=read,
                        write=[source, home, tmp, pub_cache],
                        network="none",
                        write_literals=flutter_locks,
                    ),
                    log,
                    budget(120),
                )

        if (
            podfile_dir is not None
            and not (podfile_dir / "Pods" / "Manifest.lock").is_file()
        ):
            if pod_exe is None:
                raise PreviewError(
                    "项目包含 Podfile，但本机未找到受信任的 CocoaPods (pod)"
                )
            pod_env = _ios_build_env(
                home=home,
                tmp=tmp,
                cp_cache=cp_cache,
                flutter_sdk=flutter_sdk,
                fvm_dir=fvm_dir,
                fvm_cache=fvm_cache,
                pub_cache=pub_cache if flutter_sdk is not None else None,
                pod_dir=pod_dir,
            )
            pod_profile = shared.sandbox_profile(
                deny=deny,
                read=read,
                write=[
                    source,
                    home,
                    tmp,
                    cp_cache,
                    *([pub_cache] if flutter_sdk else []),
                ],
                network="https",
                write_literals=flutter_locks,
                allow_xcode_darwin_dirs=True,
            )
            deadline = time.monotonic() + INSTALL_SECONDS
            for attempt in (1, 2):
                try:
                    self._step(
                        "CocoaPods 依赖安装",
                        [pod_exe, "install"],
                        podfile_dir,
                        pod_env,
                        pod_profile,
                        log,
                        budget(deadline - time.monotonic()),
                    )
                    break
                except StepFailed:
                    if attempt == 2 or deadline - time.monotonic() < 60:
                        raise
                    log.write("== CocoaPods 依赖安装重试 2/2 ==\n".encode())
        elif not has_flutter:
            log.write("== 跳过依赖预安装 ==\n".encode())

        if _control_hashes(source) != before:
            raise PreviewError("依赖安装阶段改写了锁文件或构建控制面配置，已停止")

        # 依赖安装完成并复核控制面后，才只读挂回 --restore、自动关联未入库配置与本机签名钥匙串/描述文件。
        read.extend(shared.link_restored(source, restore, repo.source, git_home))
        auto_reads, auto_labels = shared.auto_link_ignored_inputs(
            source, repo.source, git_home, platform="ios"
        )
        if auto_reads:
            read.extend(auto_reads)
            log.write(
                f"== 已自动关联本地未入库配置：{'、'.join(auto_labels)} ==\n".encode()
            )
        read.extend(_stage_signing_links(home))

        _mark(row["id"], "compile")
        # 清理先前 iOS 构建可能遗留的 setsid 守护进程（如 ibtoold），避免复用旧 Seatbelt 沙箱导致 EPERM。
        _cleanup_stale_ios_daemons(exclude=run)
        compile_writes = [source, home, tmp, cp_cache]
        if flutter_sdk is not None:
            compile_writes.append(pub_cache)
        self._step(
            "编译与导出安装包",
            command,
            source,
            _ios_build_env(
                home=home,
                tmp=tmp,
                cp_cache=cp_cache,
                flutter_sdk=flutter_sdk,
                fvm_dir=fvm_dir,
                fvm_cache=fvm_cache,
                pub_cache=pub_cache if flutter_sdk is not None else None,
                pod_dir=pod_dir,
            ),
            shared.sandbox_profile(
                deny=deny,
                read=read,
                write=compile_writes,
                network="local",
                write_literals=flutter_locks,
                allow_security_cli=True,
                allow_xcode_darwin_dirs=True,
            ),
            log,
            budget(BUILD_SECONDS),
        )

        _mark(row["id"], "export")
        self._check()
        path, size, digest = _collect(source, globs, row["id"])
        for name in ("source", "home", "tmp"):
            shutil.rmtree(run / name, ignore_errors=True)
        try:
            info = inspect(path, registered_repos)
            if (
                info["bundle_id"] != cfg["package_name"]
                or cfg["cert_sha256"] not in info["certs"]
            ):
                raise PreviewError(
                    "构建出的 iOS 安装包与登记不符：Bundle ID 或签名证书不一致，未保留"
                )
        except PreviewError:
            discard([path])
            raise
        with db.connect(write=True) as conn:
            bound, woke = _bind(conn, row, info, size, digest)
        if not bound:
            discard([path])
            raise Cancelled("就绪复核未通过")
        _drop(run)
        if woke:
            notify.wake()

    def _fail(self, run_id: int, run: Path, reason: str) -> None:
        should_wake = False
        with db.connect(write=True) as conn:
            row = _run_row(conn, run_id)
            if row and row["result"] == "building":
                conn.execute(
                    "UPDATE runs SET result='failed', finished_at=?, error=? WHERE id=?",
                    (db.now(), reason[:300], run_id),
                )
                if row["number"] is not None:
                    db.event(
                        conn,
                        row["project_id"],
                        row["number"],
                        "build",
                        "Worker",
                        f"iOS 构建 #{run_id} 失败：{reason}",
                    )
                    should_wake = bool(
                        notify.enqueue(
                            conn,
                            "preview.ipa_failed",
                            row["project_id"],
                            row["number"],
                            detail=f"iOS 构建 #{run_id} 失败：{reason}",
                        )
                    )
        if should_wake:
            notify.wake()
        discard([ipa_path(run_id)])
        _drop(run)

    def _abandon(self, run_id: int, run: Path, reason: str) -> None:
        timed_out = "时限" in reason or "超时" in reason
        with db.connect(write=True) as conn:
            row = _run_row(conn, run_id)
            if not row or row["result"] != "building":
                row = None
            elif not timed_out:
                stop_run(
                    conn,
                    row["project_id"],
                    row["number"],
                    run_id,
                    reason[:300],
                    "Worker",
                )
        if timed_out:
            self._fail(run_id, run, reason)
        else:
            discard([ipa_path(run_id)])
            _drop(run)


def run() -> int:
    """`bugpilot ios-worker`: the isolated iOS package build executor."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return 0
    db.setup()
    with _guard.held() as held:
        if not held:
            return 0
        with db.connect(write=True) as conn:
            recover(conn)
        janitor(held.previous)
        executor = Executor()
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
            signal.signal(signum, executor.on_signal)
        while run_id := _next():
            executor.build(run_id)
    return 0


def _tool_line() -> str:
    tools()
    xcode_ok = Path("/usr/bin/xcodebuild").is_file()
    pod_exe, _ = _resolve_pod()
    parts = ["校验工具 codesign / security 就绪"]
    parts.append("xcodebuild 就绪" if xcode_ok else "缺少 Xcode (xcodebuild)")
    parts.append(f"CocoaPods ({pod_exe}) 就绪" if pod_exe else "未安装 CocoaPods")
    return " · ".join(parts)


def doctor() -> list[str]:
    try:
        lines = [f"iOS 预览工具：{_tool_line()}"]
    except PreviewError as exc:
        lines = [f"iOS 预览不可用：{exc}"]
    with db.connect() as conn:
        for row in conn.execute("SELECT id, name FROM projects ORDER BY id"):
            cfg = config(conn, row["id"])
            if not is_configured(cfg):
                continue
            pid = row["id"]
            lines.append(f"{pid} {row['name']}：{_registered(conn, pid)}")
            command, restore, globs = recipe(cfg)
            watch = shared.listed_json(cfg["watch"])
            extras = []
            if command:
                extras.append(f"产物 {'、'.join(globs) if globs else '未登记'}")
            if restore:
                extras.append(f"挂回 {'、'.join(restore)}")
            if watch:
                extras.append(f"监听 {'、'.join(watch)}")
            if extras:
                lines.append("  " + " · ".join(extras))
    return lines


# ---- CLI ------------------------------------------------------------------------------------------------


def parser(sub) -> None:
    cli = sub.add_parser(
        "ios", help="iOS 安装包预览：登记 Bundle ID、签名证书指纹与构建配方"
    )
    commands = cli.add_subparsers(dest="ios", required=True)
    for name, help_text in (
        ("set", "登记 Bundle ID、签名证书指纹与构建配方（证书只读一次，不保存）"),
        ("show", "显示登记、构建配方与工具就绪状态"),
        ("remove", "删除登记"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
        if name == "set":
            command.add_argument(
                "--bundle-id",
                "--package",
                dest="bundle_id",
                help="iOS 应用的 Bundle ID（CFBundleIdentifier）",
            )
            command.add_argument(
                "--cert",
                type=Path,
                help="签名证书文件（.cer / .crt / .pem，DER 或 PEM）",
            )
            command.add_argument(
                "--cert-sha256",
                metavar="HEX",
                help="直接指定本机描述文件匹配的 64 位签名证书 SHA-256 指纹",
            )
            command.add_argument(
                "--build-command",
                metavar="命令",
                help="在修复提交的快照根目录执行的构建命令",
            )
            command.add_argument(
                "--restore",
                metavar="路径",
                action="append",
                help="挂回快照的仓库内被忽略路径（只读），可重复",
            )
            command.add_argument(
                "--ipa",
                metavar="规则",
                action="append",
                help="IPA 产物相对快照根目录的匹配规则，可重复，合起来须恰好匹配一个文件",
            )
            command.add_argument(
                "--clear-build",
                action="store_true",
                help="清除构建配方（命令、挂回路径与产物规则）",
            )
            command.add_argument(
                "--watch",
                metavar="路径",
                action="append",
                help="自动构建监听的仓库内相对路径前缀（留空表示不过滤），可重复",
            )
            command.add_argument(
                "--clear-watch",
                action="store_true",
                help="清除监听路径过滤，恢复为所有修复均触发自动构建",
            )
            command.add_argument(
                "--enable",
                action="store_true",
                help="保存登记的同时启用 iOS 预览",
            )
            command.add_argument(
                "--auto-build",
                action="store_true",
                help="保存登记的同时启用修复后自动构建（需已登记构建命令）",
            )


def _registered(conn, pid: str) -> str:
    cfg = config(conn, pid)
    if not is_configured(cfg):
        return "尚未登记 iOS 预览。"
    digest = cfg["cert_sha256"]
    switches = ["已启用"] if cfg["enabled"] else ["未启用"]
    if cfg["enabled"] and cfg["auto_build"]:
        switches.append("修复后自动构建")
    switches.append("已登记构建命令" if cfg["command"] else "未登记构建命令")
    return (
        f"Bundle ID {cfg['package_name']} · 签名证书指纹 {digest[:16]}…"
        f" · {'、'.join(switches)}"
    )


def _recipe_text(conn, pid: str) -> str:
    cfg = config(conn, pid)
    if not is_configured(cfg):
        return ""
    command, restore, globs = recipe(cfg)
    watch = shared.listed_json(cfg["watch"])
    if not command:
        lines = ["构建配方：未登记，只能附上上传的 IPA 安装包"]
    else:
        lines = [
            f"构建命令：{shlex.join(command)}",
            "挂回路径：" + ("、".join(restore) if restore else "无"),
            "产物规则：" + ("、".join(globs) if globs else "未登记"),
        ]
    if watch:
        lines.append("监听路径：" + "、".join(watch))
    try:
        lines.append(_tool_line())
    except PreviewError as exc:
        lines.append(f"校验与构建工具：{exc}")
    return "\n".join(lines)


def _check_restorable(conn, row, names: list[str]) -> None:
    repos = json.loads(row["repos"])
    if len(repos) != 1:
        raise PreviewError("iOS 预览仅支持单仓库项目")
    shared.check_restorable(Path(repos[0]["path"]), names)


def run_cli(args) -> int:
    stale: list[Path] = []
    with db.connect(write=args.ios != "show") as conn:
        row = projects.find(conn, args.project)
        pid = row["id"]
        if args.ios == "show":
            body = _recipe_text(conn, pid)
            print(
                f"{pid}  {row['name']}\n{_registered(conn, pid)}"
                + (f"\n{body}" if body else "")
            )
        elif args.ios == "remove":
            if pending(conn, pid) or _has_offered(conn, pid):
                raise PreviewError(
                    "项目有进行中的 iOS 构建，或仍有随发布提供的安装包，"
                    "请先停止或关闭相关问题再删除登记"
                )
            conn.execute(
                "DELETE FROM build_configs WHERE project_id=? AND platform=?",
                (pid, BUILDER),
            )
            stale = [
                path
                for (token,) in conn.execute(
                    "SELECT token FROM ipa_uploads WHERE project_id=?", (pid,)
                )
                if (path := unstage(conn, pid, token)) is not None
            ]
        else:
            cfg = config(conn, pid)
            bundle_id = args.bundle_id or (
                cfg["package_name"] if is_configured(cfg) else ""
            )
            if not bundle_id or not BUNDLE_ID.fullmatch(bundle_id):
                raise PreviewError(
                    "请提供有效的 Bundle ID（--bundle-id），例如 com.example.app"
                )
            raw_hex = (getattr(args, "cert_sha256", None) or "").strip().lower()
            if args.cert:
                digest = android.fingerprint(args.cert)
            elif raw_hex:
                if not re.fullmatch(r"[0-9a-f]{64}", raw_hex):
                    raise PreviewError("签名证书指纹须为 64 位十六进制 SHA-256")
                digest = raw_hex
            else:
                digest = cfg["cert_sha256"] if is_configured(cfg) else ""
            if not digest:
                raise PreviewError(
                    "请提供签名证书文件（--cert）或证书指纹（--cert-sha256）"
                )

            identity_changed = is_configured(cfg) and (
                bundle_id != cfg["package_name"] or digest != cfg["cert_sha256"]
            )
            if identity_changed:
                staged = conn.execute(
                    "SELECT 1 FROM ipa_uploads WHERE project_id=? LIMIT 1", (pid,)
                ).fetchone()
                if pending(conn, pid) or staged or _has_offered(conn, pid):
                    raise PreviewError(
                        "项目有暂存或进行中的 iOS 构建，或仍有随发布提供的安装包，"
                        "不能修改 Bundle ID 或签名证书；请先停止或移除后重试"
                    )
            updates: dict[str, str] = {}
            if args.clear_build:
                updates = {"command": "", "restore": "[]", "apk": "[]"}
            else:
                if args.build_command is not None:
                    argv = shlex.split(args.build_command)
                    if not argv:
                        raise PreviewError("构建命令不能为空")
                    updates["command"] = json.dumps(argv, ensure_ascii=False)
                if args.restore is not None:
                    names = shared.relative_paths(args.restore, "挂回路径")
                    _check_restorable(conn, row, names)
                    updates["restore"] = json.dumps(names, ensure_ascii=False)
                if args.ipa is not None:
                    updates["apk"] = json.dumps(
                        shared.relative_paths(args.ipa, "产物规则"), ensure_ascii=False
                    )
            if args.clear_watch:
                updates["watch"] = "[]"
            elif args.watch is not None:
                updates["watch"] = json.dumps(
                    shared.relative_paths(args.watch, "监听路径"), ensure_ascii=False
                )
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,package_name,"
                "cert_sha256,updated_at) VALUES(?,'ios',0,0,?,?,?) "
                "ON CONFLICT(project_id,platform) DO UPDATE SET "
                "package_name=excluded.package_name,cert_sha256=excluded.cert_sha256,"
                "updated_at=excluded.updated_at",
                (pid, bundle_id, digest, db.now()),
            )
            if updates:
                conn.execute(
                    "UPDATE build_configs SET "
                    + ", ".join(f"{key}=?" for key in updates)
                    + ", updated_at=? WHERE project_id=? AND platform=?",
                    (*updates.values(), db.now(), pid, BUILDER),
                )
            want_auto = bool(getattr(args, "auto_build", False))
            want_enable = bool(getattr(args, "enable", False)) or want_auto
            if want_enable:
                set_enabled(conn, pid, True, "管理员")
            if want_auto:
                latest_cfg = config(conn, pid)
                if not latest_cfg or not latest_cfg["command"]:
                    raise PreviewError(
                        "尚未登记构建命令，不能开启修复后自动构建（--auto-build）"
                    )
                set_auto_build(conn, pid, True, "管理员")
            if getattr(args, "enable_auto_merge", False):
                repos_now = json.loads(row["repos"])
                if len(repos_now) == 1:
                    conn.execute("UPDATE projects SET auto_merge=1 WHERE id=?", (pid,))
            final_cfg = config(conn, pid)
            hint_tail = (
                "已开启 iOS 预览与自动构建。"
                if (final_cfg and final_cfg["enabled"] and final_cfg["auto_build"])
                else "已开启 iOS 预览；自动构建可在网页「项目设置」里切换。"
                if (final_cfg and final_cfg["enabled"])
                else "启用与自动构建在网页的「项目设置」里切换。"
            )
            print(
                f"{pid}  {row['name']}\n已登记：{_registered(conn, pid)}\n"
                f"{_recipe_text(conn, pid)}\n"
                f"{hint_tail}"
            )
    discard(stale)
    if args.ios == "remove":
        print(f"{pid} 的 iOS 预览登记已删除。")
    return 0
