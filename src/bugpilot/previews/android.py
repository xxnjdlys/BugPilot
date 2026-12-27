"""Android 安装包预览：按端登记、队列与视图。

与微信预览并存：每个问题在每个构建端至多一个排队、构建或就绪的运行，停止、重建与
清理只作用于所选的端。门面仍是 `bugpilot.preview`；构建执行器认领排队后的运行。

管理员也可以在发布复测时附上一份安装包：先上传并校验，再随发布记录一起入库（见本文件
末尾的「安装包」一节）。"""

import base64
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import sqlite3
import sys
import subprocess
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import db, detect, host, isolation, notify, projects, repair
from ..models import AndroidPreview, AndroidProject, BuildPreview
from . import shared, wechat
from .shared import Cancelled, PreviewError


BUILDER = "android"
PLATFORMS = ("android", "ios")
ACTIVE = ("queued", "building", "uploading", "ready")
NAME = {"android": "Android", "ios": "iOS"}
ORIGIN_LABEL = {"auto": "修复后自动构建", "manual": "管理员手动"}


def config(conn: sqlite3.Connection, pid: str, platform: str = BUILDER):
    return conn.execute(
        "SELECT * FROM build_configs WHERE project_id=? AND platform=?",
        (pid, platform),
    ).fetchone()


def enabled(conn: sqlite3.Connection, pid: str, platform: str = BUILDER) -> bool:
    """Whether the project's switch of one build platform is on."""
    row = config(conn, pid, platform)
    return bool(row and row["enabled"])


def _repos(conn, pid: str) -> list[dict]:
    row = conn.execute("SELECT repos FROM projects WHERE id=?", (pid,)).fetchone()
    return json.loads(row["repos"]) if row else []


def _latest_repair(conn, pid: str, number: int):
    return conn.execute(
        "SELECT * FROM runs WHERE project_id=? AND number=? AND result='modified' "
        "ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()


def project_info(conn, row, repos: list) -> AndroidProject:
    """Admin-facing switches and readiness; members get None from db.project()."""
    single = len(repos) == 1
    value = AndroidProject(single_repo=single)
    cfg = config(conn, row["id"])
    if cfg is not None:
        value.configured = True
        value.enabled = bool(cfg["enabled"])
        value.auto_build = bool(cfg["auto_build"])
        value.package_name = cfg["package_name"]
        value.build_ready = bool(cfg["command"])
        value.restore = shared.listed_json(cfg["restore"])
        value.watch = shared.listed_json(cfg["watch"])
    value.reasons = [] if single else ["Android 预览仅支持单仓库项目"]
    return value


def views(conn, pid: str, number: int | None) -> list[BuildPreview]:
    """The registered build platforms of an issue, or of the project when number is None,
    each with its latest run. A disabled platform keeps a ready preview on display for
    viewing, stopping, closing and reopening, but never for new builds. The latest run is
    the newest of the platform's builds and the releases that carried an uploaded package."""
    entries = []
    for cfg in conn.execute(
        "SELECT * FROM build_configs WHERE project_id=? AND platform=? ORDER BY platform",
        (pid, BUILDER),
    ).fetchall():
        platform = cfg["platform"]
        run = conn.execute(
            "SELECT r.id, r.result, r.error, r.stage, b.step, b.origin, a.label, "
            "a.version_name, a.version_code, a.size, a.sha256, a.package_name, "
            "a.cert_sha256, a.ready_at, a.removed_at FROM runs r "
            "LEFT JOIN build_runs b ON b.run_id=r.id LEFT JOIN apks a ON a.run_id=r.id "
            "WHERE r.project_id=? AND r.number IS ? AND ("
            "(r.stage='build' AND b.platform=?) OR (?='android' AND r.stage='release' AND a.run_id IS NOT NULL)) "
            "ORDER BY r.id DESC LIMIT 1",
            (pid, number, platform, platform),
        ).fetchone()
        detail = None
        status = "idle"
        if run and run["stage"] == "release":
            # 管理员上传的安装包挂在发布记录上；发布作废或安装包被移除后显示为已移除。
            live = run["result"] == "released" and not run["removed_at"]
            status = "ready" if live else "stopped"
            detail = AndroidPreview(
                source="upload",
                label=run["label"],
                version_name=run["version_name"],
                version_code=run["version_code"],
                size=run["size"],
                sha256=run["sha256"],
                package_name=run["package_name"],
                cert_sha256=run["cert_sha256"],
                ready_at=run["ready_at"],
                download_url=f"/api/projects/{pid}/runs/{run['id']}/apk"
                if live
                else "",
                qr_url=f"/api/projects/{pid}/runs/{run['id']}/apk/qr.png"
                if live
                else "",
            )
        elif run:
            status = run["result"]
            detail = AndroidPreview(
                step=run["step"],
                origin=run["origin"] if run["origin"] in ORIGIN_LABEL else "manual",
            )
            if run["ready_at"] and not run["removed_at"]:
                # 构建出的安装包就绪后与上传的一样提供下载；字段在收集并校验通过时写入 apks。
                detail = AndroidPreview(
                    step=run["step"],
                    origin=run["origin"] if run["origin"] in ORIGIN_LABEL else "manual",
                    source="build",
                    label=run["label"],
                    version_name=run["version_name"],
                    version_code=run["version_code"],
                    size=run["size"],
                    sha256=run["sha256"],
                    package_name=run["package_name"],
                    cert_sha256=run["cert_sha256"],
                    ready_at=run["ready_at"],
                    download_url=f"/api/projects/{pid}/runs/{run['id']}/apk",
                    qr_url=f"/api/projects/{pid}/runs/{run['id']}/apk/qr.png",
                )
        if not cfg["enabled"] and status != "ready":
            continue
        entries.append(
            BuildPreview(
                platform=platform,
                enabled=bool(cfg["enabled"]),
                auto=bool(cfg["auto_build"]),
                status=status,
                run_id=run["id"] if run else None,
                error=run["error"] if run else "",
                reserved=platform != BUILDER,
                android=detail,
            )
        )
    return entries


def enqueue(
    conn,
    pid: str,
    number: int,
    *,
    platform: str = BUILDER,
    origin: str,
    actor: str,
    retire: list | None = None,
) -> int | None:
    """Persist a queued build run inside the caller's write transaction.

    Only Git-free checks happen here (single repository, one repair commit, enabled and
    authorized); the executor compares the build control plane later. The issue's previous
    run of this platform is stopped in the same transaction; other platforms are left
    alone, and a platform that is already ready keeps the issue in retest. The uploaded
    packages the build replaces are given up here too: their files land in `retire` for
    the caller to delete once the transaction has committed."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise PreviewError("隔离预览副本内不能构建安装包")
    if platform != BUILDER:
        raise PreviewError(f"{NAME[platform]} 预览尚未支持构建")
    cfg = config(conn, pid, platform)
    if not cfg or not cfg["enabled"]:
        raise PreviewError(f"项目未启用 {NAME[platform]} 预览")
    if not cfg["command"]:
        raise PreviewError(
            "项目未登记构建命令，请先在 Mac 上用 bugpilot android set --build-command 登记"
        )
    if origin == "auto" and not cfg["auto_build"]:
        return None
    repos = _repos(conn, pid)
    if len(repos) != 1:
        raise PreviewError("Android 预览仅支持单仓库项目")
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
        "WHERE r.project_id=? AND r.number=? AND b.platform=? "
        "AND r.result IN ('queued','building','uploading','ready')",
        (pid, number, platform),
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
            f"{label(platform, old['id'])} 已被新运行替换",
        )
        # 被替换的那一轮若已产出安装包，它随之不再提供。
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
            f"{NAME[platform]} 构建 · 提交 {fix[:8]} · {ORIGIN_LABEL[origin]}",
            run["branch"],
            json.dumps([f"{repos[0]['name']}: {fix}"]),
        ),
    ).lastrowid
    conn.execute(
        "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,?,?)",
        (run_id, platform, origin),
    )
    db.event(
        conn,
        pid,
        number,
        "build",
        actor,
        f"{NAME[platform]} 构建 #{run_id} 已加入队列（{detail}）",
    )
    from ..preview import settle

    settle(conn, pid, number)
    return run_id


def enqueue_auto(
    conn, pid: str, number: int, actor: str = "Worker", retire: list | None = None
) -> int | None:
    """Inside the transaction that records a finished repair; touches Git only when `--watch` is configured."""
    cfg = config(conn, pid, BUILDER)
    watch = shared.listed_json(cfg["watch"]) if cfg else []
    if cfg and cfg["enabled"] and cfg["auto_build"] and cfg["command"] and watch:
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
                    f"已跳过 {NAME[BUILDER]} 自动构建：本次修复未改动监听路径（{'、'.join(watch)}）",
                )
                return None
    try:
        return enqueue(conn, pid, number, origin="auto", actor=actor, retire=retire)
    except PreviewError:
        return None


def label(platform: str, run_id: int) -> str:
    return f"{NAME[platform]} 预览 #{run_id}"


def stop_run(
    conn, pid: str, number: int | None, run_id: int, outcome: str, actor: str
) -> list[Path]:
    """Inside the caller's write transaction: stop one build run and keep the audit
    trail; a package it built is given up with it. The issue's retest state is
    recomputed by the caller (preview.settle). The files are returned for deletion
    once the transaction has committed."""
    conn.execute(
        "UPDATE runs SET result='stopped', finished_at=? WHERE id=? "
        "AND result IN ('queued','building','uploading','ready')",
        (db.now(), run_id),
    )
    row = conn.execute(
        "SELECT r.commits, b.platform FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=?",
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
            f"{label(row['platform'], run_id)}（提交 {short}）{outcome}",
        )
    return _remove(conn, [run_id], db.now())


def _has_offered(conn, pid: str) -> bool:
    """Whether any uploaded or built package is still available for this project."""
    return (
        conn.execute(
            "SELECT 1 FROM apks a JOIN runs r ON r.id=a.run_id "
            "WHERE r.project_id=? AND a.removed_at='' LIMIT 1",
            (pid,),
        ).fetchone()
        is not None
    )


def pending(conn, pid: str | None = None) -> list[int]:
    """Runs that are queued or building; what "in progress" means for the Android platform."""
    sql = (
        "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE b.platform='android' AND r.result IN ('queued','building','uploading')"
    )
    args: tuple = ()
    if pid:
        sql += " AND r.project_id=?"
        args = (pid,)
    return [row[0] for row in conn.execute(sql + " ORDER BY r.id", args)]


def cancel_pending(
    conn, pid: str, *, origin: str | None, reason: str, actor: str
) -> list[int]:
    """Authorization revoked: stop the Android runs that have not reached ready (one origin
    or all); ready previews stay viewable."""
    sql = (
        "SELECT r.id, r.number, b.platform FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.project_id=? AND r.stage='build' AND b.platform='android' "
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
                f"{label(row['platform'], row['id'])} 已取消：{reason}",
            )
        stopped.append(row["id"])
    return stopped


def set_enabled(conn, pid: str, value: bool, actor: str) -> None:
    """Inside the API's write transaction: the project switch of Android previews."""
    cfg = config(conn, pid)
    if value:
        if cfg is None:
            raise PreviewError("请先在 Mac 上用命令行登记包名与签名证书")
        if project_info(conn, {"id": pid}, _repos(conn, pid)).reasons:
            raise PreviewError("Android 预览仅支持单仓库项目")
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
            conn, pid, origin=None, reason="项目已停用 Android 预览", actor=actor
        )


def set_auto_build(conn, pid: str, value: bool, actor: str) -> None:
    """修复后自动构建：默认关闭，与确认后自动合入分别授权。"""
    cfg = config(conn, pid)
    if cfg is None or not cfg["enabled"]:
        raise PreviewError("请先启用 Android 预览")
    conn.execute(
        "UPDATE build_configs SET auto_build=?, updated_at=? WHERE project_id=? AND platform=?",
        (int(value), db.now(), pid, BUILDER),
    )
    if not value:
        cancel_pending(
            conn, pid, origin="auto", reason="已关闭修复后自动构建", actor=actor
        )


# ---- 安装包：上传校验、随发布附上、替换与清理 ---------------------------------------------------------------

MAX_APK = 512 * 1024 * 1024
STAGED_SECONDS = 24 * 3600
INSPECT_TIMEOUT = 120
PACKAGE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
_BADGING_PACKAGE = re.compile(
    r"^package: name='([^']*)' versionCode='([^']*)' versionName='([^']*)'", re.M
)
_BADGING_LABEL = re.compile(r"^application-label:'(.*)'$", re.M)
_BADGING_ANY_LABEL = re.compile(r"^application-label(?:-[A-Za-z0-9_-]+)?:'(.*)'$", re.M)
# 旧版 apksigner 写「Signer #1 certificate SHA-256 digest」，新版按签名方案或轮换写「V2 Signer: …」/「Signer (minSdkVersion=…)」。
_CERTIFICATE = re.compile(
    r"^(?:Signer (?:#\d+|\([^)]+\))|V\d Signer(?: #\d+)?):? certificate SHA-256 digest: ([0-9a-fA-F]{64})$",
    re.M,
)


def root() -> Path:
    """数据根的 apks/：暂存的上传与已附上的安装包，只有本机用户可读。"""
    folder = db.home() / "apks"
    shared.private_dir(folder)
    return folder


def apk_path(run_id: int) -> Path:
    return root() / f"{run_id}.apk"


def staged_path(token: str) -> Path:
    return root() / f"staged-{token}.apk"


def discard(paths: list[Path]) -> None:
    """Delete package files once the transaction that gave them up has committed."""
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


def sdk() -> Path:
    value = os.getenv("ANDROID_HOME") or os.getenv("ANDROID_SDK_ROOT")
    if value:
        return Path(value).expanduser()
    candidates = (
        Path.home() / "Library" / "Android" / "sdk",
        Path("/opt/homebrew/share/android-commandlinetools"),
        Path("/usr/local/share/android-commandlinetools"),
    )
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[0]


def _version_key(name: str) -> tuple[tuple[int, ...], int, str]:
    base = name.split("-", 1)[0]
    nums = tuple(int(part) for part in re.findall(r"\d+", base)[:4])
    return (nums, 0 if "-" in name else 1, name)


def _valid_java(candidate: Path) -> Path | None:
    if not candidate.is_file():
        return None
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if (
        not resolved.is_file()
        or resolved == Path("/usr/bin/java")
        or resolved.parent.name != "bin"
        or "JavaVM.framework" in resolved.parts
    ):
        return None
    return resolved


def _find_java() -> Path | None:
    """Locate a real JDK java binary across JAVA_HOME, SDKMAN, macOS java_home,
    Homebrew, system JVMs, Android Studio JBR, managed installs and PATH."""
    candidates: list[Path] = []
    java_home = os.getenv("JAVA_HOME")
    if java_home:
        candidates.append(Path(java_home).expanduser() / "bin" / "java")
    candidates.append(
        Path.home() / ".sdkman" / "candidates" / "java" / "current" / "bin" / "java"
    )
    if Path("/usr/libexec/java_home").is_file():
        try:
            done = subprocess.run(
                ["/usr/libexec/java_home"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if done.returncode == 0 and done.stdout.strip():
                candidates.append(Path(done.stdout.strip()) / "bin" / "java")
        except (OSError, subprocess.SubprocessError):
            pass
    for prefix in (Path("/opt/homebrew/opt"), Path("/usr/local/opt")):
        candidates.append(prefix / "openjdk" / "bin" / "java")
        if prefix.is_dir():
            versioned = sorted(
                prefix.glob("openjdk@*"),
                key=lambda folder: _version_key(folder.name),
                reverse=True,
            )
            candidates.extend(folder / "bin" / "java" for folder in versioned)
    jvms = Path("/Library/Java/JavaVirtualMachines")
    if jvms.is_dir():
        for jdk in sorted(
            jvms.glob("*.jdk"),
            key=lambda folder: _version_key(folder.name),
            reverse=True,
        ):
            candidates.append(jdk / "Contents" / "Home" / "bin" / "java")
    for app_root in (Path("/Applications"), Path.home() / "Applications"):
        candidates.append(
            app_root
            / "Android Studio.app"
            / "Contents"
            / "jbr"
            / "Contents"
            / "Home"
            / "bin"
            / "java"
        )
    for candidate in candidates:
        found = _valid_java(candidate)
        if found is not None:
            return found
    # launchd may not have mise/asdf shims or an active JAVA_HOME.
    for _, java, _ in detect.installed_java(detect._Plan(db.home().resolve())):
        if found := _valid_java(java):
            return found
    which_java = shutil.which("java")
    return _valid_java(Path(which_java)) if which_java else None


def tools() -> tuple[Path, Path, Path]:
    """aapt2, apksigner.jar and the java that runs it: the newest build-tools of the
    Android SDK and a real JDK. Nothing is verified without all three."""
    build_tools = sdk() / "build-tools"
    found = sorted(
        (
            jar.parent.parent
            for jar in build_tools.glob("*/lib/apksigner.jar")
            if (jar.parent.parent / "aapt2").is_file()
        ),
        key=lambda folder: _version_key(folder.name),
        reverse=True,
    )
    java = _find_java()
    if not found or java is None:
        raise PreviewError(
            "缺少校验安装包的工具：需要 Android SDK 的 build-tools（aapt2 与 apksigner）"
            "和可用的 JDK（JAVA_HOME、SDKMAN、Homebrew 或系统已安装的 JDK）"
        )
    # 沙箱按真实路径放行：工具路径常包含符号链接，走链接会被拦下。
    folder = found[0].resolve()
    return folder / "aapt2", folder / "lib" / "apksigner.jar", java


def _tool(argv, *, profile: str, scratch: Path, failure: str) -> str:
    try:
        done = subprocess.run(
            [isolation.SANDBOX, "-p", profile, *map(str, argv)],
            cwd=scratch,
            env={"PATH": "/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=INSPECT_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise PreviewError("读取安装包超时") from None
    if done.returncode != 0:
        raise PreviewError(failure)
    return done.stdout.decode("utf-8", "replace")


def inspect(path: Path, repos: list[str]) -> dict:
    """Read a package's identity with the Android build tools. They run in a sandbox
    with no network and nothing to read but the package and the tools themselves."""
    aapt2, signer, java = tools()
    with tempfile.TemporaryDirectory(prefix="bugpilot-apk-") as name:
        scratch = Path(name)
        profile = shared.sandbox_profile(
            deny=shared.default_deny(repos),
            read=[path, aapt2.parent, java.parents[1]],
            write=[scratch],
            network="none",
        )
        badging = _tool(
            [aapt2, "dump", "badging", path],
            profile=profile,
            scratch=scratch,
            failure="不是有效的 Android 安装包，读不出包名与版本",
        )
        certs = _tool(
            [java, "-XX:-UsePerfData", "-jar", signer, "verify", "--print-certs", path],
            profile=profile,
            scratch=scratch,
            failure="安装包的签名校验未通过：可能没有签名或已被改动",
        )
    package = _BADGING_PACKAGE.search(badging)
    digests = [digest.lower() for digest in _CERTIFICATE.findall(certs)]
    if not package or not digests:
        raise PreviewError("读不出安装包的包名、版本或签名证书")
    label = _BADGING_LABEL.search(badging) or _BADGING_ANY_LABEL.search(badging)
    return {
        "package_name": package[1],
        "version_code": int(package[2]) if package[2].isdigit() else 0,
        "version_name": package[3],
        "label": label[1] if label else "",
        "cert_sha256": digests[0],
        "certs": set(digests),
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
    """Keep a freshly uploaded package for a release once it matches the project's
    registration. The caller removes `path` when this raises."""
    cfg = config(conn, pid)
    if cfg is None:
        raise PreviewError(
            "项目未登记 Android 预览，请先在 Mac 上用命令行登记包名与签名证书"
        )
    if not cfg["cert_sha256"]:
        raise PreviewError(
            "项目未登记签名证书指纹，请先在 Mac 上用 bugpilot android set 登记"
        )
    if info is None:
        info = inspect(path, repos)
    if info["package_name"] != cfg["package_name"]:
        raise PreviewError(
            f"包名不符：安装包是 {info['package_name']}，登记的是 {cfg['package_name']}"
        )
    if cfg["cert_sha256"] not in info["certs"]:
        raise PreviewError("签名证书与登记的不一致")
    token = secrets.token_urlsafe(18)
    target = staged_path(token)
    os.replace(path, target)
    target.chmod(0o600)
    conn.execute(
        "INSERT INTO apk_uploads(token,project_id,user_id,size,sha256,package_name,"
        "version_name,version_code,label,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            token,
            pid,
            user_id,
            size,
            sha256,
            info["package_name"],
            info["version_name"],
            info["version_code"],
            info["label"],
            db.now(),
        ),
    )
    return {
        "token": token,
        **{
            key: info[key]
            for key in ("package_name", "version_name", "version_code", "label")
        },
        "size": size,
        "sha256": sha256,
    }


def sweep(conn) -> list[Path]:
    """Files to drop: staged uploads nobody published within a day, and what a rolled-back
    or interrupted request left behind (a staged name without its row, an old partial)."""
    cutoff = datetime.now(UTC) - timedelta(seconds=STAGED_SECONDS)
    stale = []
    for row in conn.execute(
        "SELECT token FROM apk_uploads WHERE created_at<?",
        (cutoff.isoformat(timespec="milliseconds"),),
    ).fetchall():
        conn.execute("DELETE FROM apk_uploads WHERE token=?", (row["token"],))
        stale.append(staged_path(row["token"]))
    known = {row[0] for row in conn.execute("SELECT token FROM apk_uploads")}
    for path in root().iterdir():
        name = path.name
        orphan = (
            name.startswith("staged-")
            and name.endswith(".apk")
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
    """Forget one staged upload of a project; None when there is no such upload."""
    cursor = conn.execute(
        "DELETE FROM apk_uploads WHERE token=? AND project_id=?", (token, pid)
    )
    return staged_path(token) if cursor.rowcount else None


def _remove(conn, run_ids: list[int], now: str) -> list[Path]:
    """Mark packages removed and name the files to delete; the rows stay as the record."""
    files = []
    for run_id in run_ids:
        cursor = conn.execute(
            "UPDATE apks SET removed_at=? WHERE run_id=? AND removed_at=''",
            (now, run_id),
        )
        conn.execute(
            "DELETE FROM install_tokens WHERE run_id=? AND platform='android'",
            (run_id,),
        )
        if cursor.rowcount:
            files.append(apk_path(run_id))
    return files


def _short(commits: str) -> str:
    values = json.loads(commits)
    return repair.commit_oid(values[0])[:8] if values else ""


def remove_uploads(conn, pid: str, number: int) -> list[Path]:
    """Mark the issue's uploaded packages removed. Closing, reopening and a new build go
    through here; the rows stay as the record and the files are returned for deletion
    after commit."""
    return _remove(
        conn,
        [
            row[0]
            for row in conn.execute(
                "SELECT a.run_id FROM apks a JOIN runs r ON r.id=a.run_id "
                "WHERE r.project_id=? AND r.number=? AND a.removed_at=''",
                (pid, number),
            )
        ],
        db.now(),
    )


def attach(conn, pid: str, number: int, token: str) -> None:
    """Inside the release's write transaction: move a staged package onto the release
    that was just recorded. A package this one replaces has been given up already, in
    the same transaction."""
    released = conn.execute(
        "SELECT id FROM runs WHERE project_id=? AND number=? AND stage='release' "
        "ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    row = conn.execute(
        "SELECT * FROM apk_uploads WHERE token=? AND project_id=?", (token, pid)
    ).fetchone()
    path = staged_path(token)
    if released is None or row is None or not path.is_file():
        raise PreviewError("上传的安装包已失效，请重新上传")
    conn.execute(
        "INSERT INTO apks(run_id,size,sha256,package_name,version_name,version_code,label,"
        "cert_sha256,ready_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            released["id"],
            row["size"],
            row["sha256"],
            row["package_name"],
            row["version_name"],
            row["version_code"],
            row["label"],
            config(conn, pid)["cert_sha256"],
            db.now(),
        ),
    )
    conn.execute("DELETE FROM apk_uploads WHERE token=?", (token,))
    target = apk_path(released["id"])
    os.replace(path, target)
    target.chmod(0o600)


def revoke(
    conn, pid: str, number: int, run_id: int, outcome: str, actor: str
) -> list[Path]:
    """停止并移除一份上传的安装包：无同次发布的另一端安装包时一并停止该发布记录，问题由 preview.settle 重新判定。"""
    has_live_ipa = conn.execute(
        "SELECT 1 FROM ipas WHERE run_id=? AND removed_at='' LIMIT 1", (run_id,)
    ).fetchone()
    if not has_live_ipa:
        conn.execute(
            "UPDATE runs SET result='stopped', finished_at=? WHERE id=? AND stage='release' "
            "AND result='released'",
            (db.now(), run_id),
        )
    files = _remove(conn, [run_id], db.now())
    row = conn.execute(
        "SELECT r.commits, a.version_name FROM runs r JOIN apks a ON a.run_id=r.id "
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
            f"安装包 {row['version_name']}（提交 {_short(row['commits'])}）{outcome}",
        )
    return files


def relinquish(conn, pid: str, number: int, outcome: str, actor: str) -> list[Path]:
    """关闭与打回：问题的每一份上传安装包都不再提供下载，时间线各记一条。"""
    rows = conn.execute(
        "SELECT r.commits, a.version_name FROM apks a JOIN runs r ON r.id=a.run_id "
        "WHERE r.project_id=? AND r.number=? AND a.removed_at=''",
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
            f"安装包 {row['version_name']}（提交 {_short(row['commits'])}）{outcome}",
        )
    return files


def fingerprint(cer: Path) -> str:
    """SHA-256 of an X.509 certificate, the value apksigner reports for a signer.
    The file is read once; DER and PEM both work."""
    try:
        data = cer.read_bytes()
    except OSError as exc:
        raise PreviewError(f"读不到证书文件：{cer}") from exc
    if b"-----BEGIN CERTIFICATE-----" in data:
        match = re.search(
            rb"-----BEGIN CERTIFICATE-----(.*?)-----END CERTIFICATE-----", data, re.S
        )
        if match:
            try:
                data = base64.b64decode(re.sub(rb"\s+", b"", match[1]), validate=True)
            except ValueError as exc:
                raise PreviewError(
                    "不是有效的证书文件（DER 或 PEM 编码的 X.509 证书）"
                ) from exc
    if len(data) < 64 or data[0] != 0x30:
        raise PreviewError("不是有效的证书文件（DER 或 PEM 编码的 X.509 证书）")
    return hashlib.sha256(data).hexdigest()


_KEYTOOL_SHA256 = re.compile(r"\bSHA-?256:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){31})\b")
_KEYTOOL_OWNER = re.compile(r"^\s*Owner:\s*(.+)$", re.M)


def debug_keystore_path() -> Path:
    """Host Android debug keystore path (overridable via `BUGPILOT_ANDROID_DEBUG_KEYSTORE` in tests)."""
    override = os.getenv("BUGPILOT_ANDROID_DEBUG_KEYSTORE", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".android" / "debug.keystore"


def _find_keytool() -> Path | None:
    java = _find_java()
    if java is None:
        return None
    sibling = java.parent / "keytool"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling.resolve()
    sys_kt = Path("/usr/bin/keytool")
    if sys_kt.is_file() and os.access(sys_kt, os.X_OK):
        return sys_kt
    return None


def keystore_fingerprint(
    keystore: Path, storepass: str, alias: str = ""
) -> tuple[str, str]:
    """Extract `(cert_sha256, owner)` from a JKS/PKCS12 keystore via `keytool` without saving secrets."""
    if not storepass:
        raise PreviewError("密钥库口令不能为空")
    try:
        st = keystore.lstat()
    except OSError as exc:
        raise PreviewError(f"读不到密钥库文件：{keystore}") from exc
    if (
        not os.path.isfile(keystore)
        or os.path.islink(keystore)
        or not (0 < st.st_size <= 1024 * 1024)
    ):
        raise PreviewError(f"密钥库文件无效或超过 1 MiB：{keystore}")
    java = _find_java()
    keytool = _find_keytool()
    if java is None or keytool is None:
        raise PreviewError("未找到可用的 JDK keytool，无法读取密钥库签名指纹")
    argv = [
        str(keytool),
        "-list",
        "-v",
        "-keystore",
        str(keystore),
        "-storepass:env",
        "BP_KS_PASS",
    ]
    if alias.strip():
        argv.extend(["-alias", alias.strip()])
    try:
        proc = subprocess.run(
            argv,
            env={
                "PATH": "/usr/bin:/bin",
                "JAVA_HOME": str(java.parents[1]),
                "JAVA_TOOL_OPTIONS": "-Duser.language=en -XX:-UsePerfData",
                "LC_ALL": "C",
                "BP_KS_PASS": storepass,
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PreviewError("调用 keytool 读取密钥库超时或失败") from exc
    if proc.returncode != 0:
        raise PreviewError(
            "无法读取密钥库指纹：请核对密钥库文件、口令或 keyAlias 是否正确"
        )
    match = _KEYTOOL_SHA256.search(proc.stdout)
    if not match:
        raise PreviewError("密钥库中未找到有效的 SHA-256 签名证书指纹")
    digest = match.group(1).replace(":", "").lower()
    owner_match = _KEYTOOL_OWNER.search(proc.stdout)
    owner = owner_match.group(1).strip()[:72] if owner_match else ""
    return digest, owner


def ensure_debug_keystore(path: Path | None = None) -> tuple[Path, str]:
    """Read (or initialize on demand) the standard Android debug keystore and return `(path, sha256)`."""
    ks = (path or debug_keystore_path()).expanduser()
    if ks.is_symlink():
        raise PreviewError(f"拒绝使用符号链接 Debug 密钥库：{ks}")
    if ks.is_file():
        digest, _ = keystore_fingerprint(ks, "android", "androiddebugkey")
        return ks, digest
    if ks.exists():
        raise PreviewError(f"Debug 密钥库路径不是普通文件：{ks}")
    java = _find_java()
    keytool = _find_keytool()
    if java is None or keytool is None:
        raise PreviewError(
            "未找到可用的 JDK keytool，无法初始化本机 Android Debug 密钥库"
        )
    ks.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [
                str(keytool),
                "-genkeypair",
                "-noprompt",
                "-keystore",
                str(ks),
                "-storepass:env",
                "BP_KS_PASS",
                "-keypass:env",
                "BP_KS_PASS",
                "-alias",
                "androiddebugkey",
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-validity",
                "10950",
                "-dname",
                "CN=Android Debug,O=Android,C=US",
            ],
            env={
                "PATH": "/usr/bin:/bin",
                "JAVA_HOME": str(java.parents[1]),
                "JAVA_TOOL_OPTIONS": "-Duser.language=en -XX:-UsePerfData",
                "LC_ALL": "C",
                "BP_KS_PASS": "android",
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PreviewError("初始化本机 Android Debug 密钥库失败") from exc
    if proc.returncode != 0 or not ks.is_file():
        raise PreviewError("初始化本机 Android Debug 密钥库未成功")
    ks.chmod(0o600)
    digest, _ = keystore_fingerprint(ks, "android", "androiddebugkey")
    return ks, digest


def parse_key_properties(
    repo_path: Path, *, include_secret: bool = False
) -> dict[str, object] | None:
    """Read-only inspection of `android/key.properties` or `key.properties` inside `repo_path`."""
    try:
        root_resolved = repo_path.resolve(strict=True)
    except OSError:
        return None
    for rel in ("android/key.properties", "key.properties"):
        prop_file = repo_path / rel
        try:
            if (
                prop_file.is_symlink()
                or not prop_file.is_file()
                or not prop_file.resolve(strict=True).is_relative_to(root_resolved)
                or prop_file.lstat().st_size > 64 * 1024
            ):
                continue
            raw_text = prop_file.read_bytes().decode("utf-8-sig", "replace")
        except OSError:
            continue
        props: dict[str, str] = {}
        for raw_line in raw_text.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith(("#", "!")):
                continue
            sep_idx = -1
            for idx, ch in enumerate(stripped):
                if ch in ("=", ":") and (idx == 0 or stripped[idx - 1] != "\\"):
                    sep_idx = idx
                    break
            if sep_idx <= 0:
                continue
            key = stripped[:sep_idx].strip()
            val = (
                stripped[sep_idx + 1 :].strip().replace("\\:", ":").replace("\\=", "=")
            )
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            props[key] = val
        store_file = props.get("storeFile", "").strip()
        if not store_file:
            continue
        ks_path: Path | None = None
        ks_rel = ""
        raw_ks = Path(store_file).expanduser()
        search_candidates = (
            [raw_ks]
            if raw_ks.is_absolute()
            else [
                prop_file.parent / store_file,
                prop_file.parent / "app" / store_file,
                repo_path / store_file,
            ]
        )
        for cand in search_candidates:
            try:
                if cand.is_symlink() or not cand.is_file():
                    continue
                resolved_cand = cand.resolve(strict=True)
                ks_path = resolved_cand
                if resolved_cand.is_relative_to(root_resolved):
                    ks_rel = resolved_cand.relative_to(root_resolved).as_posix()
                break
            except OSError:
                continue
        store_pass = props.get("storePassword", "")
        result: dict[str, object] = {
            "prop_rel": rel,
            "store_file": store_file,
            "keystore_path": ks_path,
            "keystore_rel": ks_rel,
            "key_alias": props.get("keyAlias", "").strip(),
            "has_password": bool(store_pass),
        }
        if include_secret:
            result["store_password"] = store_pass
        return result
    return None


def discover_signing_candidates(
    repo_path: Path,
    package_name: str = "",
    *,
    include_host_debug: bool = True,
) -> list[dict[str, object]]:
    """Read-only discovery of Android signing certificates from keystores, built APKs, and debug keystore."""
    results: list[dict[str, object]] = []
    seen_digests: set[str] = set()
    seen_keystores: set[Path] = set()

    key_props = parse_key_properties(repo_path, include_secret=True)
    if key_props is not None:
        prop_rel = str(key_props["prop_rel"])
        ks_path = key_props.get("keystore_path")
        ks_rel = str(key_props.get("keystore_rel") or "")
        alias = str(key_props.get("key_alias") or "")
        store_pass = str(key_props.get("store_password") or "")
        if isinstance(ks_path, Path):
            seen_keystores.add(ks_path)
            disp = ks_rel or ks_path.name
            extracted = False
            if store_pass:
                for try_alias in [alias, ""] if alias else [""]:
                    try:
                        digest, owner = keystore_fingerprint(
                            ks_path, store_pass, try_alias
                        )
                        seen_digests.add(digest)
                        results.append(
                            {
                                "kind": "ready",
                                "source": "keystore",
                                "cert_sha256": digest,
                                "subject": f"工程签名密钥库（{disp}）",
                                "hint": f"来自 {prop_rel}"
                                + (f" · {owner}" if owner else " · 已自动读取指纹"),
                            }
                        )
                        extracted = True
                        break
                    except PreviewError:
                        continue
            if not extracted:
                results.append(
                    {
                        "kind": "keystore_prompt",
                        "source": "keystore",
                        "keystore_path": str(ks_path),
                        "key_alias": alias,
                        "subject": f"从工程签名密钥库提取（{disp}）",
                        "hint": f"来自 {prop_rel}，选中后输入一次口令提取 SHA-256 指纹",
                    }
                )

    try:
        root_resolved = repo_path.resolve(strict=True)
    except OSError:
        root_resolved = repo_path
    ks_Prompt_count = 0
    for folder in (
        repo_path,
        repo_path / "android",
        repo_path / "android" / "app",
        repo_path / "app",
        repo_path / "keystore",
    ):
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            entries = sorted(folder.iterdir())
        except OSError:
            continue
        for entry in entries:
            if (
                entry.is_symlink()
                or not entry.is_file()
                or entry.suffix.lower() not in (".jks", ".keystore", ".p12")
            ):
                continue
            try:
                resolved_ks = entry.resolve(strict=True)
                if (
                    resolved_ks in seen_keystores
                    or not resolved_ks.is_relative_to(root_resolved)
                    or entry.lstat().st_size > 1024 * 1024
                ):
                    continue
            except OSError:
                continue
            seen_keystores.add(resolved_ks)
            rel_ks = resolved_ks.relative_to(root_resolved).as_posix()
            results.append(
                {
                    "kind": "keystore_prompt",
                    "source": "keystore",
                    "keystore_path": str(resolved_ks),
                    "key_alias": "",
                    "subject": f"从仓库密钥库提取（{rel_ks}）",
                    "hint": "选中后在终端隐藏输入一次口令提取 SHA-256 指纹（不保存口令）",
                }
            )
            ks_Prompt_count += 1
            if ks_Prompt_count >= 4:
                break

    has_apk_tools = False
    try:
        tools()
        has_apk_tools = True
    except PreviewError:
        has_apk_tools = False

    if has_apk_tools:
        apk_candidates: list[tuple[float, Path]] = []
        for pattern in (
            "build/app/outputs/flutter-apk/*.apk",
            "app/build/outputs/apk/*/*.apk",
            "android/app/build/outputs/apk/*/*.apk",
        ):
            for apk_file in repo_path.glob(pattern):
                try:
                    if apk_file.is_symlink() or not apk_file.is_file():
                        continue
                    resolved_apk = apk_file.resolve(strict=True)
                    if not resolved_apk.is_relative_to(root_resolved):
                        continue
                    st = apk_file.stat()
                    if 0 < st.st_size <= MAX_APK:
                        apk_candidates.append((st.st_mtime, resolved_apk))
                except OSError:
                    continue
        apk_candidates.sort(key=lambda item: item[0], reverse=True)
        for _, apk_file in apk_candidates[:3]:
            try:
                info = inspect(apk_file, [])
            except PreviewError:
                continue
            if package_name and info["package_name"] != package_name:
                continue
            digest = str(info["cert_sha256"]).lower()
            if digest in seen_digests:
                continue
            seen_digests.add(digest)
            rel_apk = apk_file.relative_to(root_resolved).as_posix()
            results.append(
                {
                    "kind": "ready",
                    "source": "apk",
                    "cert_sha256": digest,
                    "subject": f"已有构建包签名（{rel_apk}）",
                    "hint": f"{info['package_name']} v{info['version_name']} · 免口令直接复用",
                }
            )

    if include_host_debug:
        dbg_ks = debug_keystore_path()
        default_dbg = Path.home() / ".android" / "debug.keystore"
        dbg_disp = "~/.android/debug.keystore" if dbg_ks == default_dbg else str(dbg_ks)
        if dbg_ks.is_file() and not dbg_ks.is_symlink():
            try:
                digest, _ = keystore_fingerprint(dbg_ks, "android", "androiddebugkey")
                if digest not in seen_digests:
                    seen_digests.add(digest)
                    results.append(
                        {
                            "kind": "ready",
                            "source": "debug",
                            "cert_sha256": digest,
                            "subject": f"本机 Android Debug 默认签名（{dbg_disp}）",
                            "hint": "零配置开箱即用，适合新初始化项目与内部测试包",
                        }
                    )
            except PreviewError:
                pass
        elif not dbg_ks.exists() and _find_keytool() is not None:
            results.append(
                {
                    "kind": "debug_init",
                    "source": "debug",
                    "keystore_path": str(dbg_ks),
                    "subject": f"初始化并使用本机 Android Debug 默认签名（{dbg_disp}）",
                    "hint": "适合尚未配置签名的新 Flutter / Android 项目，零证书一键完成",
                }
            )
    return results


def _stage_debug_keystore_if_matched(home: Path, expected_sha256: str, log) -> None:
    """Copy single `debug.keystore` into isolated `home/.android` only when its SHA-256 matches registration."""
    if not expected_sha256:
        return
    dbg_ks = debug_keystore_path()
    if not dbg_ks.is_file() or dbg_ks.is_symlink():
        return
    try:
        actual_digest, _ = keystore_fingerprint(dbg_ks, "android", "androiddebugkey")
        if actual_digest != expected_sha256.lower():
            return
        data = shared.read_regular(dbg_ks, 256 * 1024)
    except (PreviewError, OSError):
        return
    android_dir = home / ".android"
    shared.private_dir(android_dir)
    target = android_dir / "debug.keystore"
    target.write_bytes(data)
    target.chmod(0o600)
    log.write("== 已置入本机 Android Debug 签名密钥库（匹配登记指纹） ==\n".encode())


# ---- 执行器：从修复提交构建安装包 ----------------------------------------------------------------------

WORKER = "android-worker"
RUN_SECONDS = 2100
INSTALL_SECONDS, BUILD_SECONDS = 900, 1200
SOURCE_FILES, SOURCE_FILE, SOURCE_TOTAL = 20000, 32 * 1024 * 1024, 256 * 1024 * 1024
# 构建控制面文件（Gradle、构建脚本、原生工程与 Vite 配置）：修复提交动了它们，与动了 package.json 一样不予构建。
GRADLE_CONTROL = re.compile(
    r"(?:^|/)[^/]+\.gradle(?:\.kts)?$|(?:^|/)gradle\.properties$"
    r"|(?:^|/)gradle-wrapper\.properties$|(?:^|/)gradle-wrapper\.jar$"
    r"|(?:^|/)gradlew(?:\.bat)?$|(?:^|/)gradle\.lockfile$"
    r"|(?:^|/)libs\.versions\.toml$|(?:^|/)buildSrc/"
    r"|(?:^|/)scripts/|(?:^|/)native/|(?:^|/)vite\.config\.[^/]+$"
)
_guard = shared.Guard(lambda: shared.previews_root() / "android", WORKER)


def run_dir(pid: str, run_id: int) -> Path:
    return shared.previews_root() / "android" / pid / f"run-{run_id}"


def log_path(run_id: int) -> Path:
    return db.home() / "logs" / "android" / f"run-{run_id}.log"


def cache_dir(pid: str) -> Path:
    """This project's npm and Pub caches; warm after the first build."""
    return isolation.cache_home() / "android" / pid


def gradle_cache_dir() -> Path:
    """Shared managed Gradle user home across Android preview builds."""
    return isolation.cache_home() / "android" / "gradle-home"


_WRAPPER_DIST_RE = re.compile(r"^\s*distributionUrl\s*=\s*(.+)$", re.MULTILINE)
_SAFE_DIST_NAME = re.compile(r"[A-Za-z0-9._-]+\Z")
_GRADLE_MIRROR_INIT = "bugpilot-mirror.gradle"
_GRADLE_MIRROR_SCRIPT = """// Managed by BugPilot: prepend Aliyun Maven mirrors while keeping official repos as fallback.
def bugpilotMirrors = [
    "https://maven.aliyun.com/repository/public",
    "https://maven.aliyun.com/repository/google",
    "https://maven.aliyun.com/repository/gradle-plugin",
]
def bugpilotPrependMirrors = { handler ->
    if (handler == null) return
    def existing = handler.findAll { it instanceof org.gradle.api.artifacts.repositories.MavenArtifactRepository }
        .collect { it.url?.toString()?.replaceAll('/+$', '') }
    bugpilotMirrors.reverseEach { mirrorUrl ->
        if (!existing.contains(mirrorUrl)) {
            def repo = handler.maven { url = uri(mirrorUrl) }
            handler.remove(repo)
            handler.addFirst(repo)
        }
    }
}
beforeSettings { settings ->
    bugpilotPrependMirrors(settings.pluginManagement.repositories)
    try {
        bugpilotPrependMirrors(settings.dependencyResolutionManagement.repositories)
    } catch (Throwable ignored) {}
}
gradle.settingsEvaluated { settings ->
    def failOnProjectRepos = false
    try {
        def mode = settings.dependencyResolutionManagement.repositoriesMode.getOrNull()
        failOnProjectRepos = (mode != null && mode.name() == "FAIL_ON_PROJECT_REPOS")
    } catch (Throwable ignored) {}
    settings.gradle.allprojects { proj ->
        bugpilotPrependMirrors(proj.buildscript.repositories)
        if (!failOnProjectRepos) {
            try {
                bugpilotPrependMirrors(proj.repositories)
            } catch (Throwable ignored) {}
        }
    }
}
"""


def _host_gradle_ro_cache(
    host_gradle: Path | None = None,
) -> tuple[Path, Path] | None:
    """Return `(caches_dir, modules_2_dir)` of the host `~/.gradle` if safe to mount read-only.

    Only `caches/modules-2` is exposed to the Seatbelt sandbox (read-only); host
    `gradle.properties`, `init.d` and write access remain completely blocked.
    """
    base = (host_gradle or (Path.home() / ".gradle")).expanduser()
    try:
        if base.is_symlink() or not base.is_dir() or base.lstat().st_uid != os.getuid():
            return None
        caches = base / "caches"
        modules_2 = caches / "modules-2"
        if (
            caches.is_symlink()
            or not caches.is_dir()
            or caches.lstat().st_uid != os.getuid()
            or modules_2.is_symlink()
            or not modules_2.is_dir()
            or modules_2.lstat().st_uid != os.getuid()
        ):
            return None
        caches_resolved = caches.resolve(strict=True)
        modules_resolved = modules_2.resolve(strict=True)
        if not modules_resolved.is_relative_to(caches_resolved):
            return None
        return caches_resolved, modules_resolved
    except OSError:
        return None


def _wrapper_dist_names(source: Path) -> list[str]:
    """Extract safe Gradle wrapper distribution names (e.g. `gradle-8.14.4-all`) from the repo."""
    names: list[str] = []
    for rel in (
        "gradle/wrapper/gradle-wrapper.properties",
        "android/gradle/wrapper/gradle-wrapper.properties",
    ):
        prop_file = source / rel
        if not prop_file.is_file() or prop_file.is_symlink():
            continue
        try:
            text = shared.read_regular(prop_file, 64 * 1024).decode("utf-8", "ignore")
        except OSError:
            continue
        match = _WRAPPER_DIST_RE.search(text)
        if not match:
            continue
        raw_url = match.group(1).strip().replace("\\:", ":")
        tail = raw_url.rsplit("/", 1)[-1].split("?", 1)[0]
        if tail.endswith(".zip"):
            tail = tail[:-4]
        if tail and _SAFE_DIST_NAME.fullmatch(tail) and ".." not in tail:
            if tail not in names:
                names.append(tail)
    return names


def _seed_gradle_wrapper_from_host(
    source: Path,
    gradle_home: Path,
    *,
    host_gradle: Path | None = None,
) -> list[str]:
    """Clone already-extracted Gradle wrapper distributions from host `~/.gradle/wrapper/dists`."""
    base = (host_gradle or (Path.home() / ".gradle")).expanduser()
    try:
        if base.is_symlink() or not base.is_dir() or base.lstat().st_uid != os.getuid():
            return []
        host_dists = base / "wrapper" / "dists"
        if host_dists.is_symlink() or not host_dists.is_dir():
            return []
    except OSError:
        return []

    seeded: list[str] = []
    for dist_name in _wrapper_dist_names(source):
        src_dist = host_dists / dist_name
        try:
            if (
                src_dist.is_symlink()
                or not src_dist.is_dir()
                or src_dist.lstat().st_uid != os.getuid()
            ):
                continue
            entries = sorted(src_dist.iterdir())
        except OSError:
            continue
        for hash_dir in entries:
            try:
                if (
                    hash_dir.is_symlink()
                    or not hash_dir.is_dir()
                    or hash_dir.lstat().st_uid != os.getuid()
                    or not _SAFE_DIST_NAME.fullmatch(hash_dir.name)
                ):
                    continue
                if not any(
                    f.is_file() and not f.is_symlink() and f.name.endswith(".zip.ok")
                    for f in hash_dir.iterdir()
                ):
                    continue
            except OSError:
                continue
            dest_hash = gradle_home / "wrapper" / "dists" / dist_name / hash_dir.name
            if dest_hash.is_dir() and any(
                f.is_file() and f.name.endswith(".zip.ok") for f in dest_hash.iterdir()
            ):
                break
            if shared.clone_tree_if_missing(hash_dir, dest_hash):
                seeded.append(dist_name)
                break
    return seeded


def _repo_uses_aliyun_mirror(source: Path) -> bool:
    """Whether the project's own Gradle config explicitly uses Aliyun Maven mirrors."""
    for rel in (
        "settings.gradle",
        "settings.gradle.kts",
        "build.gradle",
        "build.gradle.kts",
        "android/settings.gradle",
        "android/settings.gradle.kts",
        "android/build.gradle",
        "android/build.gradle.kts",
    ):
        candidate = source / rel
        if not candidate.is_file() or candidate.is_symlink():
            continue
        try:
            text = shared.read_regular(candidate, 256 * 1024).decode("utf-8", "ignore")
        except OSError:
            continue
        if "maven.aliyun.com" in text:
            return True
    return False


def _sync_gradle_mirror_init(source: Path, gradle_home: Path) -> bool:
    """Manage `$GRADLE_USER_HOME/init.d/bugpilot-mirror.gradle` on demand.

    Written only when the project already opts into Aliyun mirrors (so included builds such
    as Flutter's `:gradle` inherit the same mirror) or when direct Maven Central TLS fails.
    Removed otherwise so direct/overseas environments stay untouched.
    """
    init_dir = gradle_home / "init.d"
    script_path = init_dir / _GRADLE_MIRROR_INIT
    need_mirror = _repo_uses_aliyun_mirror(source) or host.maven_mirror_recommended()
    if not need_mirror:
        try:
            script_path.unlink()
        except OSError:
            pass
        return False
    shared.private_dir(init_dir)
    temp = init_dir / f".{_GRADLE_MIRROR_INIT}.{secrets.token_hex(4)}.tmp"
    temp.write_text(_GRADLE_MIRROR_SCRIPT, encoding="utf-8")
    temp.chmod(0o600)
    os.replace(temp, script_path)
    return True


def executor_running(run_id: int | None = None) -> bool:
    """Whether a live build executor of this user holds the lock, optionally for one run."""
    return _guard.running(run_id)


def _run_row(conn, run_id: int) -> dict | None:
    """The run with everything the executor needs; `fix` is attached from commits."""
    row = conn.execute(
        "SELECT r.*, b.origin FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=? AND b.platform=?",
        (run_id, BUILDER),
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
    """Why the run may not continue; "" while the project and its authorization allow it."""
    row = conn.execute(
        "SELECT r.project_id, b.origin FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=? AND b.platform=?",
        (run_id, BUILDER),
    ).fetchone()
    if row is None:
        return "运行已删除"
    cfg = config(conn, row["project_id"])
    if not cfg or not cfg["enabled"]:
        return "项目已停用 Android 预览"
    if row["origin"] == "auto" and not cfg["auto_build"]:
        return "已关闭修复后自动构建"
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return "隔离预览副本内禁止构建"
    return ""


def recipe(cfg) -> tuple[list[str], list[str], list[str]]:
    """(command, restored paths, package globs) of a registration; malformed parts are empty."""
    return _listed(cfg["command"]), _listed(cfg["restore"]), _listed(cfg["apk"])


def _listed(raw: str) -> list[str]:
    return shared.listed_json(raw)


def _relative(values: list[str], what: str) -> list[str]:
    return shared.relative_paths(values, what)


def _ignored(repo: Path, git_home: Path, name: str) -> bool:
    return shared.git_ignored(repo, git_home, name)


def _control_hashes(source: Path) -> dict[str, str]:
    """Snapshot hashes of npm + Flutter + Gradle/script control-plane files before and after install."""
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
            if GRADLE_CONTROL.search(rel) or shared.FLUTTER_CONTROL_RE.search(rel):
                path = Path(root_dir) / fname
                if path.is_file() and not path.is_symlink():
                    hashes[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _repo(row: dict, git_home: Path) -> repair.Repo:
    """Validate the source commit and the build control plane. A project-level run builds
    the registered baseline head, which may be a root or merge commit and has no repair
    parent to inspect; install-time control-plane checks still apply."""
    try:
        repo = wechat._repo(row, git_home)
    except PreviewError as exc:
        if "微信预览" in str(exc):
            raise PreviewError(str(exc).replace("微信预览", "Android 预览")) from None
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
        and (GRADLE_CONTROL.search(name) or shared.FLUTTER_CONTROL_RE.search(name))
        and not shared.is_version_only_manifest_commit(
            repo.source, git_home, f"{row['fix']}^", row["fix"], name
        )
    )
    if hits:
        raise PreviewError(
            "修复提交改动了 Flutter、Gradle 或构建控制面文件：" + "、".join(hits)
        )
    return repo


def _node(source: Path, fallback: str = "") -> tuple[Path, Path, str]:
    """(node, npm, version) the repository declares (or registered fallback); nothing is ever installed."""
    try:
        node, npm, version, _ = wechat.resolve_node(source, fallback)
    except PreviewError as exc:
        if "兜底" in str(exc):
            raise PreviewError("仓库未声明 Node.js 版本，无法安装依赖或构建") from None
        raise
    return node, npm, version


def _link(source: Path, names: list[str], repo: Path, git_home: Path) -> list[Path]:
    return shared.link_restored(source, names, repo, git_home)


def _select_jdk(source: Path, default_java: Path, fallback_java: str = "") -> Path:
    """Prefer a trusted JDK matching the project's Gradle Java version constraint."""
    gradle_files = (
        "build.gradle",
        "build.gradle.kts",
        "app/build.gradle",
        "app/build.gradle.kts",
        "android/build.gradle",
        "android/build.gradle.kts",
        "android/app/build.gradle",
        "android/app/build.gradle.kts",
    )
    texts: list[str] = []
    for rel in gradle_files:
        candidate = source / rel
        if candidate.is_file() and not candidate.is_symlink():
            try:
                texts.append(candidate.read_bytes().decode("utf-8", "ignore"))
            except OSError:
                continue
    combined = "\n".join(texts)
    majors = [
        int(m[0] or m[1] or m[2])
        for m in re.findall(
            r"VERSION_(\d+)|JavaLanguageVersion\.of\(\s*(\d+)\s*\)|jvmToolchain\(\s*(\d+)\s*\)",
            combined,
        )
        if (m[0] or m[1] or m[2]).isdigit()
    ]
    if not majors:
        if fallback_java:
            from .. import guides

            resolved = guides.resolve_toolchain_executable(
                "java", fallback_java, source
            )
            if resolved is not None:
                return resolved[1].parents[1].resolve()
        return default_java.parents[1]
    target_major = max(majors)
    plan = detect._Plan(source)
    inventory = detect.installed_java(plan)
    exact = next((item for item in inventory if item[0][0] == target_major), None)
    if exact is not None:
        return exact[2].resolve()
    compat = next((item for item in inventory if item[0][0] >= target_major), None)
    if compat is not None:
        return compat[2].resolve()
    return default_java.parents[1]


def _flutter_env(
    flutter_sdk: Path,
    fvm_dir: Path | None,
    fvm_cache: Path | None,
    home: Path,
    tmp: Path,
    pub_cache: Path,
) -> dict[str, str]:
    pub_url, storage_url = host.resolve_pub_urls()
    path_parts = [str(flutter_sdk / "bin")]
    if fvm_dir:
        path_parts.append(str(fvm_dir))
    path_parts.append("/usr/bin:/bin:/usr/sbin:/sbin")
    env = {
        "PATH": ":".join(dict.fromkeys(path_parts)),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "LANG": "en_US.UTF-8",
        "CI": "true",
        "SSL_CERT_FILE": "/private/etc/ssl/cert.pem",
        "FLUTTER_ROOT": str(flutter_sdk),
        "FLUTTER_SUPPRESS_ANALYTICS": "true",
        "PUB_CACHE": str(pub_cache),
        "PUB_HOSTED_URL": pub_url,
        "FLUTTER_STORAGE_BASE_URL": storage_url,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if fvm_cache is not None:
        env["FVM_CACHE_PATH"] = str(fvm_cache)
    return env


def _build_env(
    node_dir: str | None,
    home: Path,
    tmp: Path,
    npm_cache: Path,
    jdk: Path,
    sdk_home: Path,
    gradle_home: Path,
    *,
    flutter_sdk: Path | None = None,
    fvm_dir: Path | None = None,
    fvm_cache: Path | None = None,
    pub_cache: Path | None = None,
    gradle_ro_cache: Path | None = None,
) -> dict:
    """The whole environment of the build command: nothing is inherited, so no proxy,
    credential or user setting reaches it. The JVM is kept on an IPv4 stack because the
    sandbox's localhost rules do not match its IPv4-mapped IPv6 loopback addresses, and
    every JVM writes its temporary files inside the run: Java on macOS ignores TMPDIR."""
    path_parts = []
    if flutter_sdk is not None:
        path_parts.append(str(flutter_sdk / "bin"))
    if fvm_dir is not None:
        path_parts.append(str(fvm_dir))
    if node_dir:
        path_parts.append(f"{node_dir}/bin")
    path_parts.append(f"{jdk}/bin")
    path_parts.append("/usr/bin:/bin:/usr/sbin:/sbin")
    env = {
        "PATH": ":".join(dict.fromkeys(path_parts)),
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "LANG": "en_US.UTF-8",
        "CI": "true",
        "SSL_CERT_FILE": "/private/etc/ssl/cert.pem",
        "npm_config_cache": str(npm_cache),
        "npm_config_userconfig": str(home / ".npmrc"),
        "npm_config_globalconfig": str(home / "npmrc-global"),
        "npm_config_update_notifier": "false",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
        "JAVA_HOME": str(jdk),
        "ANDROID_HOME": str(sdk_home),
        "ANDROID_SDK_ROOT": str(sdk_home),
        "GRADLE_USER_HOME": str(gradle_home),
        "GRADLE_OPTS": "-Dorg.gradle.daemon=false",
        "JAVA_TOOL_OPTIONS": (
            f"-Djava.net.preferIPv4Stack=true -Djava.io.tmpdir={tmp} -Duser.home={home}"
        ),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }
    if gradle_ro_cache is not None:
        env["GRADLE_RO_DEP_CACHE"] = str(gradle_ro_cache)
    if (home / ".android").is_dir():
        env["ANDROID_USER_HOME"] = str(home / ".android")
    if flutter_sdk is not None and pub_cache is not None:
        pub_url, storage_url = host.resolve_pub_urls()
        env.update(
            FLUTTER_ROOT=str(flutter_sdk),
            FLUTTER_SUPPRESS_ANALYTICS="true",
            PUB_CACHE=str(pub_cache),
            PUB_HOSTED_URL=pub_url,
            FLUTTER_STORAGE_BASE_URL=storage_url,
            JAVA_TOOL_OPTIONS=(
                f"-Djava.net.preferIPv4Stack=true -Djava.io.tmpdir={tmp} -Duser.home={home}"
            ),
        )
        if fvm_cache is not None:
            env["FVM_CACHE_PATH"] = str(fvm_cache)
        # Flutter CLI ignores JAVA_HOME when Android Studio bundles a newer JBR (e.g. JDK 25)
        # unless `jdk-dir` is explicitly configured in `$HOME/.config/flutter/settings`.
        if home.is_dir():
            flutter_cfg = home / ".config" / "flutter"
            shared.private_dir(home / ".config")
            shared.private_dir(flutter_cfg)
            (flutter_cfg / "settings").write_text(
                json.dumps(
                    {"jdk-dir": str(jdk), "enable-analytics": False},
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
    return env


def _mark(run_id: int, step: str) -> None:
    """Which phase the card shows while the executor is between steps."""
    with db.connect(write=True) as conn:
        conn.execute("UPDATE build_runs SET step=? WHERE run_id=?", (step, run_id))


def _collect(source: Path, globs: list[str], run_id: int) -> tuple[Path, int, str]:
    """Copy the one package the recipe names out of the snapshot to where the kept
    packages live; returns (path, size, SHA-256)."""
    _relative(globs, "产物规则")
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
    target = apk_path(run_id)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.part")
    try:
        with found[0].open("rb") as origin, temp.open("xb") as out:
            while chunk := origin.read(1 << 20):
                size += len(chunk)
                if size > MAX_APK:
                    raise PreviewError("构建出的安装包超过 512 MiB")
                digest.update(chunk)
                out.write(chunk)
        temp.chmod(0o600)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    return target, size, digest.hexdigest()


def _bind(conn, row: dict, info: dict, size: int, digest: str) -> tuple[bool, bool]:
    """就绪事务：复核运行与授权；问题级仍绑定最新修复，项目级复核登记基线头。"""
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
        # 另一端已就绪时问题已在待复测：本端就绪同样成立，测试版本由 settle 重算。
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
    name = info["label"] or info["package_name"]
    conn.execute(
        "UPDATE runs SET result='ready', finished_at=?, summary=?, heartbeat=? WHERE id=?",
        (
            now,
            f"Android 安装包 {info['version_name']} · 提交 {row['fix'][:8]} · "
            f"{ORIGIN_LABEL[row['origin']]}",
            int(time.time()),
            rid,
        ),
    )
    conn.execute("UPDATE build_runs SET step='ready' WHERE run_id=?", (rid,))
    conn.execute(
        "INSERT INTO apks(run_id,size,sha256,package_name,version_name,version_code,label,"
        "cert_sha256,ready_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            rid,
            size,
            digest,
            info["package_name"],
            info["version_name"],
            info["version_code"],
            info["label"],
            config(conn, pid)["cert_sha256"],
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
        f"Android 安装包已就绪（{name} {info['version_name']}，提交 {row['fix'][:8]}）",
    )
    woke = bool(
        notify.enqueue(
            conn,
            "preview.apk_ready",
            pid,
            number,
            detail=(
                f"Android 安装包已就绪（{name} {info['version_name']}，提交 {row['fix'][:8]}），"
                "到问题详情页扫码安装"
            ),
        )
    )
    return True, woke


def _next() -> int | None:
    """The oldest queued Android build, if any."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
            "WHERE r.stage='build' AND b.platform='android' AND r.result='queued' "
            "ORDER BY r.id LIMIT 1"
        ).fetchone()
    return row["id"] if row else None


def _work() -> bool:
    """Queued or unfinished Android work: only then is an executor started."""
    with db.connect() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE r.stage='build' AND b.platform='android' "
                "AND r.result IN ('queued','building','uploading') "
                "LIMIT 1"
            ).fetchone()
        )


def wake() -> subprocess.Popen | None:
    """Start a detached executor after a queue change or the minute tick."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return None
    log = db.home() / "logs" / "android" / "worker.log"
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
    """The minute wake-up, before the repair Worker takes its own lock: recover what a
    crash left behind and start an executor when there is anything to do."""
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
    """With the lock held and no executor alive: leftover building runs failed. A queued
    run is not evidence of a crash."""
    reason = "执行器中断，本轮未完成；请新建运行重试"
    for row in conn.execute(
        "SELECT r.project_id, r.number, r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.stage='build' AND b.platform='android' "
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
                f"Android 构建 #{row['id']} {reason}",
            )


def cleanup_project(pid: str) -> None:
    """Drop this project's Android build caches and run directories after project removal."""
    for folder in (cache_dir(pid), shared.previews_root() / "android" / pid):
        if folder.exists() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)


def _gradle_dirs() -> list[Path]:
    """Existing Gradle installation directories across SDKMAN, Homebrew, GRADLE_HOME, and PATH."""
    candidates: list[Path] = []
    gradle_home = os.getenv("GRADLE_HOME")
    if gradle_home:
        candidates.append(Path(gradle_home).expanduser())
    candidates.extend(
        (
            Path.home() / ".sdkman" / "candidates" / "gradle",
            Path.home() / ".local" / "share" / "mise" / "installs" / "gradle",
            Path.home() / ".asdf" / "installs" / "gradle",
            Path("/opt/homebrew/opt/gradle"),
            Path("/usr/local/opt/gradle"),
        )
    )
    which_gradle = shutil.which("gradle")
    if which_gradle:
        resolved = Path(which_gradle).resolve()
        if resolved.parent.name == "bin":
            candidates.append(resolved.parents[1])
    found: list[Path] = []
    for candidate in candidates:
        if candidate.is_dir():
            resolved = candidate.resolve()
            if resolved not in found:
                found.append(resolved)
    return found


def _drop(run: Path) -> None:
    """Only a managed run directory with its marker is ever deleted."""
    if run.exists() and not run.is_symlink() and (run / shared.MARKER).is_file():
        shutil.rmtree(run)
    try:
        next(run.parent.iterdir())
    except StopIteration:
        run.parent.rmdir()
    except OSError:
        pass


def janitor(previous: dict) -> None:
    """Holding the lock: drop leftovers of failed, stopped, replaced or deleted runs and
    the temporary directories of ready ones; failures only reach the local log."""
    root = shared.previews_root() / "android"
    if not root.is_dir():
        return
    with db.connect() as conn:
        states = {
            row["id"]: row["result"]
            for row in conn.execute(
                "SELECT r.id, r.result FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE b.platform='android'"
            )
        }
    child = previous.get("child")
    if isinstance(child, int) and child > 0:
        # The step a crashed executor was running; its session outlived the leader.
        shared.end_processes(shared.session_members(child), grace=1)
    notes = []
    for project in sorted(root.iterdir()):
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
                    shared.end_processes(shared.leftovers(run), grace=1)
                    for name in ("source", "home", "tmp", "fvm"):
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
        log = db.home() / "logs" / "android" / "janitor.log"
        shared.private_dir(log.parent)
        with log.open("ab") as out:
            out.write(shared.scrub(f"{db.now()} 未清理：{'；'.join(notes)}\n".encode()))


def stop(run_id: int) -> None:
    """After the API wrote the target state: an executor still holding the run ends and
    cleans it; a run nobody uses is removed here. Queued work is then woken."""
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
    """The database and the page only ever get a short classified reason."""
    if isinstance(exc, PreviewError):
        return shared.scrub(str(exc)[:300].encode()).decode()
    if isinstance(exc, repair.RepairError):
        return f"仓库 Git 检查未通过：{exc}"[:300]
    return f"本机执行异常（{type(exc).__name__}），请查看 bugpilot log"


class StepFailed(PreviewError):
    """A step exited non-zero; apart from the run itself, only the install step retries it."""


class Executor:
    """Holds the Android lock and drains queued builds one at a time."""

    def __init__(self):
        self.signal = threading.Event()
        self.checked = 0.0
        self.run_id = 0
        self.run_path: Path | None = None
        self.allowed = ("building",)

    def on_signal(self, signum, frame):
        self.signal.set()

    def cancelled(self) -> bool:
        """Cancel protocol: re-check at once after a signal, otherwise every two seconds —
        the run is still active and its authorization still holds."""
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
        """Heartbeats are informational; nothing is ever killed on wall-clock age."""
        if self.run_id:
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE runs SET heartbeat=? WHERE id=?",
                    (int(time.time()), self.run_id),
                )

    def _step(self, name, argv, cwd, env, profile, log, timeout: float) -> None:
        log.write(f"\n== {name} ==\n".encode())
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
        # 尽力结束残留进程（含脱离进程组的 Kotlin/Gradle 守护进程）；产物仍由父进程重新校验。
        stray = list(
            dict.fromkeys(
                [
                    *shared.session_members(leader),
                    *(
                        shared.leftovers(self.run_path)
                        if self.run_path is not None
                        else ()
                    ),
                ]
            )
        )
        if shared.end_processes(stray, grace=3):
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
            wechat._empty_npm_config(run / "home")
            with shared.RunLog(log_path(run_id)) as log:
                log.write(
                    f"== Android 构建 #{run_id} · {ORIGIN_LABEL[row['origin']]} · "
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
            self.run_id = 0
            self.run_path = None
            _guard.update(0)

    def _claim(self, run_id: int) -> dict | None:
        """Re-check that the run is still queued and authorized, then advance it to building."""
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
            """The whole run is bounded by a monotonic clock, not by any wall-clock heartbeat."""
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
        npm_cache, gradle_home, pub_cache = (
            cache / "npm",
            gradle_cache_dir(),
            cache / "pub",
        )
        shared.private_dir(cache)
        shared.private_dir(npm_cache)
        shared.private_dir(gradle_home.parent)
        shared.private_dir(gradle_home)
        shared.private_dir(pub_cache)
        node_dir, read = None, [source, home, tmp]
        flutter_sdk: Path | None = None
        flutter_sdk_mirror: Path | None = None
        fvm_mirror: Path | None = None
        fvm_dir: Path | None = None
        fvm_cache: Path | None = None
        flutter_locks: list[Path] = []
        has_npm = (source / "package-lock.json").is_file()
        has_flutter = (source / "pubspec.yaml").is_file()
        node_fallback = str(repo_toolchains.get("node") or "")
        flutter_fallback = str(repo_toolchains.get("flutter") or "")
        java_fallback = str(repo_toolchains.get("java") or "")
        if has_npm:
            node, npm, version = _node(source, node_fallback)
            log.write(f"== Node.js {version}（仓库声明） ==\n".encode())
            runtime = node.resolve().parent.parent
            before = _control_hashes(source)
            _mark(row["id"], "install")
            env = wechat._env(node, home, tmp, npm_cache)
            profile = shared.sandbox_profile(
                deny=deny,
                read=[source, home, tmp, runtime, npm_cache],
                write=[source, home, tmp, npm_cache],
                network="https",
            )
            # 公共源偶尔重置连接：已下载的包留在缓存里，重试接着用，总时长仍限在安装时限内。
            deadline = time.monotonic() + INSTALL_SECONDS
            for attempt in (1, 2, 3):
                try:
                    self._step(
                        "依赖安装",
                        [node, npm, "ci", "--no-audit", "--no-fund"],
                        source,
                        env,
                        profile,
                        log,
                        budget(deadline - time.monotonic()),
                    )
                    break
                except StepFailed:
                    if attempt == 3 or deadline - time.monotonic() < 60:
                        raise
                    log.write(f"== 依赖安装重试 {attempt + 1}/3 ==\n".encode())
            # 安装阶段允许生命周期脚本联网执行，因此构建前复核控制面文件未被改写。
            if _control_hashes(source) != before:
                raise PreviewError(
                    "安装阶段改写了 package.json、锁文件或构建配置，已停止"
                )
            node_dir, read = str(runtime), [*read, runtime]
        elif not has_flutter:
            log.write("== 没有 npm 或 Flutter 依赖清单，跳过依赖安装 ==\n".encode())
            try:
                node, _, _ = _node(source, node_fallback)
                runtime = node.resolve().parent.parent
                node_dir, read = str(runtime), [*read, runtime]
            except PreviewError:
                pass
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
                source, fallback_version=flutter_fallback
            )
            flutter_locks = shared.flutter_sdk_lock_literals(flutter_sdk)
            fvm_mirror = run / "fvm"
            flutter_bin, flutter_sdk_mirror = shared.stage_flutter_sdk_mirror(
                flutter_sdk, flutter_ver, fvm_mirror
            )
            sdk_origin = (
                "FVM" if fvm_cache and flutter_sdk.is_relative_to(fvm_cache) else "本机"
            )
            log.write(f"== Flutter {flutter_ver}（{sdk_origin}） ==\n".encode())
            before = _control_hashes(source)
            _mark(row["id"], "install")
            f_env = _flutter_env(
                flutter_sdk_mirror, fvm_dir, fvm_mirror, home, tmp, pub_cache
            )
            seeded_pub = shared.seed_pub_cache_from_host(
                source, pub_cache, pub_url=f_env["PUB_HOSTED_URL"]
            )
            if seeded_pub:
                log.write(
                    f"== 已复用本机 Pub 缓存：{seeded_pub} 个依赖包 ==\n".encode()
                )
            f_read = [
                source,
                home,
                tmp,
                fvm_mirror,
                flutter_sdk,
                pub_cache,
                *fvm_reads,
                *([fvm_cache] if fvm_cache is not None else []),
            ]
            f_profile = shared.sandbox_profile(
                deny=deny,
                read=f_read,
                write=[source, home, tmp, fvm_mirror, pub_cache],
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
                        f_env,
                        f_profile,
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
                    f_env,
                    shared.sandbox_profile(
                        deny=deny,
                        read=f_read,
                        write=[source, home, tmp, fvm_mirror, pub_cache],
                        network="none",
                        write_literals=flutter_locks,
                    ),
                    log,
                    budget(120),
                )
            if _control_hashes(source) != before:
                raise PreviewError(
                    "依赖安装阶段改写了 pubspec、锁文件或构建配置，已停止"
                )
            read = [
                *read,
                fvm_mirror,
                flutter_sdk,
                pub_cache,
                *fvm_reads,
                *([fvm_cache] if fvm_cache is not None else []),
            ]
        # 托管输入在依赖安装之后才挂回：允许生命周期脚本联网的那一步读不到它们。
        read.extend(_link(source, restore, repo.source, git_home))
        auto_reads, auto_labels = shared.auto_link_ignored_inputs(
            source, repo.source, git_home, platform="android"
        )
        if auto_reads:
            read.extend(auto_reads)
            log.write(
                f"== 已自动关联本地未入库配置：{'、'.join(auto_labels)} ==\n".encode()
            )
        _stage_debug_keystore_if_matched(home, cfg["cert_sha256"], log)
        _, _, java = tools()
        jdk = _select_jdk(source, java, java_fallback)
        sdk_home = sdk().resolve()
        host_ro = _host_gradle_ro_cache()
        seeded_wrappers = _seed_gradle_wrapper_from_host(source, gradle_home)
        if seeded_wrappers:
            log.write(
                f"== 已复用本机 Gradle Wrapper 缓存：{'、'.join(seeded_wrappers)} ==\n".encode()
            )
        if host_ro is not None:
            log.write(
                "== 已只读挂载本机 Gradle 依赖缓存（~/.gradle/caches/modules-2） ==\n".encode()
            )
        if _sync_gradle_mirror_init(source, gradle_home):
            log.write(
                "== 已启用受管 Gradle 国内镜像初始化脚本（保留官方源兜底） ==\n".encode()
            )
        _mark(row["id"], "compile")
        compile_reads = [*read, jdk, sdk_home, npm_cache, gradle_home, *_gradle_dirs()]
        if host_ro is not None:
            compile_reads.append(host_ro[1])
        compile_writes = [source, home, tmp, npm_cache, gradle_home]
        if flutter_sdk_mirror is not None and fvm_mirror is not None:
            compile_writes.extend([fvm_mirror, pub_cache])
        self._step(
            "构建安装包",
            command,
            source,
            _build_env(
                node_dir,
                home,
                tmp,
                npm_cache,
                jdk,
                sdk_home,
                gradle_home,
                flutter_sdk=flutter_sdk_mirror,
                fvm_dir=fvm_dir,
                fvm_cache=fvm_mirror,
                pub_cache=pub_cache if flutter_sdk_mirror is not None else None,
                gradle_ro_cache=host_ro[0] if host_ro is not None else None,
            ),
            shared.sandbox_profile(
                deny=deny,
                read=compile_reads,
                write=compile_writes,
                network="local",
                write_literals=flutter_locks,
            ),
            log,
            budget(BUILD_SECONDS),
        )
        _mark(row["id"], "pack")
        self._check()
        path, size, digest = _collect(source, globs, row["id"])
        for name in ("source", "home", "tmp", "fvm"):
            shutil.rmtree(run / name, ignore_errors=True)
        try:
            info = inspect(path, registered_repos)
            if (
                info["package_name"] != cfg["package_name"]
                or cfg["cert_sha256"] not in info["certs"]
            ):
                raise PreviewError(
                    "构建出的安装包与登记不符：包名或签名证书不一致，未保留"
                )
        except PreviewError:
            discard([path])
            raise
        with db.connect(write=True) as conn:
            bound, woke = _bind(conn, row, info, size, digest)
        if not bound:
            discard([path])
            raise Cancelled("就绪复核未通过")
        # 安装包在 apks/ 里，就绪的运行目录不再需要。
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
                        f"Android 构建 #{run_id} 失败：{reason}",
                    )
                    should_wake = bool(
                        notify.enqueue(
                            conn,
                            "preview.apk_failed",
                            row["project_id"],
                            row["number"],
                            detail=f"Android 构建 #{run_id} 失败：{reason}",
                        )
                    )
        if should_wake:
            notify.wake()
        discard([apk_path(run_id)])
        _drop(run)

    def _abandon(self, run_id: int, run: Path, reason: str) -> None:
        """Cancelled or timed out: the API already wrote the target state, or a timeout is
        recorded as a failure; the late result only cleans up after itself."""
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
            discard([apk_path(run_id)])
            _drop(run)


def run() -> int:
    """`bugpilot android-worker`: the only process that builds packages."""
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


def _java_label(java: Path) -> str:
    """Human-readable JDK version/name across SDKMAN, macOS .jdk bundles, JBR, and Homebrew."""
    parents = java.parents
    if len(parents) > 3 and parents[1].name == "Home" and parents[2].name == "Contents":
        bundle = parents[3]
        if bundle.name.endswith(".jdk"):
            if len(parents) > 4 and parents[4].name != "JavaVirtualMachines":
                return parents[4].name
            return bundle.stem
        if bundle.name == "jbr":
            return "Android Studio JBR"
    if len(parents) > 2 and parents[1].name == "libexec":
        return parents[2].name
    return parents[1].name if len(parents) > 1 else java.name


def _tool_line() -> str:
    """The build-tools and the Java a package needs, by version; raises when one is missing."""
    aapt2, _, java = tools()
    return f"校验与构建工具：build-tools {aapt2.parent.name} · Java {_java_label(java)} · 就绪"


def doctor() -> list[str]:
    """Offline readiness of the tools and registered projects; local checks only."""
    try:
        line = _tool_line()
        aapt2, _, java = tools()
        lines = [
            line,
            f"build-tools {aapt2.parent} · Java {java.parents[1]} · Android SDK {sdk()}",
        ]
    except PreviewError as exc:
        lines = [f"Android 预览不可用：{exc}"]
    with db.connect() as conn:
        for row in conn.execute("SELECT id, name FROM projects ORDER BY id"):
            cfg = config(conn, row["id"])
            if cfg is None:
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
        "android", help="Android 安装包预览：登记包名、签名证书与构建配方"
    )
    commands = cli.add_subparsers(dest="android", required=True)
    for name, help_text in (
        ("set", "登记包名、签名证书指纹与构建配方（证书只读一次，不保存）"),
        ("show", "显示登记、构建配方与工具就绪状态"),
        ("remove", "删除登记"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
        if name == "set":
            command.add_argument("--package", help="安装包的包名（applicationId）")
            command.add_argument(
                "--cert", type=Path, help="签名证书文件（.cer，DER 或 PEM）"
            )
            command.add_argument(
                "--cert-sha256",
                metavar="HEX",
                help="直接指定 64 位签名证书 SHA-256 指纹（免导出 .cer 文件）",
            )
            command.add_argument(
                "--build-command",
                metavar="命令",
                help="在修复提交的快照根目录执行的构建命令，如「node scripts/build.mjs」",
            )
            command.add_argument(
                "--restore",
                metavar="路径",
                action="append",
                help="挂回快照的仓库内被忽略路径（只读），可重复",
            )
            command.add_argument(
                "--apk",
                metavar="规则",
                action="append",
                help="安装包产物相对快照根目录的匹配规则，可重复，合起来须恰好匹配一个文件",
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
                help="保存登记的同时启用 Android 预览",
            )
            command.add_argument(
                "--auto-build",
                action="store_true",
                help="保存登记的同时启用修复后自动构建（需已登记构建命令）",
            )


def _registered(conn, pid: str) -> str:
    cfg = config(conn, pid)
    if cfg is None:
        return "尚未登记 Android 预览。"
    digest = cfg["cert_sha256"]
    switches = ["已启用"] if cfg["enabled"] else ["未启用"]
    if cfg["enabled"] and cfg["auto_build"]:
        switches.append("修复后自动构建")
    switches.append("已登记构建命令" if cfg["command"] else "未登记构建命令")
    return (
        f"包名 {cfg['package_name']} · 签名证书指纹 {digest[:16]}…"
        f" · {'、'.join(switches)}"
    )


def _recipe_text(conn, pid: str) -> str:
    """The build recipe and the tools a build needs, for `show`."""
    cfg = config(conn, pid)
    if cfg is None:
        return ""
    command, restore, globs = recipe(cfg)
    watch = shared.listed_json(cfg["watch"])
    if not command:
        lines = ["构建配方：未登记，只能附上上传的安装包"]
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
    """At registration: each restored path exists in the repository and is ignored by Git."""
    repos = json.loads(row["repos"])
    if len(repos) != 1:
        raise PreviewError("Android 预览仅支持单仓库项目")
    shared.check_restorable(Path(repos[0]["path"]), names)


def run_cli(args) -> int:
    stale: list[Path] = []
    with db.connect(write=args.android != "show") as conn:
        row = projects.find(conn, args.project)
        pid = row["id"]
        if args.android == "show":
            print(
                f"{pid}  {row['name']}\n{_registered(conn, pid)}\n{_recipe_text(conn, pid)}"
            )
        elif args.android == "remove":
            # 登记删掉后卡片不再列出这一端，还在提供的安装包就没人能停了：先请管理员处理。
            if pending(conn, pid) or _has_offered(conn, pid):
                raise PreviewError(
                    "项目有进行中的 Android 构建，或仍有随发布提供的安装包，"
                    "请先停止或关闭相关问题再删除登记"
                )
            conn.execute(
                "DELETE FROM build_configs WHERE project_id=? AND platform=?",
                (pid, BUILDER),
            )
            stale = [
                path
                for (token,) in conn.execute(
                    "SELECT token FROM apk_uploads WHERE project_id=?", (pid,)
                )
                if (path := unstage(conn, pid, token)) is not None
            ]
        else:
            cfg = config(conn, pid)
            package = args.package or (cfg["package_name"] if cfg else "")
            if not package or not PACKAGE_NAME.fullmatch(package):
                raise PreviewError(
                    "请提供有效的包名（--package），例如 com.example.app"
                )
            # 证书只在这里读一次；不带 --cert / --cert-sha256 的重新登记沿用已登记的指纹。
            raw_hex = (
                (getattr(args, "cert_sha256", None) or "")
                .strip()
                .lower()
                .replace(":", "")
            )
            if args.cert:
                digest = fingerprint(args.cert)
            elif raw_hex:
                if not re.fullmatch(r"[0-9a-f]{64}", raw_hex):
                    raise PreviewError("签名证书指纹须为 64 位十六进制 SHA-256")
                digest = raw_hex
            else:
                digest = cfg["cert_sha256"] if cfg else ""
            if not digest:
                raise PreviewError(
                    "请提供签名证书文件（--cert）或证书指纹（--cert-sha256）"
                )
            # 身份变化会让既有校验快照失效；配方的单独更新不影响进行中的构建。
            identity_changed = cfg is not None and (
                package != cfg["package_name"] or digest != cfg["cert_sha256"]
            )
            if identity_changed:
                staged = conn.execute(
                    "SELECT 1 FROM apk_uploads WHERE project_id=? LIMIT 1", (pid,)
                ).fetchone()
                if pending(conn, pid) or staged or _has_offered(conn, pid):
                    raise PreviewError(
                        "项目有暂存或进行中的 Android 构建，或仍有随发布提供的安装包，"
                        "不能修改包名或签名证书；请先停止或移除后重试"
                    )
            # 构建配方：只改这次给出的项；--clear-build 一并清空。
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
                    names = _relative(args.restore, "挂回路径")
                    _check_restorable(conn, row, names)
                    updates["restore"] = json.dumps(names, ensure_ascii=False)
                if args.apk is not None:
                    updates["apk"] = json.dumps(
                        _relative(args.apk, "产物规则"), ensure_ascii=False
                    )
            if args.clear_watch:
                updates["watch"] = "[]"
            elif args.watch is not None:
                updates["watch"] = json.dumps(
                    _relative(args.watch, "监听路径"), ensure_ascii=False
                )
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,package_name,"
                "cert_sha256,updated_at) VALUES(?,'android',0,0,?,?,?) "
                "ON CONFLICT(project_id,platform) DO UPDATE SET "
                "package_name=excluded.package_name,cert_sha256=excluded.cert_sha256,"
                "updated_at=excluded.updated_at",
                (pid, package, digest, db.now()),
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
                "已开启 Android 预览与自动构建。"
                if (final_cfg and final_cfg["enabled"] and final_cfg["auto_build"])
                else "已开启 Android 预览；自动构建可在网页「项目设置」里切换。"
                if (final_cfg and final_cfg["enabled"])
                else "启用与自动构建在网页的「项目设置」里切换。"
            )
            print(
                f"{pid}  {row['name']}\n已登记：{_registered(conn, pid)}\n"
                f"{_recipe_text(conn, pid)}\n"
                f"{hint_tail}"
            )
    discard(stale)
    if args.android == "remove":
        print(f"{pid} 的 Android 预览登记已删除。")
    return 0
