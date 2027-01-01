"""Trusted single-slot Web preview runner and shared entry point for all preview kinds.

BugPilot and opted-in static projects share the Web slot. WeChat and Android previews
are registered per platform (`previews.wechat`, `previews.android`) and coexist on an
issue; this module decides what the issue's retest state and acceptance are."""

from dataclasses import dataclass
from contextlib import contextmanager
import fcntl
import http.client
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tarfile
import time
from urllib.parse import quote, urlparse

from . import db, host, isolation, mergeback, notify, repair, runlog
from .models import (
    BuildPreview,
    Preview,
    ProjectBuildPreview,
    ProjectPreview,
    Repo,
    StaticProjectPreview,
)
from .previews import android, ios, shared, static, wechat
from .previews.shared import latest_repair as _latest_repair

NODE_VERSION = "24.20.0"
NODE_MIN = (24, 20, 0)
NODE_MAX = (25, 0, 0)
_NODE_SEMVER = re.compile(r"v?(\d+)\.(\d+)\.(\d+)\Z")
_PREVIEW = shared.MARKER
# Mirrors `scripts/install.py::_PREVIEW_BIND_IP_RE`.
_BIND_LAN_IP_RE = re.compile(
    r"^\s*bind\s+127\.0\.0\.1\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\b",
    re.MULTILINE,
)
_STATIC_QUEUE_LABEL = "本机静态预览"
_STATIC_LAN_QUEUE_LABEL = "静态预览"
ADMIN_MERGE_NOTE = "管理员关闭时确认合入"
PreviewError = shared.PreviewError


class PreviewBusy(PreviewError):
    """The shared Web preview slot is occupied."""


class PreviewAlreadyStarted(PreviewError):
    """Another request for this issue already owns the supervisor launch."""


def _is_static_summary(summary: str | None) -> bool:
    if not summary:
        return False
    return summary.startswith(_STATIC_QUEUE_LABEL) or summary.startswith(
        _STATIC_LAN_QUEUE_LABEL
    )


_REQUIRED = (
    "src/bugpilot/__main__.py",
    "web/package.json",
    "web/package-lock.json",
    "requirements.txt",
    ".node-version",
)


@dataclass(frozen=True)
class Request:
    run_id: int
    project_id: str
    number: int | None
    repo: repair.Repo
    fix: str
    kind: str = "web"


def _parent() -> Path:
    return shared.previews_root()


def _root() -> Path:
    return _parent() / "active"


def _private(path: Path, mode=0o700) -> None:
    shared.private_dir(path, mode)


def _json_write(path: Path, value: dict) -> None:
    shared.json_write(path, value)


def state(root: Path | None = None) -> dict:
    path = (root or _root()) / "control/state.json"
    try:
        with path.open("rb") as handle:
            value = json.load(handle)
    except (FileNotFoundError, ValueError, OSError):
        return {}
    return value if isinstance(value, dict) else {}


def _save(root: Path, **changes) -> dict:
    value = {**state(root), **changes, "updated_at": db.now()}
    _json_write(root / "control/state.json", value)
    return value


def _pid_exists(pid) -> bool:
    return shared.pid_exists(pid)


def _command(pid: int) -> str:
    if not _pid_exists(pid):
        return ""
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "uid=", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    line = proc.stdout.strip()
    return line if line.startswith(f"{os.getuid()} ") else ""


def _supervisor_alive(value: dict) -> bool:
    pid = value.get("supervisor_pid")
    command = _command(pid) if isinstance(pid, int) else ""
    return "preview-worker" in command and str(value.get("run_id")) in command


def _valid_private_ipv4(raw: str) -> str:
    candidate = raw.strip()
    if not candidate:
        return ""
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return ""
    if address.version != 4 or not any(
        address in network for network in db.PRIVATE_LAN
    ):
        return ""
    return candidate


def _parse_int(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return int(value) if value is not None else 0
    except (TypeError, ValueError):
        return 0


def _current_domain_cert() -> tuple[str, int]:
    from . import domain

    ready = domain.ready_cert()
    if ready is None:
        return "", 0
    try:
        mtime = int(ready[1].stat().st_mtime_ns)
    except OSError:
        mtime = 0
    return domain.active_hostname() or ready[0], mtime


def _state_lan_ip(value: dict, root: Path | None = None) -> str:
    raw = str(value.get("lan_ip") or "").strip()
    if raw:
        return raw
    caddyfile = (root or _root()) / "control/Caddyfile"
    if not caddyfile.is_file() or caddyfile.is_symlink():
        return ""
    try:
        text = caddyfile.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = _BIND_LAN_IP_RE.search(text)
    return match.group(1) if match else ""


def _lan_binding_matches(current: dict, target_ip: str) -> bool:
    bound_ip = _state_lan_ip(current)
    if not bound_ip or bound_ip != target_ip:
        return False
    if current.get("status") != "ready":
        return True
    custom_domain, current_mtime = _current_domain_cert()
    expected_host = (custom_domain or target_ip).lower()
    actual_host = (urlparse(str(current.get("url") or "")).hostname or "").lower()
    if actual_host != expected_host:
        return False
    if custom_domain:
        recorded_mtime = _parse_int(current.get("domain_cert_mtime"))
        if current_mtime and recorded_mtime != current_mtime:
            return False
    return True


def _active_lan_context(lan_ip: str | None = None) -> tuple[dict, str] | None:
    """Return `(state, target_ip)` when an active LAN preview exists and target_ip is valid."""
    current = state()
    run_id = current.get("run_id")
    status = current.get("status")
    if not run_id or status not in {"starting", "ready"}:
        return None
    access = str(current.get("access") or "")
    if access not in ("", "lan"):
        return None
    bound_ip = _state_lan_ip(current)
    if not bound_ip:
        return None
    raw_target = lan_ip.strip() if lan_ip and lan_ip.strip() else db.lan_ip()
    target_ip = _valid_private_ipv4(raw_target)
    if not target_ip:
        return None
    return current, target_ip


def _active_lan_is_stale(current: dict, target_ip: str) -> bool:
    if not _lan_binding_matches(current, target_ip):
        return True
    if not _supervisor_alive(current):
        return True
    if current.get("status") == "ready" and not _pid_exists(current.get("caddy_pid")):
        return True
    return False


def lan_binding_stale(lan_ip: str | None = None) -> bool:
    """Fast read-only check whether an active LAN preview needs rebinding."""
    ctx = _active_lan_context(lan_ip)
    if ctx is None:
        return False
    current, target_ip = ctx
    return _active_lan_is_stale(current, target_ip)


def _reset(root: Path) -> None:
    if root.exists():
        if root.is_symlink() or not (root / _PREVIEW).is_file():
            raise PreviewError("拒绝清理不属于 BugPilot 预览的路径")
        shutil.rmtree(root)
    for path in (
        root,
        root / "control",
        root / "source",
        root / "home",
        root / "tmp",
        root / "cache",
        root / "logs",
    ):
        _private(path)
    (root / _PREVIEW).touch(mode=0o600)


def _cleanup(root: Path) -> None:
    for name in ("source", "dist", "home", "tmp", "cache", "session"):
        path = root / name
        if path.exists() and not path.is_symlink():
            shutil.rmtree(path)
    for name in ("credentials.json", "request.json", "build.sb", "app.sb", "Caddyfile"):
        try:
            (root / "control" / name).unlink()
        except FileNotFoundError:
            pass
    if (root / "control/state.json").is_file():
        _save(root, codes={})


def is_bugpilot_source(path: Path) -> bool:
    try:
        package = json.loads((path / "web/package.json").read_text())
        return (
            isinstance(package, dict)
            and package.get("name") == "bugpilot-web"
            and (path / "src/bugpilot/__main__.py").is_file()
            and (path / "web/package-lock.json").is_file()
        )
    except (OSError, ValueError):
        return False


def _fix_oid(commits: list, repo: str = "") -> str:
    """The single repair OID recorded for a run, or "" when absent or ambiguous."""
    return repair.commit_oid(commits[0], repo) if len(commits) == 1 else ""


@contextmanager
def _write(conn=None):
    if conn is not None:
        yield conn
    else:
        with db.connect(write=True) as owned:
            yield owned


def enqueue(
    pid: str,
    number: int,
    conn=None,
    *,
    allow_retest: bool = False,
    auto_repair_id: int | None = None,
    expected_recipe: dict | None = None,
) -> int:
    """Persist a preview run; authorization stays in the web integration."""
    external = conn
    parent = _parent()
    _private(parent)
    with (parent / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        active = state()
        if active.get("status") in {"starting", "ready"}:
            same = active.get("project_id") == pid and active.get("number") == number
            alive = _supervisor_alive(active)
            if same and (alive or not active.get("supervisor_pid")):
                if auto_repair_id is not None:
                    raise PreviewAlreadyStarted("该问题的预览已由其他请求启动")
                return int(active["run_id"])
            if alive:
                raise PreviewBusy("已有预览正在运行，请先完成或停止该预览")
            pids = [
                active.get(key)
                for key in ("supervisor_pid", "app_pid", "caddy_pid", "child_pid")
            ]
            if any(_pid_exists(pid) for pid in pids):
                raise PreviewError("已有预览进程仍需人工核查，不能覆盖现场")
            if not active.get("supervisor_pid"):
                raise PreviewBusy("已有预览等待启动或已中断，请先停止该预览")
            if active.get("run_id"):
                mark_failed(
                    int(active["run_id"]),
                    "上次预览已中断，请重新启动",
                    conn=external,
                )
        with _write(conn) as conn:
            existing = conn.execute(
                "SELECT * FROM runs WHERE stage='preview' AND result IN ('starting','ready') "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if existing:
                if existing["project_id"] == pid and existing["number"] == number:
                    if auto_repair_id is not None:
                        raise PreviewAlreadyStarted("该问题的预览已由其他请求启动")
                    return int(existing["id"])
                raise PreviewBusy("已有预览正在等待或运行，请先完成或停止该预览")
            bug = conn.execute(
                "SELECT * FROM bugs WHERE project_id=? AND number=?", (pid, number)
            ).fetchone()
            allowed_statuses = ("modified", "retest") if allow_retest else ("modified",)
            if not bug or bug["status"] not in allowed_statuses:
                raise PreviewError("只有已修改的 Bug 可以启动预览")
            project = conn.execute(
                "SELECT * FROM projects WHERE id=?", (pid,)
            ).fetchone()
            repos = json.loads(project["repos"]) if project else []
            if len(repos) == 1 and is_bugpilot_source(Path(repos[0]["path"])):
                kind = "web"
            elif static.eligible(conn, pid, repos):
                kind = static.KIND
            else:
                raise PreviewError(
                    "当前预览仅支持 BugPilot 自身或已启用本机静态配方的单仓库工单"
                )
            run = _latest_repair(conn, pid, number)
            commits = json.loads(run["commits"]) if run else []
            fix = _fix_oid(commits, repos[0]["name"])
            if not run or not fix:
                raise PreviewError("找不到唯一的修复提交")
            static_cfg = static.config(conn, pid) if kind == static.KIND else None
            if auto_repair_id is not None and (
                run["id"] != auto_repair_id
                or static_cfg != expected_recipe
                or (
                    kind == static.KIND
                    and not (static_cfg and static_cfg["auto_preview"])
                )
            ):
                raise PreviewError("修复或预览配置已变化，请重新核对后手动启动")
            queue_label = (
                (
                    _STATIC_LAN_QUEUE_LABEL
                    if static_cfg and static_cfg.get("access") == "lan"
                    else _STATIC_QUEUE_LABEL
                )
                if kind == static.KIND
                else ""
            )
            cursor = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits,summary) "
                "VALUES(?,?,'preview','starting',?,?,?,?,?)",
                (
                    pid,
                    number,
                    db.now(),
                    int(time.time()),
                    run["branch"],
                    json.dumps([fix]),
                    queue_label,
                ),
            )
            run_id = int(cursor.lastrowid)
        try:
            _reset(_root())
            _save(
                _root(),
                run_id=run_id,
                project_id=pid,
                number=number,
                kind=kind,
                status="starting",
                supervisor_pid=0,
                app_pid=0,
                caddy_pid=0,
                child_pid=0,
                codes={},
            )
        except (OSError, PreviewError) as exc:
            mark_failed(
                run_id,
                f"无法建立预览控制目录：{exc}",
                conn=external,
                notify_failure=False,
            )
            raise
        return run_id


def request(run_id: int) -> Request:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT r.*,p.repos FROM runs r JOIN projects p ON p.id=r.project_id "
            "WHERE r.id=? AND r.stage='preview'",
            (run_id,),
        ).fetchone()
        if not row or row["result"] != "starting":
            raise PreviewError("预览运行不存在或已被处理")
        repos = json.loads(row["repos"])
        commits = json.loads(row["commits"])
        fix = _fix_oid(commits, repos[0]["name"]) if len(repos) == 1 else ""
        if not fix:
            raise PreviewError("预览需要 BugPilot 单仓库的唯一修复提交")
        item = repos[0]
        source = Path(item["path"]).resolve()
        if source.is_relative_to(_root().resolve()):
            raise PreviewError("业务仓库不能位于预览受管目录内")
        repo = repair.Repo(
            name=item["name"],
            source=source,
            worktree=Path("/nonexistent"),
            branch=item["branch"],
            stack=item.get("stack", ""),
            checks=item.get("checks", []),
            guides=item.get("guides", []),
            work_branch=row["branch"],
        )
        kind = static.KIND if _is_static_summary(row["summary"]) else "web"
        return Request(run_id, row["project_id"], row["number"], repo, fix, kind)


def validate_candidate(conn, pid, number, repo, fix, home) -> bool:
    """Only the registered conflict repair may use a merge commit as a preview."""
    state = db.merge_repair(conn, pid, number)
    if not state:
        return False
    run = _latest_repair(conn, pid, number)
    if (
        not run
        or run["branch"] != repo.work_branch
        or repository_identity({"name": repo.name, "path": repo.source})
        != state["repository"]
    ):
        raise PreviewError("冲突修复已过期或仓库已变化")
    try:
        mergeback._refs(repo, home, fix)
        mergeback.check_candidate(repo, home, fix, state)
    except (repair.RepairError, OSError, subprocess.SubprocessError, ValueError):
        raise PreviewError("冲突候选、原修复分支或合入目标已变化") from None
    return True


def _check_snapshot_ref(req: Request, home: Path) -> None:
    _private(home)
    if req.number is None:
        actual = repair._baseline_head(req.repo, home)
        if actual != req.fix:
            raise PreviewError("主分支已变化，不能预览与当前主分支不同的提交")
        return
    with db.connect() as conn:
        if validate_candidate(
            conn, req.project_id, req.number, req.repo, req.fix, home
        ):
            return
    repair._baseline(req.repo, home)
    ref = req.repo.work_branch
    if not ref.startswith("refs/heads/"):
        ref = f"refs/heads/{ref}"
    if not ref.startswith("refs/heads/bugpilot/"):
        raise PreviewError("修复分支不在 bugpilot/ 前缀内")
    actual = (
        repair._git(
            req.repo.source,
            home,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{ref}^{{commit}}",
        )
        .decode()
        .strip()
    )
    if actual != req.fix:
        raise PreviewError("修复分支已变化，不能预览与验收不同的提交")


def snapshot(req: Request, destination: Path, home: Path) -> None:
    _check_snapshot_ref(req, home)
    archive = repair._git(req.repo.source, home, "archive", "--format=tar", req.fix)
    if len(archive) > 128 * 1024 * 1024:
        raise PreviewError("预览快照超过 128 MiB 上限")
    if req.kind == static.KIND:
        shared.extract(
            archive, destination, files=2000, file_size=32 << 20, total=128 << 20
        )
        return
    count = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
        for member in bundle:
            name = member.name.rstrip("/")
            if not repair._posix_path(name):
                raise PreviewError("预览快照包含不安全路径")
            target = destination.joinpath(*name.split("/"))
            if member.isdir():
                _private(target)
                continue
            if not member.isfile() or member.size > 32 * 1024 * 1024:
                raise PreviewError("预览快照只允许不超过 32 MiB 的普通文件")
            count += 1
            if count > 2000:
                raise PreviewError("预览快照文件数量超过上限")
            _private(target.parent)
            source = bundle.extractfile(member)
            assert source is not None
            with target.open("xb") as out:
                shutil.copyfileobj(source, out, 1024 * 1024)
            target.chmod(0o700 if member.mode & 0o100 else 0o600)
    for name in _REQUIRED:
        if not (destination / name).is_file():
            raise PreviewError(f"修复提交不是可预览的 BugPilot 源码：缺少 {name}")
    if not is_bugpilot_source(destination):
        raise PreviewError("修复提交不是 BugPilot 自身源码")
    if not _node_supported((destination / ".node-version").read_text().strip()):
        raise PreviewError(f"预览只支持 Node.js >={NODE_VERSION} (<25)")
    installed = Path(sys.prefix).parent / "requirements.txt"
    if (
        not installed.is_file()
        or installed.read_bytes() != (destination / "requirements.txt").read_bytes()
    ):
        raise PreviewError("预览暂不支持 Python 依赖变化，请人工准备环境")


def _insert(conn, table: str, row: sqlite3.Row | dict) -> None:
    values = dict(row)
    keys = ",".join(values)
    marks = ",".join("?" for _ in values)
    conn.execute(f"INSERT INTO {table}({keys}) VALUES({marks})", tuple(values.values()))


def clone_database(
    source_home: Path,
    home: Path,
    control: Path,
    pid: str,
    run_id: int,
    snapshot_root: Path,
) -> None:
    """Copy only project data; production sessions, codes and settings never land here."""
    _private(home)
    _private(home / "attachments")
    source = sqlite3.connect(
        f"file:{quote(str(source_home / 'bugpilot.sqlite3'), safe='/')}?mode=ro",
        uri=True,
    )
    source.row_factory = sqlite3.Row
    source.execute("PRAGMA query_only=ON")
    _private(control)
    credentials = {}
    dest = None
    try:
        dest = sqlite3.connect(home / "bugpilot.sqlite3")
        dest.row_factory = sqlite3.Row
        dest.executescript(db.SCHEMA)
        dest.execute("PRAGMA foreign_keys=ON")
        users = source.execute(
            "SELECT * FROM users WHERE admin=1 OR id IN (SELECT user_id FROM members WHERE project_id=?) "
            "OR id IN (SELECT reporter_id FROM bugs WHERE project_id=?) ORDER BY id",
            (pid, pid),
        )
        for row in users:
            value = dict(row)
            code = secrets.token_urlsafe(24)
            value.update(code_hash=db.digest(code), code="", email="")
            credentials[str(value["id"])] = code
            _insert(dest, "users", value)
        project = source.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
        if not project:
            raise PreviewError("项目不存在")
        value = dict(project)
        repos = json.loads(value["repos"])
        for repo in repos:
            repo["path"] = str(snapshot_root)
            repo["blockers"] = [*repo.get("blockers", []), "隔离预览已禁用 Agent"]
        value.update(
            root=str(snapshot_root),
            access="lan",
            enabled=0,
            auto_merge=0,
            fault="隔离预览环境，自动修复已禁用",
            repos=json.dumps(repos, ensure_ascii=False),
        )
        _insert(dest, "projects", value)
        for table in ("members", "bugs", "attachments"):
            for row in source.execute(
                f"SELECT * FROM {table} WHERE project_id=? ORDER BY rowid", (pid,)
            ):
                _insert(dest, table, row)
        # WeChat and build runs never reach a copy: no config, detail or artifact follows them.
        for row in source.execute(
            "SELECT * FROM runs WHERE project_id=? AND stage NOT IN ('wechat','build') "
            "AND NOT (stage='merge' AND result IN ('queued','running','waiting')) ORDER BY rowid",
            (pid,),
        ):
            _insert(dest, "runs", row)
        for row in source.execute(
            "SELECT * FROM events WHERE project_id=? ORDER BY id", (pid,)
        ):
            _insert(dest, "events", row)
        dest.commit()
        dest.close()
        (home / "bugpilot.sqlite3").chmod(0o600)
        for row in source.execute(
            "SELECT filename FROM attachments WHERE project_id=?", (pid,)
        ):
            name = row["filename"]
            if Path(name).name != name:
                raise PreviewError("附件记录包含不安全路径")
            origin = source_home / "attachments" / name
            info = origin.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise PreviewError("附件不是独立普通文件")
            target = home / "attachments" / name
            with origin.open("rb") as src, target.open("xb") as out:
                shutil.copyfileobj(src, out, 1024 * 1024)
            target.chmod(0o600)
        _json_write(
            control / "credentials.json", {"run_id": run_id, "codes": credentials}
        )
    finally:
        if dest is not None:
            dest.close()
        source.close()


def sandbox_profile(
    main_home: Path, runtime: Path, writable: list[Path], *, outbound: bool
) -> str:
    """Allow the installed runtime but never the production DB, logs or credentials."""
    main_home = main_home.resolve()
    runtime = runtime.resolve()
    secrets_paths = [Path(path).resolve() for path in isolation.agent_secrets()]
    deny = " ".join(
        f"(subpath {json.dumps(str(path))})" for path in dict.fromkeys(secrets_paths)
    )
    allow = [runtime, *writable]
    reads = " ".join(
        f"(subpath {json.dumps(str(path.resolve()))})" for path in dict.fromkeys(allow)
    )
    writes = " ".join(
        f"(subpath {json.dumps(str(path.resolve()))})"
        for path in dict.fromkeys(
            [
                *writable,
                isolation._user_temp(),
                Path("/private/var/tmp"),
                Path("/private/tmp"),
                Path("/dev"),
            ]
        )
    )
    metadata = " ".join(
        f"(literal {json.dumps(str(parent))})"
        for path in allow
        for parent in path.resolve().parents
    )
    network = "" if outbound else "(deny network-outbound)\n"
    return f"""(version 1)
(allow default)
(deny file-read* {deny})
(allow file-read* {reads})
(allow file-read-metadata {metadata})
{network}(deny file-write*)
(allow file-write* {writes})
"""


def _is_lan_preview_url(url: object) -> bool:
    if not isinstance(url, str):
        return False
    if re.fullmatch(r"https://[0-9.]+:\d{1,5}", url):
        return True
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.port:
        return False
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        return False
    from . import domain

    return domain.is_trusted_host(parsed.hostname)


def caddy_config(ip: str, public_port: int, backend_port: int) -> str:
    address = ipaddress.ip_address(ip)
    if address.version != 4 or not any(
        address in network for network in db.PRIVATE_LAN
    ):
        raise PreviewError("预览需要有效的 RFC 1918 局域网 IPv4")
    for port in (public_port, backend_port):
        if not 1 <= port <= 65535:
            raise PreviewError("预览端口无效")
    return (
        "{\n\tadmin off\n\tskip_install_trust\n\tauto_https disable_redirects\n"
        "\tservers {\n\t\tprotocols h1 h2\n\t}\n}\n"
        f"https://{ip}:{public_port}, https://127.0.0.1:{public_port} {{\n"
        f"\tbind 127.0.0.1 {ip}\n\ttls internal\n"
        "\t@lan remote_ip private_ranges 127.0.0.0/8 ::1\n"
        f"\thandle @lan {{\n\t\treverse_proxy 127.0.0.1:{backend_port}\n\t}}\n"
        "\thandle {\n\t\trespond 403\n\t}\n}\n"
    )


def _parse_node_version(raw: str) -> tuple[int, int, int] | None:
    match = _NODE_SEMVER.fullmatch(raw.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def _node_supported(raw: str) -> bool:
    version = _parse_node_version(raw)
    return version is not None and NODE_MIN <= version < NODE_MAX


def _npm_for(node: Path) -> Path | None:
    # Do not pair a trusted executable with a redirected npm or an unrelated PATH entry.
    prefix = node.parent.parent
    for name in (
        "lib/node_modules/npm/bin/npm-cli.js",
        "libexec/lib/node_modules/npm/bin/npm-cli.js",
    ):
        candidate = prefix / name
        try:
            if candidate.is_file() and candidate.resolve(strict=True) == candidate:
                return candidate
        except (OSError, RuntimeError):
            continue
    return None


def _node_candidates() -> list[Path]:
    home = Path.home().resolve()
    configured = os.getenv("N_PREFIX")
    brew = () if configured else host.homebrew_roots()
    prefixes = (home / ".n", *brew)
    if configured and Path(configured).is_absolute():
        prefixes = (Path(configured), *prefixes)
    candidates = [
        node
        for ver, node, _ in host.node_installations(home, brew=brew, n_roots=prefixes)
        if _node_supported(ver)
    ]
    # A direct n / system install may have no versioned cache. Never follow
    # mutable aliases here. Supported Cellar/cache targets were enumerated above.
    for prefix in prefixes:
        node = prefix / "bin/node"
        if host._safe_canonical_exec(node, node.parent) == node:
            candidates.append(node)
    return list(dict.fromkeys(candidates))


def node_tools() -> tuple[Path, Path]:
    for node in _node_candidates():
        if host._safe_canonical_exec(node, node.parent) != node:
            continue
        npm = _npm_for(node)
        if npm is None:
            continue
        try:
            proc = subprocess.run(
                [node, "--version"],
                cwd="/",
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode == 0 and _node_supported(proc.stdout):
            return node.resolve(), npm
    raise PreviewError(
        f"缺少已安装的 Node.js >={NODE_VERSION} (<25)；不会自动安装运行时"
    )


def _free_port(ip: str | None = None) -> int:
    for _ in range(30):
        first = socket.socket()
        second = socket.socket()
        try:
            first.bind((ip or "127.0.0.1", 0))
            port = first.getsockname()[1]
            if ip:
                second.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            first.close()
            second.close()
    raise PreviewError("无法分配预览端口")


def _health(
    port: int, token: str, commit: str, cert: Path | None = None, host="127.0.0.1"
) -> bool:
    try:
        if cert:
            context = ssl.create_default_context(cafile=str(cert))
            conn = http.client.HTTPSConnection(host, port, context=context, timeout=3)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=3)
        conn.request("GET", "/healthz")
        response = conn.getresponse()
        value = json.loads(response.read(4096))
        conn.close()
        return (
            response.status == 200
            and value.get("service") == "bugpilot"
            and value.get("preview_id") == token
            and value.get("preview_commit") == commit
        )
    except (OSError, ValueError, http.client.HTTPException):
        return False


def _mark(
    run_id: int,
    result: str,
    *,
    url="",
    error="",
    conn=None,
    notify_failure: bool = True,
) -> None:
    external = conn is not None
    should_wake = False
    with _write(conn) as conn:
        row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND stage='preview'", (run_id,)
        ).fetchone()
        if not row or row["result"] not in {"starting", "ready"}:
            return
        if result == "ready" and not shared.conflict_source_matches(conn, row):
            raise PreviewError("冲突候选或原修复分支已变化，请重新核对")
        local = bool(row["summary"] and row["summary"].startswith(_STATIC_QUEUE_LABEL))
        static_lan = bool(
            row["summary"] and row["summary"].startswith(_STATIC_LAN_QUEUE_LABEL)
        )
        new_summary = (
            row["summary"]
            if local
            else (
                f"{_STATIC_LAN_QUEUE_LABEL} · {url}"
                if static_lan and url
                else (url or row["summary"])
            )
        )
        conn.execute(
            "UPDATE runs SET result=?,summary=?,error=?,heartbeat=?,finished_at=? WHERE id=?",
            (
                result,
                new_summary,
                error,
                int(time.time()),
                db.now() if result != "ready" else "",
                run_id,
            ),
        )
        if row["number"] is None:
            return
        bug = conn.execute(
            "SELECT status,test_version FROM bugs WHERE project_id=? AND number=?",
            (row["project_id"], row["number"]),
        ).fetchone()
        previous = (bug["status"], bug["test_version"]) if bug else None
        if result == "ready":
            settle(conn, row["project_id"], row["number"])
            if (
                row["result"] != "ready"
                and previous
                and previous[0] in {"modified", "retest"}
            ):
                ready_text = (
                    "本机静态预览已就绪"
                    if local
                    else (
                        f"静态预览已就绪：{url}"
                        if static_lan
                        else f"隔离预览已就绪：{url}"
                    )
                )
                db.event(
                    conn,
                    row["project_id"],
                    row["number"],
                    "preview",
                    "Preview",
                    ready_text,
                )
                if notify.enqueue(
                    conn,
                    "preview.web_ready",
                    row["project_id"],
                    row["number"],
                    detail=ready_text,
                ):
                    should_wake = True
        else:
            settle(conn, row["project_id"], row["number"])
            current = conn.execute(
                "SELECT status,test_version FROM bugs WHERE project_id=? AND number=?",
                (row["project_id"], row["number"]),
            ).fetchone()
            changed = previous != (
                (current["status"], current["test_version"]) if current else None
            )
            prefix = (
                "本机静态预览" if local else ("静态预览" if static_lan else "隔离预览")
            )
            if changed:
                db.event(
                    conn,
                    row["project_id"],
                    row["number"],
                    "preview",
                    "Preview",
                    error or f"{prefix}已停止",
                )
            if result == "failed":
                fail_text = f"{prefix}失败：{error}" if error else f"{prefix}启动失败"
                if not changed:
                    db.event(
                        conn,
                        row["project_id"],
                        row["number"],
                        "preview",
                        "Preview",
                        fail_text,
                    )
                if notify_failure and notify.enqueue(
                    conn,
                    "preview.web_failed",
                    row["project_id"],
                    row["number"],
                    detail=fail_text,
                ):
                    should_wake = True
    if should_wake and not external:
        notify.wake()


def mark_failed(
    run_id: int, error: str, conn=None, *, notify_failure: bool = True
) -> None:
    _mark(
        run_id,
        "failed",
        error=error[:2000],
        conn=conn,
        notify_failure=notify_failure,
    )


def run_version(stage: str, run_id: int, platform: str = "") -> str:
    """The test version a ready run stands for; whoever makes a run ready names it so."""
    if stage == "preview":
        return f"Preview run #{run_id}"
    if stage == "wechat":
        return f"微信预览 #{run_id}"
    return android.label(platform, run_id)


def _candidates(conn, pid: str, number: int) -> list[sqlite3.Row]:
    """Ready previews of every kind and released test versions, newest first."""
    return conn.execute(
        "SELECT r.*, b.platform FROM runs r LEFT JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.project_id=? AND r.number=? AND ("
        "(r.stage IN ('preview','wechat','build') AND r.result='ready') OR "
        "(r.stage='release' AND r.result='released')) ORDER BY r.id DESC",
        (pid, number),
    ).fetchall()


def _stands_for(row, fix: str, branch: str) -> bool:
    """Whether a run was made from the issue's latest repair commit."""
    return (
        bool(fix)
        and row["branch"] == branch
        and _fix_oid(json.loads(row["commits"])) == fix
    )


def settle(conn, pid: str, number: int) -> None:
    """Bring an issue's retest state in line with the newest ready preview or release
    that stands for its latest repair commit. Releases count only while they still name
    the issue's test version; with no acceptance the issue returns to modified."""
    bug = conn.execute(
        "SELECT status, test_version FROM bugs WHERE project_id=? AND number=?",
        (pid, number),
    ).fetchone()
    if not bug or bug["status"] not in ("modified", "retest"):
        return
    run = _latest_repair(conn, pid, number)
    fix = _fix_oid(json.loads(run["commits"])) if run else ""
    if not run or not fix:
        return
    selected = None
    for row in _candidates(conn, pid, number):
        if not _stands_for(row, fix, run["branch"]):
            continue
        # accepted() uses this same ordering and release check to bind close and merge.
        if row["stage"] == "release" and row["summary"] != bug["test_version"]:
            continue
        selected = row
        break
    if selected is not None:
        version = (
            bug["test_version"]
            if selected["stage"] == "release"
            else run_version(selected["stage"], selected["id"], selected["platform"])
        )
        conn.execute(
            "UPDATE bugs SET status='retest', test_version=? WHERE project_id=? AND number=? "
            "AND (status<>'retest' OR test_version<>?)",
            (version, pid, number, version),
        )
    else:
        conn.execute(
            "UPDATE bugs SET status='modified', test_version='' "
            "WHERE project_id=? AND number=?",
            (pid, number),
        )


def repository_identity(repo: dict) -> str:
    """Identify the registered checkout independently of a moving branch tip."""
    root = Path(repo["path"])
    try:
        git = (root / ".git").lstat()
        if not stat.S_ISDIR(git.st_mode) or root.resolve() != root:
            return ""
    except (OSError, RuntimeError):
        return ""
    return db.digest(json.dumps([str(root), repo["name"], git.st_dev, git.st_ino]))


def mergeable(conn, pid: str, number: int) -> sqlite3.Row | None:
    """Single-repository unique repair commit eligible for explicit admin merge on close."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return None
    project = conn.execute("SELECT repos FROM projects WHERE id=?", (pid,)).fetchone()
    repos = json.loads(project["repos"]) if project else []
    if len(repos) != 1 or not repos[0].get("branch"):
        return None
    run = _latest_repair(conn, pid, number)
    if not run or not run["branch"]:
        return None
    commits = json.loads(run["commits"])
    fix = _fix_oid(commits, repos[0]["name"])
    if not fix:
        return None
    return run


def accepted(conn, pid: str, number: int):
    """The acceptance a close may merge: the newest ready preview of any platform, or
    the released test version, that still stands for the latest repair commit."""
    bug = conn.execute(
        "SELECT test_version FROM bugs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()
    run = _latest_repair(conn, pid, number)
    fix = _fix_oid(json.loads(run["commits"])) if run else ""
    if not bug or not run or not fix:
        return None
    for row in _candidates(conn, pid, number):
        # A release counts only while it still names the issue's test version.
        if row["stage"] == "release" and row["summary"] != bug["test_version"]:
            continue
        if _stands_for(row, fix, run["branch"]):
            return row
    return None


def bind_release(conn, pid: str, number: int, version: str) -> list[str]:
    """Record which repair commit a manual test version stands for; [] when none fits.

    Only a single-repository project with exactly one latest repair commit can be
    merged later, so only then is the binding written."""
    project = conn.execute("SELECT repos FROM projects WHERE id=?", (pid,)).fetchone()
    repos = json.loads(project["repos"]) if project else []
    run = _latest_repair(conn, pid, number)
    commits = json.loads(run["commits"]) if run else []
    fix = _fix_oid(commits, repos[0]["name"]) if len(repos) == 1 else ""
    if not fix:
        return []
    now = db.now()
    conn.execute(
        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,finished_at,summary,branch,commits) "
        "VALUES(?,?,'release','released',?,?,?,?,?,?)",
        (
            pid,
            number,
            now,
            int(time.time()),
            now,
            version,
            run["branch"],
            json.dumps([fix]),
        ),
    )
    return [fix]


def _platform_views(
    conn, pid: str, number: int | None, wechat_view
) -> list[BuildPreview]:
    """The registered platforms in display order. A project that switched a platform
    off keeps its ready preview here for viewing, stopping, closing and reopening."""
    entries = []
    if wechat_view is not None:
        row = conn.execute(
            "SELECT id, result, error FROM runs WHERE project_id=? AND number IS ? "
            "AND stage='wechat' ORDER BY id DESC LIMIT 1",
            (pid, number),
        ).fetchone()
        entries.append(
            BuildPreview(
                platform="wechat",
                enabled=wechat.enabled(conn, pid),
                auto=wechat_view.auto_preview,
                status=row["result"] if row else "idle",
                run_id=row["id"] if row else None,
                error=row["error"] if row else "",
                wechat=wechat_view,
            )
        )
    entries.extend(android.views(conn, pid, number))
    entries.extend(ios.views(conn, pid, number))
    return entries


def _project_static_entry(
    conn, pid: str, repos: list[dict], *, admin: bool
) -> ProjectBuildPreview:
    from . import domain

    cfg = static.config(conn, pid)
    configured = cfg is not None
    enabled = bool(cfg and cfg.get("enabled"))
    auto = bool(cfg and cfg.get("auto_preview"))
    access = "lan" if cfg and cfg.get("access") == "lan" else "loopback"
    mode = cfg["mode"] if cfg and cfg.get("mode") in static.MODES else "node"
    dist = str(cfg.get("dist", "")) if cfg else ""
    row = conn.execute(
        "SELECT id, result, error, branch, commits, summary FROM runs "
        "WHERE project_id=? AND number IS NULL AND stage='preview' ORDER BY id DESC LIMIT 1",
        (pid,),
    ).fetchone()
    status = "idle"
    run_id = int(row["id"]) if row else None
    error = row["error"] if row else ""
    branch = row["branch"] if row else ""
    commit = _fix_oid(json.loads(row["commits"])) if row else ""
    url = ""
    qr_url = ""
    if row:
        raw_result = row["result"]
        if not admin:
            # 不能因后续改成局域网配方而公开旧的本机运行。
            access = (
                "lan"
                if row["summary"].startswith(_STATIC_LAN_QUEUE_LABEL)
                else "loopback"
            )
        if raw_result == "starting":
            status = "building"
            if row["summary"] and row["summary"].startswith(_STATIC_LAN_QUEUE_LABEL):
                access = "lan"
            elif row["summary"] and row["summary"].startswith(_STATIC_QUEUE_LABEL):
                access = "loopback"
        elif raw_result == "ready":
            current = state()
            raw_url = current.get("url")
            if (
                current.get("run_id") == run_id
                and current.get("kind") == static.KIND
                and current.get("status") == "ready"
                and isinstance(raw_url, str)
                and _supervisor_alive(current)
            ):
                if current.get("access") == "lan" and _is_lan_preview_url(raw_url):
                    access = "lan"
                    url = raw_url
                    qr_url = f"/api/projects/{pid}/runs/{run_id}/preview/qr.png"
                    status = "ready"
                elif current.get("access") != "lan" and re.fullmatch(
                    r"http://127\.0\.0\.1:\d{1,5}", raw_url
                ):
                    access = "loopback"
                    if admin:
                        url = raw_url
                        status = "ready"
                    else:
                        status = "stopped"
                else:
                    status = "stopped"
            else:
                status = "stopped"
        elif raw_result in {"failed", "stopped"}:
            status = raw_result
    trusted_cert = access == "lan" and domain.ready_cert() is not None
    return ProjectBuildPreview(
        platform="static",
        enabled=enabled,
        auto=auto,
        status=status,
        run_id=run_id,
        error=error,
        configured=configured,
        build_ready=configured and len(repos) == 1,
        branch=branch,
        commit=commit,
        static=StaticProjectPreview(
            mode=mode,
            dist=dist,
            access=access,
            url=url,
            qr_url=qr_url,
            trusted_cert=trusted_cert,
        ),
    )


def recommended_previews(repos: list[Repo]) -> list[str]:
    """Fast, subprocess-free preview platform recommendations for single-repo projects."""
    if len(repos) != 1:
        return []

    repo_root = Path(repos[0].path)
    if is_bugpilot_source(repo_root):
        return []
    stack = repos[0].stack
    candidates: list[str] = []
    if stack == "uni-app" or (repo_root / "project.config.json").is_file():
        candidates.append("wechat")
    if (
        stack in {"android", "flutter", "uni-app"}
        or (repo_root / "android" / "app").is_dir()
    ):
        candidates.append("android")
    if (
        stack == "swift"
        or (stack == "flutter" and (repo_root / "ios").is_dir())
        or (repo_root / "ios" / "Podfile").is_file()
    ):
        candidates.append("ios")

    if static.detect_recipe(repo_root) is not None:
        candidates.append("static")
    return candidates


def _member_preview_error(reason: str) -> str:
    """只返回已知分类，构建命令、路径和异常原文留给管理员。"""
    if not reason:
        return ""
    for key, label in (
        ("项目权限已撤销", "刷新请求已取消"),
        ("主分支", "主分支已变化或暂时无法核对"),
        ("依赖安装", "依赖安装失败"),
        ("编译", "编译失败"),
        ("包体超过微信限制", "包体超过微信限制"),
        ("网络失败", "连接微信失败，请稍后重试"),
        ("微信侧 IP 白名单", "微信拒绝了出码请求，请联系管理员"),
        ("私钥", "微信出码配置异常，请联系管理员"),
        ("超时", "运行超时，请稍后重试"),
    ):
        if key in reason:
            return label
    return "请联系管理员检查构建日志"


def project_view(
    conn, project: sqlite3.Row, *, admin: bool, include_progress: bool = False
) -> ProjectPreview:
    """成员默认只读就绪产物。项目预览页面另取可共享端的进度和操作权限。"""
    pid = project["id"]
    repos = json.loads(project["repos"])
    view = ProjectPreview(branch="", commit="", error="", platforms=[])
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        view.error = "隔离预览副本不提供项目预览"
        return view
    head = None
    if admin or include_progress:
        try:
            repo = shared.project_head(repos)
            head = (repo.branch, repo.base)
            if admin:
                view.branch, view.commit = head
        except PreviewError as exc:
            if admin:
                view.error = str(exc)
        except OSError:
            if admin:
                view.error = "无法读取主分支，请检查本机仓库"
    entries = {
        entry.platform: entry
        for entry in _platform_views(
            conn, pid, None, wechat.view(conn, pid, None, admin=admin)
        )
    }
    configs = {
        key: module.config(conn, pid)
        for key, module in (("wechat", wechat), ("android", android), ("ios", ios))
    }
    static_entry = _project_static_entry(conn, pid, repos, admin=admin)
    if admin:
        recommended = set(recommended_previews([Repo.model_validate(r) for r in repos]))
        configured_keys = {key for key, cfg in configs.items() if cfg}
        if static_entry.configured or static_entry.status in {"building", "ready"}:
            configured_keys.add("static")
        show = configured_keys | recommended
    else:
        show = {
            key
            for key, item in entries.items()
            if item.status == "ready"
            or (
                include_progress
                and item.enabled
                and not item.reserved
                and (key == "wechat" or item.run_id is not None)
            )
        }
        if (
            static_entry.static is not None
            and static_entry.static.access == "lan"
            and (
                (static_entry.status == "ready" and static_entry.static.url)
                or (
                    include_progress
                    and static_entry.enabled
                    and static_entry.run_id is not None
                )
            )
        ):
            show.add("static")
    if "static" in show:
        view.platforms.append(static_entry)
    for key, cfg in configs.items():
        if key not in show:
            continue
        entry = entries.get(key) or BuildPreview(platform=key)
        run = (
            conn.execute(
                "SELECT branch,commits FROM runs WHERE project_id=? AND number IS NULL AND id=?",
                (pid, entry.run_id),
            ).fetchone()
            if entry.run_id
            else None
        )
        configured = ios.is_configured(cfg) if key == "ios" else bool(cfg)
        view.platforms.append(
            ProjectBuildPreview(
                **entry.model_dump(),
                configured=configured,
                build_ready=configured and (key == "wechat" or bool(cfg["command"])),
                branch=run["branch"] if run else "",
                commit=_fix_oid(json.loads(run["commits"])) if run else "",
            )
        )
    for item in view.platforms:
        if item.run_id is not None:
            item.can_view_log = admin or include_progress
            if head:
                item.source_current = (item.branch, item.commit) == head
        if item.wechat and item.status != "ready":
            item.wechat.qr_error = ""
        if admin:
            continue
        if item.status != "ready":
            item.branch = item.commit = ""
        item.error = (
            _member_preview_error(item.error) if item.status == "failed" else ""
        )
        if item.static:
            item.static.dist = ""
        if item.wechat:
            wx = item.wechat
            wx.appid = ""
            wx.robot = 0
            wx.targets = [wx.target]
            wx.qr_error = _member_preview_error(wx.qr_error)
            wx.can_refresh = (
                include_progress
                and item.enabled
                and item.status == "ready"
                and item.source_current is True
                and wx.target == "test"
                and wx.origin == "manual"
            )
    return view


def enqueue_project_static(
    conn,
    project,
    source: ProjectPreview,
    entry: ProjectBuildPreview,
    *,
    replacing_run_id: int | None = None,
) -> int:
    """Persist a single-slot static Web preview for the project's registered main branch."""
    if os.getenv("BUGPILOT_PREVIEW_ID") or source.error or not source.commit:
        raise PreviewError(source.error or "无法读取主分支")
    if not entry.configured or not entry.enabled or not entry.build_ready:
        raise PreviewError("请先登记网页静态预览配方并在项目设置中启用")
    external = conn
    pid = project["id"]
    repos = json.loads(project["repos"])
    parent = _parent()
    _private(parent)
    with (parent / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        active = state()
        active_is_self_replace = (
            replacing_run_id is not None and active.get("run_id") == replacing_run_id
        )
        if active.get("status") in {"starting", "ready"} and not active_is_self_replace:
            alive = _supervisor_alive(active)
            if alive:
                raise PreviewError("已有预览正在运行，请先停止后再启动")
            pids = [
                active.get(key)
                for key in ("supervisor_pid", "app_pid", "caddy_pid", "child_pid")
            ]
            if any(_pid_exists(item) for item in pids):
                raise PreviewError("已有预览进程仍需人工核查，不能覆盖现场")
            if not active.get("supervisor_pid"):
                raise PreviewError("已有预览等待启动或已中断，请先停止该预览")
            if active.get("run_id"):
                mark_failed(
                    int(active["run_id"]),
                    "上次预览已中断，请重新启动",
                    conn=external,
                )
        with _write(external) as write_conn:
            if not static.eligible(write_conn, pid, repos):
                raise PreviewError("当前项目未启用可用的网页静态预览配方")
            repo = repos[0]
            static_cfg = static.config(write_conn, pid)
            queue_label = (
                f"{_STATIC_LAN_QUEUE_LABEL} · 主分支预览"
                if static_cfg and static_cfg.get("access") == "lan"
                else f"{_STATIC_QUEUE_LABEL} · 主分支预览"
            )
            existing = write_conn.execute(
                "SELECT * FROM runs WHERE stage='preview' AND result IN ('starting','ready') "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if existing and (
                replacing_run_id is None or int(existing["id"]) != replacing_run_id
            ):
                raise PreviewError("已有预览正在运行，请先停止后再启动")
            cursor = write_conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits,summary) "
                "VALUES(?,NULL,'preview','starting',?,?,?,?,?)",
                (
                    pid,
                    db.now(),
                    int(time.time()),
                    source.branch,
                    json.dumps([f"{repo['name']}: {source.commit}"]),
                    queue_label,
                ),
            )
            run_id = int(cursor.lastrowid)
        if not active_is_self_replace:
            try:
                _reset(_root())
                _save(
                    _root(),
                    run_id=run_id,
                    project_id=pid,
                    number=None,
                    kind=static.KIND,
                    status="starting",
                    supervisor_pid=0,
                    app_pid=0,
                    caddy_pid=0,
                    child_pid=0,
                    codes={},
                )
            except (OSError, PreviewError) as exc:
                mark_failed(
                    run_id,
                    f"无法建立预览控制目录：{exc}",
                    conn=external,
                    notify_failure=False,
                )
                raise
        return run_id


def restart_static(old_run_id: int, new_run_id: int) -> None:
    """Stop this project's previous main-branch static preview, then wake the replacement."""
    try:
        stop(expected_run_id=old_run_id)
    except PreviewError as exc:
        mark_failed(new_run_id, str(exc), notify_failure=False)
        return
    with db.connect() as conn:
        row = conn.execute(
            "SELECT project_id, result FROM runs WHERE id=? AND stage='preview'",
            (new_run_id,),
        ).fetchone()
        if not row or row["result"] != "starting":
            return
        pid = row["project_id"]
    try:
        _reset(_root())
        _save(
            _root(),
            run_id=new_run_id,
            project_id=pid,
            number=None,
            kind=static.KIND,
            status="starting",
            supervisor_pid=0,
            app_pid=0,
            caddy_pid=0,
            child_pid=0,
            codes={},
        )
    except (OSError, PreviewError) as exc:
        mark_failed(
            new_run_id,
            f"无法建立预览控制目录：{exc}",
            notify_failure=False,
        )
        return
    wake(new_run_id)


def enqueue_project(
    conn, project, source: ProjectPreview, entry: ProjectBuildPreview
) -> int:
    """Enqueue an admin-requested build without a Bug, acceptance or merge binding."""
    if os.getenv("BUGPILOT_PREVIEW_ID") or source.error or not source.commit:
        raise PreviewError(source.error or "无法读取主分支")
    if not entry.configured or not entry.enabled or not entry.build_ready:
        raise PreviewError("请先登记构建命令并在项目设置中启用该端预览")
    pid = project["id"]
    (repo,) = json.loads(project["repos"])
    key = entry.platform
    stage = "wechat" if key == "wechat" else "build"
    name = {"wechat": "微信测试构建", "android": "Android 构建", "ios": "iOS 构建"}[key]
    run_id = conn.execute(
        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,branch,commits) "
        "VALUES(?,NULL,?,'queued',?,?,?,?,?)",
        (
            pid,
            stage,
            db.now(),
            int(time.time()),
            f"主分支预览 · {name} · 提交 {source.commit[:8]}",
            source.branch,
            json.dumps([f"{repo['name']}: {source.commit}"]),
        ),
    ).lastrowid
    if key == "wechat":
        conn.execute(
            "INSERT INTO wechat_runs(run_id,target,origin,appid) VALUES(?,'test','manual',?)",
            (run_id, wechat.config(conn, pid)["test_appid"]),
        )
    else:
        conn.execute(
            "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,?,'manual')",
            (run_id, key),
        )
    return run_id


def _acceptance_platform(row, kind: str) -> str:
    """Who provides the current acceptance: a release, a platform, or the Web slot."""
    if row["stage"] == "preview":
        return kind
    if row["stage"] == "wechat":
        return "wechat"
    if row["stage"] == "build":
        return row["platform"]
    return "release"


def view(conn, pid: str, number: int, user_id: int, *, admin: bool) -> Preview:
    bug = conn.execute(
        "SELECT reporter_id, status FROM bugs WHERE project_id=? AND number=?",
        (pid, number),
    ).fetchone()
    project = conn.execute(
        "SELECT repos, auto_merge FROM projects WHERE id=?", (pid,)
    ).fetchone()
    repos = json.loads(project["repos"]) if project else []
    run = _latest_repair(conn, pid, number)
    commits = json.loads(run["commits"]) if run else []
    fix = _fix_oid(commits, repos[0]["name"]) if len(repos) == 1 else ""
    row = conn.execute(
        "SELECT * FROM runs WHERE project_id=? AND number=? AND stage='preview' ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    static_run = bool(row and _is_static_summary(row["summary"]))
    static_lan_run = bool(
        row and row["summary"] and row["summary"].startswith(_STATIC_LAN_QUEUE_LABEL)
    )
    static_active = static_run and row["result"] in {"starting", "ready"}
    static_cfg = static.config(conn, pid)
    wechat_view = wechat.view(conn, pid, number, admin=admin)
    if static_active or static.eligible(conn, pid, repos):
        kind = static.KIND
        enabled = run is not None
    else:
        kind = "web"
        enabled = (
            len(repos) == 1
            and is_bugpilot_source(Path(repos[0]["path"]))
            and run is not None
        )
    if kind == static.KIND:
        if static_active:
            access_mode = "lan" if static_lan_run else "loopback"
        elif static_cfg is not None:
            access_mode = static_cfg["access"]
        else:
            access_mode = "lan" if static_lan_run else "loopback"
    else:
        access_mode = "lan"
    auto_merge = bool(
        project
        and project["auto_merge"]
        and not os.getenv("BUGPILOT_PREVIEW_ID")
        and fix
    )
    can_merge_on_close = bool(
        not os.getenv("BUGPILOT_PREVIEW_ID")
        and fix
        and run
        and run["branch"]
        and len(repos) == 1
        and repos[0].get("branch")
    )
    acceptance = (
        accepted(conn, pid, number) if bug and bug["status"] == "retest" else None
    )
    value = Preview(
        kind=kind,
        enabled=enabled,
        repair_run_id=int(run["id"]) if run else None,
        acceptance_run_id=acceptance["id"] if acceptance is not None else None,
        acceptance_platform=(
            _acceptance_platform(acceptance, kind) if acceptance is not None else None
        ),
        access=access_mode,
        branch=run["branch"] if run else "",
        commit=fix,
        target_branch=repos[0]["branch"] if len(repos) == 1 else "",
        auto_merge=auto_merge,
        merge_on_close=auto_merge and acceptance is not None,
        can_merge_on_close=can_merge_on_close,
        platforms=_platform_views(conn, pid, number, wechat_view),
    )
    if len(repos) == 1 and fix:
        value._repository = repository_identity(repos[0])
    value.revision = db.digest(
        json.dumps(
            [
                pid,
                number,
                bug["status"] if bug else None,
                value.repair_run_id,
                value.branch,
                fix,
                value._repository,
                value.target_branch,
                value.acceptance_run_id,
                auto_merge,
            ]
        )
    )
    if not row:
        return value
    value.status = (
        row["result"]
        if row["result"] in {"starting", "ready", "failed", "stopped"}
        else "idle"
    )
    value.run_id = row["id"]
    value.error = row["error"]
    if admin and (kind == static.KIND or static_run):
        value.has_log = runlog.log_path("preview", row["id"]).is_file()
    if kind == static.KIND or static_run:
        if (
            static_run
            and row["result"] == "ready"
            and fix
            and _fix_oid(json.loads(row["commits"])) == fix
        ):
            current = state()
            url = current.get("url")
            if (
                current.get("run_id") == row["id"]
                and current.get("kind") == static.KIND
                and current.get("status") == "ready"
                and current.get("commit") == fix
                and isinstance(url, str)
                and _supervisor_alive(current)
            ):
                if static_lan_run or current.get("access") == "lan":
                    if _is_lan_preview_url(url):
                        value.access = "lan"
                        value.url = url
                        value.qr_url = (
                            f"/api/projects/{pid}/runs/{row['id']}/preview/qr.png"
                        )
                elif admin and re.fullmatch(r"http://127\.0\.0\.1:\d{1,5}", url):
                    value.access = "loopback"
                    value.url = url
        return value
    value.url = row["summary"] if row["result"] == "ready" else ""
    if row["result"] == "ready" and (admin or (bug and bug["reporter_id"] == user_id)):
        current = state()
        codes = current.get("codes", {})
        if current.get("run_id") == row["id"]:
            value.login_code = codes.get(str(user_id), "")
    return value


class Supervisor:
    def __init__(self, req: Request):
        self.req = req
        self.root = _root()
        self.token = secrets.token_urlsafe(24)
        self.app = None
        self.caddy = None
        self.child = None
        self.stopping = False

    def _signal(self, signum, frame):
        self.stopping = True
        for process in (self.child, self.app, self.caddy):
            if process and process.poll() is None:
                if shared.signal_process_group(process.pid, signal.SIGTERM) != "sent":
                    shared.signal_pid(process.pid, signal.SIGTERM)

    def _command(self, argv, cwd, env, log, timeout=900):
        with log.open("ab") as out:
            self.child = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            _save(self.root, child_pid=self.child.pid)
            try:
                code = self.child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                shared.signal_process_group(self.child.pid, signal.SIGKILL)
                shared.sweep_process_group(
                    self.child,
                    term_grace=0.5,
                    sweep_grace=1.0,
                    require_scan=False,
                    suppress_errors=True,
                )
                raise PreviewError("预览构建超时")
            finally:
                self.child = None
                _save(self.root, child_pid=0)
        if code and not self.stopping:
            raise PreviewError(
                f"预览构建命令失败（exit {code}）：{' '.join(map(str, argv[:3]))}"
            )

    def _static_repositories(self, conn) -> list[str]:
        req = self.req
        project = conn.execute(
            "SELECT repos FROM projects WHERE id=?", (req.project_id,)
        ).fetchone()
        repos = json.loads(project["repos"]) if project else []
        queued = conn.execute(
            "SELECT result,summary FROM runs WHERE id=? AND stage='preview'",
            (req.run_id,),
        ).fetchone()
        if req.number is None:
            if (
                not static.eligible(conn, req.project_id, repos)
                or Path(repos[0]["path"]).resolve() != req.repo.source
                or repos[0]["branch"] != req.repo.branch
                or not queued
                or queued["result"] != "starting"
                or not _is_static_summary(queued["summary"])
            ):
                raise PreviewError("静态预览的登记或主分支配置已变化，请重新启动")
            return wechat._registered(conn)
        run = _latest_repair(conn, req.project_id, req.number)
        if (
            not static.eligible(conn, req.project_id, repos)
            or Path(repos[0]["path"]).resolve() != req.repo.source
            or not run
            or run["branch"] != req.repo.work_branch
            or _fix_oid(json.loads(run["commits"]), req.repo.name) != req.fix
            or not queued
            or queued["result"] != "starting"
            or not _is_static_summary(queued["summary"])
        ):
            raise PreviewError("静态预览的登记或修复提交已变化，请重新启动")
        return wechat._registered(conn)

    def _run_static(self, git_home: Path) -> None:
        with db.connect() as conn:
            registered = self._static_repositories(conn)
            cfg = static.config(conn, self.req.project_id)
        if cfg is None:
            raise PreviewError("静态预览配置不存在")
        _save(
            self.root,
            access=cfg["access"],
            lan_ip=db.lan_ip() if cfg["access"] == "lan" else "",
        )
        source = self.root / "source"
        dist = self.root / "dist"
        snapshot(self.req, source, git_home)
        log_file = runlog.log_path("preview", self.req.run_id)
        _private(log_file.parent)
        try:
            static.build(
                source,
                dist,
                self.root / "session",
                log_file,
                registered,
                cancel=lambda: self.stopping,
                on_start=lambda pid: _save(self.root, child_pid=pid),
                config=cfg,
                pid=self.req.project_id,
                repo_source=self.req.repo.source,
                fix="" if self.req.number is None else self.req.fix,
                git_home=git_home,
            )
        except shared.Cancelled as exc:
            if self.stopping:
                return
            raise PreviewError(f"静态预览{exc}") from None
        except isolation.IsolationError as exc:
            raise PreviewError(str(exc)) from None
        finally:
            _save(self.root, child_pid=0)
        if self.stopping:
            return
        # 构建结束后再核对分支；不把已经被替换的修复发布为就绪预览。
        _check_snapshot_ref(self.req, git_home)
        with db.connect() as conn:
            self._static_repositories(conn)
            cfg = static.config(conn, self.req.project_id)
        if cfg is None:
            raise PreviewError("静态预览配置已变化，请重新启动")
        access = cfg["access"]
        spa = cfg["spa"]
        csp_mode = cfg["csp_mode"]
        control = self.root / "control"
        config_path = control / "Caddyfile"
        caddy = shutil.which("caddy")
        if not caddy:
            raise PreviewError("找不到已安装的 Caddy")
        if access == "lan":
            from . import domain

            ip = db.lan_ip()
            if not ip:
                raise PreviewError("没有可用的局域网 IPv4，无法提供局域网静态预览")
            port = _free_port(ip)
            cfg_text = static.caddy_config(
                dist,
                port,
                self.token,
                self.req.fix,
                access="lan",
                lan_ip=ip,
                spa=spa,
                csp_mode=csp_mode,
            )
            cert_info = domain.inspect_cert()
            domain_cert_mtime = 0
            if cert_info is not None and cert_info.valid:
                try:
                    domain_cert_mtime = int(cert_info.cert_path.stat().st_mtime_ns)
                except OSError:
                    domain_cert_mtime = 0
                cfg_text = domain.add_caddy_domain_block(
                    cfg_text,
                    domain_host=cert_info.hostname,
                    port=port,
                    lan_ip=ip,
                    cert_file=cert_info.cert_path,
                    key_file=cert_info.key_path,
                    wildcard=cert_info.wildcard,
                )
                active_host = domain.active_hostname() or cert_info.hostname
                url = f"https://{active_host}:{port}"
            else:
                url = f"https://{ip}:{port}"
            config_path.write_text(cfg_text)
            caddy_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(control),
                "XDG_DATA_HOME": str(db.home() / "caddy/data"),
                "XDG_CONFIG_HOME": str(control / "caddy-config"),
                "XDG_CACHE_HOME": str(self.root / "cache/caddy"),
            }
            cert = db.home() / "caddy/data/caddy/pki/authorities/local/root.crt"
        else:
            ip = ""
            domain_cert_mtime = 0
            port = _free_port()
            url = f"http://127.0.0.1:{port}"
            config_path.write_text(
                static.caddy_config(
                    dist,
                    port,
                    self.token,
                    self.req.fix,
                    access="loopback",
                    spa=spa,
                    csp_mode=csp_mode,
                )
            )
            caddy_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(control),
                "XDG_DATA_HOME": str(self.root / "cache/caddy"),
                "XDG_CONFIG_HOME": str(control / "caddy-config"),
            }
            cert = None
        with (self.root / "logs/caddy.log").open("ab") as out:
            self.caddy = subprocess.Popen(
                [caddy, "run", "--config", str(config_path), "--adapter", "caddyfile"],
                cwd=control,
                env=caddy_env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        _save(
            self.root,
            caddy_pid=self.caddy.pid,
            public_port=port,
            access=access,
            lan_ip=ip,
            domain_cert_mtime=domain_cert_mtime,
        )
        for _ in range(120):
            if self.stopping:
                return
            if self.caddy.poll() is not None:
                raise PreviewError("静态预览服务提前退出")
            if access == "lan":
                if _health(port, self.token, self.req.fix, cert) and _health(
                    port, self.token, self.req.fix, cert, host=ip
                ):
                    break
            elif _health(port, self.token, self.req.fix):
                break
            time.sleep(0.5)
        else:
            raise PreviewError("静态预览健康检查超时")
        with db.connect(write=True) as conn:
            if self.stopping:
                return
            self._static_repositories(conn)
            _mark(self.req.run_id, "ready", url=url, conn=conn)
        _save(
            self.root,
            status="ready",
            url=url,
            access=access,
            lan_ip=ip,
            domain_cert_mtime=domain_cert_mtime,
            error="",
        )
        while not self.stopping and self.caddy.poll() is None:
            time.sleep(1)
        if not self.stopping:
            raise PreviewError("静态预览服务意外退出")

    def run(self) -> None:
        signal.signal(signal.SIGTERM, self._signal)
        signal.signal(signal.SIGINT, self._signal)
        result = "failed"
        try:
            if self.req.repo.source.is_relative_to(self.root.resolve()):
                raise PreviewError("拒绝清理位于源码路径内的预览目录")
            _reset(self.root)
            _save(
                self.root,
                run_id=self.req.run_id,
                project_id=self.req.project_id,
                number=self.req.number,
                kind=self.req.kind,
                status="starting",
                supervisor_pid=os.getpid(),
                token=self.token,
                commit=self.req.fix,
                branch=self.req.repo.work_branch,
                access="lan" if self.req.kind != static.KIND else "",
                lan_ip=db.lan_ip() if self.req.kind != static.KIND else "",
                app_pid=0,
                caddy_pid=0,
                child_pid=0,
                codes={},
            )
            git_home = self.root / "control/git-home"
            _private(git_home)
            if self.req.kind == static.KIND:
                self._run_static(git_home)
                result = "stopped"
                return
            snapshot(self.req, self.root / "source", git_home)
            clone_database(
                db.home(),
                self.root / "home",
                self.root / "control",
                self.req.project_id,
                self.req.run_id,
                self.root / "source",
            )
            credentials = json.loads(
                (self.root / "control/credentials.json").read_text()
            )["codes"]
            _save(self.root, codes=credentials)
            (self.root / "control/credentials.json").unlink()
            node, npm = node_tools()
            session = self.root / "session"
            for name in ("home", "tmp"):
                _private(session / name)
            profile = isolation.bash_profile(
                self.root / "source",
                [],
                session,
                cwd=self.root / "source/web",
            )
            env = {
                **isolation.bash_env(session),
                "PATH": f"{node.parent}:{isolation._agent_path()}",
                "CI": "true",
            }
            writable = [
                self.root / "source",
                self.root / "home",
                self.root / "tmp",
                self.root / "cache",
            ]
            sandbox = [isolation.SANDBOX, "-p", profile]
            log = self.root / "logs/build.log"
            web_dir = self.root / "source/web"
            self_controls = {
                rel: shared.digest((self.root / "source" / rel).read_bytes())
                for rel in (
                    "web/package.json",
                    "web/package-lock.json",
                    ".node-version",
                )
                if (self.root / "source" / rel).is_file()
            }
            nm_scope = f"self-{self.req.project_id}"
            nm_key = shared.node_modules_snapshot_key(
                NODE_VERSION, self_controls, extra="web"
            )
            restored_nm = shared.restore_node_modules_snapshot(
                nm_scope, nm_key, web_dir / "node_modules", self.root / "source"
            )
            build_steps: tuple[tuple, ...] = (
                ((node, npm, "run", "build"),)
                if restored_nm
                else (
                    (node, npm, "ci", "--no-audit", "--no-fund"),
                    (node, npm, "run", "build"),
                )
            )
            for arguments in build_steps:
                if self.stopping:
                    result = "stopped"
                    return
                self._command(
                    [*sandbox, *arguments],
                    web_dir,
                    env,
                    log,
                )
                if not restored_nm and arguments[2:3] == ("ci",):
                    shared.save_node_modules_snapshot(
                        nm_scope,
                        nm_key,
                        web_dir / "node_modules",
                        self.root / "source",
                    )
            if self.stopping:
                result = "stopped"
                return
            from . import domain

            ip = db.lan_ip()
            if not ip:
                raise PreviewError("没有可用的局域网 IPv4，无法提供 LAN 预览")
            backend = _free_port()
            public = _free_port(ip)
            config = caddy_config(ip, public, backend)
            cert_info = domain.inspect_cert()
            domain_cert_mtime = 0
            if cert_info is not None and cert_info.valid:
                try:
                    domain_cert_mtime = int(cert_info.cert_path.stat().st_mtime_ns)
                except OSError:
                    domain_cert_mtime = 0
                config = domain.add_caddy_domain_block(
                    config,
                    domain_host=cert_info.hostname,
                    port=public,
                    lan_ip=ip,
                    cert_file=cert_info.cert_path,
                    key_file=cert_info.key_path,
                    wildcard=cert_info.wildcard,
                )
                active_host = domain.active_hostname() or cert_info.hostname
                url = f"https://{active_host}:{public}"
            else:
                url = f"https://{ip}:{public}"
            (self.root / "control/Caddyfile").write_text(config)
            token = self.token
            app_profile = sandbox_profile(
                db.home(), Path(sys.prefix), writable, outbound=False
            )
            (self.root / "control/app.sb").write_text(app_profile)
            app_env = {
                "HOME": str(self.root / "home"),
                "PATH": "/usr/bin:/bin",
                "TMPDIR": str(self.root / "tmp"),
                "PYTHONPATH": str(self.root / "source/src"),
                "PYTHONNOUSERSITE": "1",
                "BUGPILOT_HOME": str(self.root / "home"),
                "BUGPILOT_WEB": str(self.root / "source/web/dist"),
                "BUGPILOT_LAN_URL": url,
                "BUGPILOT_SESSION_COOKIE": f"bugpilot_preview_{self.req.run_id}",
                "BUGPILOT_PREVIEW_ID": token,
                "BUGPILOT_PREVIEW_COMMIT": self.req.fix,
            }
            with (self.root / "logs/app.log").open("ab") as out:
                self.app = subprocess.Popen(
                    [
                        isolation.SANDBOX,
                        "-p",
                        app_profile,
                        sys.executable,
                        "-P",
                        "-m",
                        "bugpilot",
                        "serve",
                        "--entry",
                        "lan",
                        "--port",
                        str(backend),
                    ],
                    cwd=self.root / "source",
                    env=app_env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                )
            _save(
                self.root,
                app_pid=self.app.pid,
                backend_port=backend,
                public_port=public,
                url=url,
                access="lan",
                lan_ip=ip,
                domain_cert_mtime=domain_cert_mtime,
            )
            caddy = shutil.which("caddy")
            if not caddy:
                raise PreviewError("找不到已安装的 Caddy")
            caddy_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(self.root / "control"),
                "XDG_DATA_HOME": str(db.home() / "caddy/data"),
                "XDG_CONFIG_HOME": str(self.root / "control/caddy-config"),
                "XDG_CACHE_HOME": str(self.root / "cache/caddy"),
            }
            with (self.root / "logs/caddy.log").open("ab") as out:
                subprocess.run(
                    [
                        caddy,
                        "validate",
                        "--config",
                        str(self.root / "control/Caddyfile"),
                        "--adapter",
                        "caddyfile",
                    ],
                    env=caddy_env,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    timeout=30,
                    check=True,
                )
                self.caddy = subprocess.Popen(
                    [
                        caddy,
                        "run",
                        "--config",
                        str(self.root / "control/Caddyfile"),
                        "--adapter",
                        "caddyfile",
                    ],
                    cwd=self.root / "control",
                    env=caddy_env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=subprocess.STDOUT,
                )
            _save(self.root, caddy_pid=self.caddy.pid)
            cert = db.home() / "caddy/data/caddy/pki/authorities/local/root.crt"
            for _ in range(120):
                if self.app.poll() is not None or self.caddy.poll() is not None:
                    raise PreviewError("预览应用或 Caddy 提前退出")
                if (
                    _health(backend, token, self.req.fix)
                    and _health(public, token, self.req.fix, cert)
                    and _health(public, token, self.req.fix, cert, host=ip)
                ):
                    break
                time.sleep(0.5)
            else:
                raise PreviewError("预览健康检查超时")
            _mark(self.req.run_id, "ready", url=url)
            _save(
                self.root,
                status="ready",
                url=url,
                access="lan",
                lan_ip=ip,
                domain_cert_mtime=domain_cert_mtime,
                error="",
            )
            result = "ready"
            while (
                not self.stopping
                and self.app.poll() is None
                and self.caddy.poll() is None
            ):
                time.sleep(1)
            if not self.stopping:
                raise PreviewError("预览进程意外退出")
            result = "stopped"
        except (
            OSError,
            sqlite3.Error,
            subprocess.SubprocessError,
            repair.RepairError,
            PreviewError,
            ValueError,
        ) as exc:
            result = "failed"
            try:
                _save(self.root, status="failed", error=str(exc)[:2000])
            except OSError:
                pass
            mark_failed(self.req.run_id, str(exc))
        finally:
            for process in (self.child, self.app, self.caddy):
                if process and process.poll() is None:
                    if (
                        shared.signal_process_group(process.pid, signal.SIGTERM)
                        != "sent"
                    ):
                        shared.signal_pid(process.pid, signal.SIGTERM)
            for process in (self.child, self.app, self.caddy):
                if process:
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        shared.sweep_process_group(
                            process,
                            term_grace=1.0,
                            sweep_grace=1.0,
                            require_scan=False,
                            suppress_errors=True,
                        )
                    else:
                        shared.sweep_process_group(
                            process,
                            term_grace=0.0,
                            sweep_grace=1.0,
                            require_scan=False,
                            suppress_errors=True,
                        )
            if result == "stopped":
                _mark(self.req.run_id, "stopped")
            try:
                _save(
                    self.root,
                    status="stopped" if result == "stopped" else result,
                    app_pid=0,
                    caddy_pid=0,
                    child_pid=0,
                )
            except OSError:
                pass
            _cleanup(self.root)


def run(run_id: int) -> None:
    parent = _parent()
    _private(parent)
    with (parent / "supervisor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        Supervisor(request(run_id)).run()


def wake(run_id: int, *, lan_ip: str = "") -> subprocess.Popen:
    log = db.home() / "logs" / "preview-supervisor.log"
    _private(log.parent)
    env = None
    if lan_ip:
        valid_ip = _valid_private_ipv4(lan_ip)
        if not valid_ip:
            raise PreviewError("预览需要有效的 RFC 1918 局域网 IPv4")
        env = {**os.environ, "BUGPILOT_LAN_IP": valid_ip}
    with log.open("ab") as out:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "bugpilot", "preview-worker", str(run_id)],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def fail_to_start(run_id: int, message: str) -> None:
    """Release only the starting slot whose supervisor failed to spawn."""
    with (_parent() / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        current = state()
        if (
            current.get("run_id") != run_id
            or current.get("status") != "starting"
            or current.get("supervisor_pid")
        ):
            return
        mark_failed(run_id, message)
        _save(_root(), status="failed")


def _log_rebind_error(message: str) -> None:
    line = f"[{db.now()}] preview-rebind: {message}\n"
    try:
        log = db.home() / "logs" / "preview-supervisor.log"
        _private(log.parent)
        with log.open("a", encoding="utf-8") as out:
            out.write(line)
    except OSError:
        pass
    try:
        sys.stderr.write(line)
    except OSError:
        pass


def stop(*, expected_run_id: int | None = None) -> bool:
    current = state()
    run_id = current.get("run_id")
    if not run_id:
        return False
    target_run_id = int(run_id)
    if expected_run_id is not None and target_run_id != expected_run_id:
        return False
    was_active = current.get("status") in {"starting", "ready"}
    if was_active:
        try:
            with db.connect() as conn:
                row = conn.execute(
                    "SELECT result FROM runs WHERE id=? AND stage='preview'",
                    (target_run_id,),
                ).fetchone()
            if row is not None and row["result"] not in {"starting", "ready"}:
                was_active = False
        except (sqlite3.Error, OSError):
            pass
    pid = current.get("supervisor_pid")
    if _pid_exists(pid):
        alive = _supervisor_alive(current)
        if not alive and current.get("status") in {"starting", "ready"}:
            raise PreviewError("预览进程标识已变化，请人工核查")
        if alive:
            shared.signal_process_group(pid, signal.SIGTERM)
            for _ in range(100):
                if not _supervisor_alive(current):
                    break
                time.sleep(0.1)
            if _supervisor_alive(current):
                shared.signal_process_group(pid, signal.SIGKILL)
    latest = state()
    if (
        expected_run_id is not None
        and latest.get("run_id") is not None
        and int(latest["run_id"]) != expected_run_id
    ):
        return False
    current = latest or current
    for key in ("child_pid", "app_pid", "caddy_pid"):
        child = current.get(key)
        if not _pid_exists(child):
            continue
        if str(_root()) not in _command(child):
            raise PreviewError(f"预览子进程 {child} 身份无法确认，请人工核查")
        if shared.signal_process_group(child, signal.SIGTERM) != "sent":
            shared.signal_pid(child, signal.SIGTERM)
    for _ in range(50):
        if not any(
            _pid_exists(current.get(key))
            for key in ("child_pid", "app_pid", "caddy_pid")
        ):
            break
        time.sleep(0.1)
    for key in ("child_pid", "app_pid", "caddy_pid"):
        child = current.get(key)
        if _pid_exists(child) and str(_root()) in _command(child):
            if shared.signal_process_group(child, signal.SIGKILL) != "sent":
                shared.signal_pid(child, signal.SIGKILL)
    parent = _parent()
    _private(parent)
    with (parent / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest = state()
        latest_run_id = latest.get("run_id")
        if expected_run_id is not None and (
            latest_run_id is None or int(latest_run_id) != expected_run_id
        ):
            return False
        if (
            expected_run_id is None
            and latest_run_id is not None
            and int(latest_run_id) != target_run_id
        ):
            return False
        if (latest or current).get("status") in {"starting", "ready"}:
            _mark(target_run_id, "stopped")
        _save(_root(), status="stopped", app_pid=0, caddy_pid=0, child_pid=0)
        _cleanup(_root())
    return was_active


def rebind_lan(new_ip: str = "") -> bool:
    """Stop an active LAN preview bound to a stale IP/domain and restart it on the current binding.

    Returns True when a stale LAN preview was stopped (and re-enqueued if still eligible),
    or False when no active LAN preview needs rebinding.
    """
    ctx = _active_lan_context(new_ip)
    if ctx is None:
        return False
    current, target_ip = ctx
    if not _active_lan_is_stale(current, target_ip):
        return False

    old_run_id = int(current["run_id"])
    pid = str(current.get("project_id") or "")
    number = current.get("number")
    kind = str(current.get("kind") or "")
    if not stop(expected_run_id=old_run_id):
        return False
    if not pid:
        return True

    new_run_id = 0
    try:
        if number is None and kind == static.KIND:
            project = None
            view_data = None
            with db.connect() as conn:
                row = conn.execute(
                    "SELECT * FROM projects WHERE id=?", (pid,)
                ).fetchone()
                if row is not None:
                    project = dict(row)
                    view_data = project_view(conn, row, admin=True)
            if project is not None and view_data is not None:
                entry = next(
                    (
                        item
                        for item in view_data.platforms
                        if item.platform == static.KIND
                    ),
                    None,
                )
                if entry is not None:
                    new_run_id = enqueue_project_static(None, project, view_data, entry)
        elif isinstance(number, int) and not isinstance(number, bool):
            new_run_id = enqueue(pid, number, allow_retest=True)
    except (PreviewError, sqlite3.Error, OSError) as exc:
        _log_rebind_error(
            f"重绑后重新入队失败（project={pid}, number={number}）：{exc}"
        )
        return True
    if new_run_id:
        try:
            wake(new_run_id, lan_ip=target_ip)
        except (PreviewError, OSError) as exc:
            _log_rebind_error(f"重绑后拉起预览 #{new_run_id} 失败：{exc}")
            mark_failed(
                new_run_id,
                f"重绑后无法启动预览：{exc}",
                notify_failure=False,
            )
            parent = _parent()
            _private(parent)
            with (parent / "lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if state().get("run_id") == new_run_id:
                    _save(
                        _root(),
                        status="failed",
                        error=str(exc)[:2000],
                        app_pid=0,
                        caddy_pid=0,
                        child_pid=0,
                    )
                    _cleanup(_root())
    return True
