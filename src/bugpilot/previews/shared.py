"""Safety helpers shared by isolated preview recipes: managed directories, path checks,
streaming snapshots, Seatbelt profiles, a scrubbing log and identity-checked process control.

Like `isolation.py` everything here is best effort: it narrows what an untrusted build can
see and reach, and is not a hard boundary."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
import errno
import fcntl
from functools import partial
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
import unicodedata
from urllib.parse import urlparse

from PIL import Image, UnidentifiedImageError

from .. import db, detect, host, isolation, mergeback, notify, repair, runlog


MARKER = ".bugpilot-preview"
# The hidden subcommand that runs the WeChat executor; its name is part of the identity check.
WORKER = "wechat-worker"
LOG_LIMIT = 8 * 1024 * 1024
DIAG_LIMIT = 4096
LOG_TRUNCATED = "\n[日志超过 8 MiB，已停止写入]\n".encode()
# Commands the build sandbox refuses outright: they reach other apps or the host itself.
_HOST_TOOLS = (
    "/usr/bin/osascript",
    "/usr/bin/open",
    "/usr/bin/automator",
    "/bin/launchctl",
    "/usr/bin/security",
    "/usr/bin/defaults",
    "/usr/bin/sudo",
    "/usr/bin/su",
    "/usr/sbin/installer",
    "/usr/sbin/systemsetup",
    "/usr/sbin/spctl",
    "/usr/sbin/nvram",
)
FLUTTER_CONTROL_RE = re.compile(
    r"(?:^|/)(?:pubspec\.ya?ml|pubspec\.lock|\.fvmrc|\.fvm/fvm_config\.json|"
    r"build\.ya?ml|l10n\.ya?ml)$|(?:^|/)hooks/"
)
_HEX_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")
_SAFE_CACHE_TOKEN = re.compile(r"[A-Za-z0-9._+-]+\Z")


class PreviewError(Exception):
    pass


class Cancelled(Exception):
    """A build step was ended by the cancel protocol or a timeout."""


def previews_root() -> Path:
    configured = os.environ.get("BUGPILOT_PREVIEWS")
    return (
        Path(configured or Path.home() / ".bugpilot" / "previews")
        .expanduser()
        .resolve()
    )


def project_repo(repos: list[dict], git_home: Path, *, head_only=False) -> repair.Repo:
    """Use the registered local branch, never the checkout or a caller-supplied ref."""
    if len(repos) != 1:
        raise PreviewError("主分支预览仅支持单仓库项目")
    item = repos[0]
    branch = item.get("branch", "")
    if (
        not branch
        or branch.startswith(("-", "refs/"))
        or branch.partition("/")[0].casefold() == detect.RESERVED_BRANCH.casefold()
    ):
        raise PreviewError("请先在项目设置里选择可用的本地主分支")
    source = Path(item["path"])
    if source != source.resolve() or source.is_relative_to(previews_root()):
        raise PreviewError("仓库路径已变化或位于预览受管目录内，请重新登记")
    repo = repair.Repo(
        name=item["name"],
        source=source,
        worktree=Path("/nonexistent"),
        branch=branch,
        stack=item.get("stack", ""),
        checks=[],
        guides=[],
        work_branch=branch,
    )
    try:
        if head_only:
            repo.base = repair._baseline_head(repo, git_home)
        else:
            repair._baseline(repo, git_home)
    except (repair.RepairError, ValueError) as exc:
        raise PreviewError(f"主分支 Git 检查未通过：{exc}") from exc
    return repo


_HEAD_CACHE: dict[tuple[str, str], tuple[tuple, repair.Repo]] = {}
_HEAD_LOCK = threading.Lock()
_HEAD_CACHE_LIMIT = 64


def _git_head_stamp(repos: list[dict]) -> tuple[tuple[str, str], tuple] | None:
    """Cheap, subprocess-free stamp for read-only project_head() caching.

    Returns None on any unexpected layout, symlink or forbidden git file so the caller
    falls back to the full git verification path and surfaces its exact error.
    """
    if len(repos) != 1:
        return None
    item = repos[0]
    branch = item.get("branch", "")
    if (
        not branch
        or branch.startswith(("-", "refs/"))
        or branch.partition("/")[0].casefold() == detect.RESERVED_BRANCH.casefold()
    ):
        return None
    try:
        source = Path(item["path"])
        resolved = source.resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if source != resolved or source.is_relative_to(previews_root()):
        return None
    gitdir = source / ".git"
    try:
        gstat = gitdir.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(gstat.st_mode) or not stat.S_ISDIR(gstat.st_mode):
        return None
    for rel in (
        "config",
        "HEAD",
        "objects",
        "refs",
        "packed-refs",
        "info",
        "worktrees",
    ):
        try:
            st = (gitdir / rel).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
    for rel in (
        "commondir",
        "objects/info/alternates",
        "objects/info/http-alternates",
        "info/attributes",
    ):
        if os.path.lexists(gitdir / rel):
            return None
    ref_parts = PurePosixPath(branch).parts
    if not ref_parts or any(part in {".", "..", ""} for part in ref_parts):
        return None
    ref_path = gitdir.joinpath("refs", "heads", *ref_parts)
    stamps: list[tuple] = [
        item.get("name", ""),
        item.get("stack", ""),
        str(previews_root()),
        (gstat.st_ino, gstat.st_mtime_ns),
    ]
    for target in (
        gitdir / "config",
        gitdir / "HEAD",
        gitdir / "packed-refs",
        ref_path,
    ):
        try:
            st = target.lstat()
        except FileNotFoundError:
            stamps.append((False, 0, 0, 0, b""))
            continue
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            return None
        content = b""
        if target == ref_path and stat.S_ISREG(st.st_mode) and st.st_size <= 128:
            try:
                content = target.read_bytes()
            except OSError:
                return None
        stamps.append((True, st.st_ino, st.st_size, st.st_mtime_ns, content))
    return (str(source), branch), tuple(stamps)


def clear_head_cache() -> None:
    with _HEAD_LOCK:
        _HEAD_CACHE.clear()


def project_head(repos: list[dict]) -> repair.Repo:
    tagged = _git_head_stamp(repos)
    if tagged is not None:
        key, stamp = tagged
        with _HEAD_LOCK:
            cached = _HEAD_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            old = cached[1]
            return repair.Repo(
                name=old.name,
                source=old.source,
                worktree=old.worktree,
                branch=old.branch,
                stack=old.stack,
                checks=[],
                guides=[],
                base=old.base,
                work_branch=old.work_branch,
            )
    with tempfile.TemporaryDirectory() as home:
        repo = project_repo(repos, Path(home), head_only=True)
    if tagged is not None:
        key, stamp = tagged
        with _HEAD_LOCK:
            if len(_HEAD_CACHE) >= _HEAD_CACHE_LIMIT and key not in _HEAD_CACHE:
                _HEAD_CACHE.clear()
            _HEAD_CACHE[key] = (stamp, repo)
    return repo


def project_source_matches(conn, row: dict) -> bool:
    """A moved baseline must never be presented as the source of an older build."""
    project = conn.execute(
        "SELECT repos FROM projects WHERE id=?", (row["project_id"],)
    ).fetchone()
    if not project or row["number"] is not None:
        return False
    try:
        repo = project_head(json.loads(project["repos"]))
    except (PreviewError, OSError):
        return False
    return repo.branch == row["branch"] and repo.base == row["fix"]


def project_repos(conn, pid: str) -> list[dict]:
    row = conn.execute("SELECT repos FROM projects WHERE id=?", (pid,)).fetchone()
    return json.loads(row["repos"]) if row else []


def latest_repair(conn, pid: str, number: int):
    run = conn.execute(
        "SELECT * FROM runs WHERE project_id=? AND number=? AND result='modified' "
        "ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    state = db.merge_repair(conn, pid, number)
    if state and (
        not run
        or run["id"] != state["run_id"]
        or not state["candidate"]
        or repair_fix(run) != state["candidate"]
    ):
        return None
    return run


def conflict_source_matches(conn, row) -> bool:
    """Check the actual refs again before publishing a long-running build."""
    pid, number = row["project_id"], row["number"]
    if number is None or not db.merge_repair(conn, pid, number):
        return True
    from .. import preview

    repos = project_repos(conn, pid)
    if len(repos) != 1:
        return False
    try:
        repo = mergeback.repository(repos[0], row["branch"])
        fix = row["fix"] if "fix" in row.keys() else repair_fix(row, repo.name)
        with tempfile.TemporaryDirectory() as home:
            return preview.validate_candidate(conn, pid, number, repo, fix, Path(home))
    except (OSError, PreviewError):
        return False


def repair_fix(run, name: str = "") -> str:
    commits = json.loads(run["commits"]) if run else []
    return repair.commit_oid(commits[0], name) if len(commits) == 1 else ""


def private_dir(path: Path, mode=0o700) -> None:
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise PreviewError(f"预览路径必须归当前用户所有且不能是符号链接：{path}")
    path.chmod(mode)


def prepare_run(run: Path) -> None:
    """Each executor owns a marked, private snapshot, home and scratch directory."""
    private_dir(run.parent)
    private_dir(run)
    (run / MARKER).touch(mode=0o600)
    for name in ("source", "home", "tmp"):
        private_dir(run / name)


def discard(paths: list[Path]) -> None:
    """Delete packages after the transaction that gave them up has committed."""
    for path in paths:
        try:
            path.unlink()
        except OSError:
            pass


def _package_fd(source: Path, package: Path) -> int:
    """The build can replace even an intermediate output directory with a link."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    try:
        folder = os.open(source, flags)
        try:
            for part in package.relative_to(source).parts[:-1]:
                child = os.open(part, flags, dir_fd=folder)
                os.close(folder)
                folder = child
            return os.open(
                package.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
            )
        finally:
            os.close(folder)
    except OSError as exc:
        raise PreviewError("构建产物路径含链接或无法读取") from exc


@contextmanager
def unbound_package(path: Path):
    """Compensate only until the run and its verified package commit together."""
    info = path.lstat()
    try:
        yield
    except BaseException:
        db.unlink_owned(path, info)
        raise


def collect_package(
    source: Path, globs: list[str], target: Path, limit: int, too_large: str
) -> tuple[Path, int, str]:
    """Copy the single declared build output for the platform's offline verifier."""
    relative_paths(globs, "产物规则")
    found = {
        path
        for pattern in globs
        for path in source.glob(pattern)
        if not path.is_symlink() and path.is_file()
    }
    if len(found) != 1:
        raise PreviewError(
            f"构建命令结束后按登记的产物规则找到 {len(found)} 个安装包，须恰好一个"
        )
    digest, size = hashlib.sha256(), 0
    with os.fdopen(_package_fd(source, found.pop()), "rb") as origin:
        if not stat.S_ISREG(os.fstat(origin.fileno()).st_mode):
            raise PreviewError("构建产物必须是普通文件")
        # Downloads require a committed package row. Reserve its name exclusively
        # so a stale file left by an interrupted release is never overwritten.
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise PreviewError("安装包目标已被占用，请重新构建") from exc
        with unbound_package(target):
            with os.fdopen(fd, "wb") as out:
                while chunk := origin.read(1 << 20):
                    size += len(chunk)
                    if size > limit:
                        raise PreviewError(too_large)
                    digest.update(chunk)
                    out.write(chunk)
    return target, size, digest.hexdigest()


def link_package(conn, source: Path, target: Path, size: int) -> None:
    """Publish a private file without consuming the staged token before commit.

    Both names live in the same managed directory. A failed second package or a
    failed COMMIT must leave the original file available for a retry.
    """
    info = source.lstat()
    if (
        source.parent != target.parent
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or info.st_size != size
    ):
        raise PreviewError("安装包文件状态已变化，请重新上传")
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        # The executor may have died between link and COMMIT. Never overwrite a
        # different file, including a reused run ID or a symbolic link.
        pass
    if not os.path.samestat(target.lstat(), info):
        raise PreviewError("安装包目标已被占用，请重新上传")
    db.on_rollback(conn, lambda: db.unlink_owned(target, info))
    db.on_commit(conn, lambda: db.unlink_owned(source, info))


def sweep_packages(
    conn, root: Path, suffix: str, known: set[str], cutoff: float
) -> None:
    """Sweep uploads under the write lock, leaving active partials and runs alone."""
    staged_links = set()
    for path in root.iterdir():
        name = path.name
        staged = name.startswith("staged-") and name.endswith(suffix)
        if not staged and not (name.startswith("upload-") and name.endswith(".part")):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            # Another request finished its partial upload or post-commit cleanup.
            continue
        if staged and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
            staged_links.add((info.st_dev, info.st_ino))
        stale = path.stem[7:] not in known if staged else info.st_mtime < cutoff
        if stale:
            db.on_commit(conn, partial(db.unlink_owned, path, info))
    if not staged_links:
        return
    for path in root.glob(f"*{suffix}"):
        if not re.fullmatch(r"[1-9][0-9]{0,18}", path.stem):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        # A crash before COMMIT leaves two names for the staged package. A raw ID
        # is not evidence of ownership. Remove this link before IDs can be reused.
        if (info.st_dev, info.st_ino) in staged_links and not conn.execute(
            "SELECT 1 FROM runs WHERE id=?", (path.stem,)
        ).fetchone():
            db.unlink_owned(path, info)


def json_write(path: Path, value: dict) -> None:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    temp = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    with temp.open("xb") as out:
        out.write(data)
    temp.chmod(0o600)
    temp.replace(path)


def pid_exists(pid) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    return signal_pid(pid, 0) in ("sent", "eperm")


def signal_pid(pid: int, signum: int) -> str:
    """Send `signum` to one PID; returns 'sent', 'missing' (ESRCH) or 'eperm' (EPERM)."""
    if not isinstance(pid, int) or pid <= 0:
        return "missing"
    try:
        os.kill(pid, signum)
        return "sent"
    except ProcessLookupError:
        return "missing"
    except PermissionError:
        return "eperm"


def signal_process_group(pgid: int, signum: int) -> str:
    """Send `signum` to a process group; returns 'sent', 'missing' (ESRCH) or 'eperm' (EPERM).

    On macOS (XNU), `killpg(pgid, sig)` returns EPERM when the process group still exists
    in the kernel table but every remaining member is exiting/zombie (or un-signalable).
    """
    if not isinstance(pgid, int) or pgid <= 0:
        return "missing"
    try:
        os.killpg(pgid, signum)
        return "sent"
    except ProcessLookupError:
        return "missing"
    except PermissionError:
        return "eperm"


def process_identity(pid) -> str:
    """Start time of a live process of this user, or "" (PID reuse changes it)."""
    if not pid_exists(pid):
        return ""
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "uid=", "-o", "lstart="],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    parts = proc.stdout.strip().split(None, 1)
    return parts[1].strip() if len(parts) == 2 and parts[0] == str(os.getuid()) else ""


def command_line(pid) -> str:
    if not pid_exists(pid):
        return ""
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "uid=", "-o", "command="],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    line = proc.stdout.strip()
    return line if line.startswith(f"{os.getuid()} ") else ""


def kill_group(process: subprocess.Popen, grace: float = 5) -> None:
    """End a process and everything it started; each build step runs in its own session.

    Always waits to reap `process` before returning, including when `killpg` reports
    ESRCH/EPERM on an already-exiting or zombie leader.
    """
    for signum, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
        if process.poll() is not None:
            return
        outcome = signal_process_group(process.pid, signum)
        if outcome != "sent":
            signal_pid(process.pid, signal.SIGKILL)
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _ps(*, commands=True) -> list[tuple[int, int, bytes]] | None:
    """Return process identities or None if the listing cannot be read."""
    fields = "pid=,uid=,command=" if commands else "pid=,uid="
    try:
        listing = subprocess.run(
            ["/bin/ps", "-axo", fields],
            capture_output=True,
            text=True,
            errors="replace",
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=5,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    found = []
    for line in listing.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) >= 2 and parts[1].isdigit():
            command = parts[2].encode() if len(parts) == 3 else b""
            found.append((int(parts[0]), int(parts[1]), command))
    return found


def leftovers(run: Path) -> list[int]:
    """Processes of this user whose command line still names the run directory."""
    return _related(str(run).encode())


def session_members(leader: int, *, required=False) -> list[int]:
    """Processes still in the session, or the process group, that a sandboxed step started
    (its PID leads both). Checked through getpgid/getsid: `ps -o sess` prints 0 on current
    macOS. A process that called setsid is out of reach, by design."""
    listing = _ps(commands=False)
    if listing is None:
        if required:
            raise PreviewError("无法检查构建残留进程")
        return []
    found = []
    for pid, uid, _ in listing:
        if uid == os.getuid() and pid != os.getpid():
            try:
                if os.getpgid(pid) == leader or os.getsid(pid) == leader:
                    found.append(pid)
            except OSError:
                pass  # exited between the listing and the check
    return found


def _related(needle: bytes) -> list[int]:
    return [
        pid
        for pid, uid, command in _ps() or ()
        if uid == os.getuid() and pid != os.getpid() and needle in command
    ]


def _in_leader_session(pid: int, leader: int) -> bool:
    try:
        return os.getpgid(pid) == leader or os.getsid(pid) == leader
    except OSError:
        return False


def _direct_child_zombie(pid: int) -> bool:
    if not (hasattr(os, "waitid") and hasattr(os, "WNOWAIT")):
        return False
    try:
        return (
            os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        )
    except OSError:
        return False


def _reparented_zombie(pid: int) -> bool:
    """Whether `pid` is a zombie already reparented to PID 1 (launchd/init)."""
    try:
        proc = subprocess.run(
            ["/bin/ps", "-p", str(pid), "-o", "ppid=,stat="],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    parts = proc.stdout.strip().split()
    return len(parts) >= 2 and parts[0] == "1" and parts[1].startswith("Z")


def end_processes(
    pids: list[int], grace: float = 5, *, leader: int | None = None
) -> list[int]:
    """Terminate then kill; returns the PIDs that are still alive afterwards.

    When `leader` is provided, every signal and liveness check re-verifies that the PID
    still belongs to `leader`'s process group or session, preventing PID-reuse mis-kills
    and foreign-UID false positives.
    """
    if not pids:
        return []

    def alive(pid: int, *, check_reparented: bool = False) -> bool:
        if leader is not None and not _in_leader_session(pid, leader):
            return False
        if not pid_exists(pid) or _direct_child_zombie(pid):
            return False
        if check_reparented and _reparented_zombie(pid):
            return False
        return True

    for signum in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            if leader is not None and not _in_leader_session(pid, leader):
                continue
            signal_pid(pid, signum)
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            pids = [pid for pid in pids if alive(pid)]
            if not pids:
                return []
            remain = deadline - time.monotonic()
            if remain > 0:
                time.sleep(min(0.02, remain))
    return [pid for pid in pids if alive(pid, check_reparented=True)]


def _emit_diagnostic(log, text: str) -> None:
    if log is None:
        return
    writer = getattr(log, "write_diagnostic", None)
    if callable(writer):
        writer(text)


def sweep_process_group(
    process: subprocess.Popen,
    *,
    term_grace: float = 5.0,
    sweep_grace: float = 3.0,
    require_scan: bool = True,
    log=None,
    suppress_errors: bool = False,
) -> list[int]:
    """Terminate `process`, sweep its private group and session, and reap the leader.

    Handles macOS XNU `killpg(..., SIGKILL)` returning EPERM when only exiting/zombie
    descendants remain in the group, while still enforcing session-wide verification via
    `session_members()` + `end_processes(..., leader=process.pid)`.
    """
    if process.poll() is None:
        kill_group(process, grace=term_grace)
    # kill_group stops waiting when the leader exits. Sweep its private group even on
    # success, including children that ignored the leader's SIGTERM.
    saw_eperm = signal_process_group(process.pid, signal.SIGKILL) == "eperm"
    if process.poll() is None:
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            signal_pid(process.pid, signal.SIGKILL)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    # A child can close its pipes and create another process group without leaving this
    # session. A missing or EPERM leader group does not rule that out.
    try:
        members = session_members(process.pid, required=require_scan)
    except PreviewError as exc:
        if suppress_errors:
            _emit_diagnostic(log, f"[诊断] 进程清扫检查受限：{exc}\n")
            return []
        raise
    survivors = end_processes(members, grace=sweep_grace, leader=process.pid)
    if saw_eperm and not survivors:
        if signal_process_group(process.pid, 0) == "eperm":
            _emit_diagnostic(
                log,
                f"[诊断] 进程组 {process.pid} 清扫时曾返回 EPERM 且结束瞬间仍存在不可信号化成员（同 UID 存活残留为 0）\n",
            )
    if survivors:
        if suppress_errors:
            _emit_diagnostic(
                log,
                f"[诊断] 异常退场后仍有残留进程未退出（共 {len(survivors)} 个）\n",
            )
            return survivors
        raise PreviewError("构建残留进程未退出")
    return []


def fold(path: str) -> str:
    """macOS compares names after Unicode decomposition and case folding."""
    return unicodedata.normalize("NFD", path).casefold()


def extract(
    archive: bytes,
    destination: Path,
    *,
    files: int,
    file_size: int,
    total: int,
) -> int:
    """Unpack a tar snapshot into `destination`; only plain files and directories pass.

    Absolute paths, `..`, `.git`, symlinks, links, devices, fold conflicts and anything
    over the resource limits are refused. Returns the number of files written."""
    seen: dict[str, str] = {}

    def claim(path: PurePosixPath) -> None:
        for prefix in (path, *path.parents):
            key = fold(str(prefix))
            if seen.setdefault(key, str(prefix)) != str(prefix):
                raise PreviewError("快照在 macOS 上有文件名冲突")

    count = size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
            for member in bundle:
                name = member.name.rstrip("/")
                path = PurePosixPath(name)
                if member.isdir():
                    if not repair._posix_path(name):
                        raise PreviewError("快照包含不安全路径")
                    claim(path)
                    private_dir(destination.joinpath(*path.parts))
                    continue
                if not member.isfile() or not repair._posix_path(member.name):
                    raise PreviewError("快照只允许普通文件和目录，不含链接或设备")
                if member.size > file_size:
                    raise PreviewError("快照单个文件超过上限")
                count += 1
                size += member.size
                if count > files or size > total:
                    raise PreviewError("快照文件数量或总大小超过上限")
                claim(path)
                target = destination.joinpath(*path.parts)
                private_dir(target.parent)
                source = bundle.extractfile(member)
                assert source is not None
                fd = os.open(
                    target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                with open(fd, "wb") as out:
                    shutil.copyfileobj(source, out, 1024 * 1024)
                target.chmod(0o700 if member.mode & 0o100 else 0o600)
    except tarfile.TarError as exc:
        raise PreviewError("快照不是有效的 tar 归档") from exc
    return count


def _q(value) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _paths(paths, kind="subpath") -> str:
    return " ".join(f"({kind} {_q(path)})" for path in dict.fromkeys(paths))


def sandbox_profile(
    *,
    deny: list[Path],
    read: list[Path],
    write: list[Path],
    network: str,
    write_literals: list[Path] = (),
    allow_security_cli: bool = False,
    allow_xcode_darwin_dirs: bool = False,
) -> str:
    """Seatbelt profile of one sandboxed step.

    `deny` paths are unreadable first (the user directory, every registered repository, the
    data root, all previews and caches); `read` and `write` are allowed back in that order,
    so a step sees only its own run, its runtime and the listed directories. A writable
    directory is readable too: a working directory the process may not read makes getcwd
    fail with EPERM. `network` is
    "none" (no sockets at all), "https" (outbound 443 and DNS only, loopback refused),
    "local" (443 and DNS, plus this machine's own addresses on any port: a build command
    may run a local daemon such as Gradle's; nothing else on the LAN) or "outbound" (the
    trusted code step may connect out; nothing listens or binds)."""
    if sys.platform != "darwin" or not os.access(isolation.SANDBOX, os.X_OK):
        raise isolation.IsolationError("缺少可用的 macOS sandbox-exec")
    explicit_allowed = [*read, *write]
    darwin_rw_read = ""
    darwin_rw_write = ""
    extra_meta_sources: list[Path] = []
    if allow_xcode_darwin_dirs:
        # `xcrun`, `xcodebuild`, `ibtool`, `actool` and Foundation atomic writes query
        # kernel `confstr(_CS_DARWIN_USER_TEMP_DIR / _CACHE_DIR)` and `/private/tmp`
        # directly (ignoring TMPDIR). Re-applying `deny` immediately after `darwin_dirs`
        # and before explicit `read`/`write` keeps `BUGPILOT_HOME`, sibling previews,
        # worktrees and registered repositories unreadable/unwritable even when located
        # under `/private/var/folders/.../T`.
        user_tmp = isolation._user_temp().resolve()
        darwin_cache = (user_tmp.parent / "C").resolve()
        darwin_dirs = [user_tmp, darwin_cache, Path("/private/tmp").resolve()]
        extra_meta_sources.extend(darwin_dirs)
        darwin_paths = _paths(darwin_dirs)
        deny_paths = _paths(Path(path).resolve() for path in deny)
        darwin_rw_read = (
            f"(allow file-read* {darwin_paths})\n(deny file-read* {deny_paths})\n"
        )
        darwin_rw_write = (
            f"(allow file-write* {darwin_paths})\n(deny file-write* {deny_paths})\n"
        )
    # Seatbelt names no address but "*" and "localhost", and "localhost" is every address
    # of this machine, the LAN ones included.
    outbound = (
        "(deny network*)\n"
        '(allow network-outbound (remote ip "*:443"))\n'
        '(allow network-outbound (remote ip "*:53"))\n'
        '(allow network-outbound (literal "/private/var/run/mDNSResponder"))\n'
        '(allow file-read* file-write* (literal "/private/var/run/mDNSResponder"))\n'
    )
    rules = {
        "none": "(deny network*)",
        "https": outbound + '(deny network-outbound (remote ip "localhost:*"))',
        "local": outbound + '(allow network-outbound (remote ip "localhost:*"))\n'
        '(allow network-bind (local ip "localhost:*"))\n'
        '(allow network-inbound (local ip "localhost:*"))',
        "outbound": "(deny network-inbound)\n(deny network-bind)",
    }[network]
    metadata = _paths(
        [
            parent
            for path in (*explicit_allowed, *extra_meta_sources, *write_literals)
            for parent in Path(path).resolve().parents
        ],
        "literal",
    )
    literal_writes = (
        " "
        + _paths(
            [Path(path).resolve() for path in write_literals],
            "literal",
        )
        if write_literals
        else ""
    )
    blocked_tools = (
        tuple(tool for tool in _HOST_TOOLS if tool != "/usr/bin/security")
        if allow_security_cli
        else _HOST_TOOLS
    )
    return f"""(version 1)
(allow default)
(deny file-read* {_paths(Path(path).resolve() for path in deny)})
{darwin_rw_read}(allow file-read* {_paths(Path(path).resolve() for path in explicit_allowed)})
(allow file-read-metadata {metadata})
{rules}
(deny file-write*)
{darwin_rw_write}(allow file-write* {_paths([*(Path(path).resolve() for path in write), Path("/dev")])}{literal_writes})
(deny appleevent-send)
(deny process-exec {_paths(blocked_tools, "literal")})
"""


@dataclass(frozen=True)
class Held:
    """Outcome of taking an executor lock: whether this process holds it, and the record
    the previous holder left behind (what it was working on when it last ran)."""

    locked: bool
    previous: dict = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.locked


class Guard:
    """The one lock of one platform's executor, shared by whoever holds, signals or waits
    for it. The file records PID, process start identity and the current run, so a stop
    request can verify whom it signals; a second executor finds it taken and exits."""

    def __init__(self, root: Callable[[], Path], worker: str):
        self.root, self.worker = root, worker

    def state(self) -> dict:
        try:
            value = json.loads((self.root() / "lock").read_bytes())
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _write(self, handle, run_id: int, child: int) -> None:
        handle.seek(0)
        handle.truncate()
        handle.write(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "start": process_identity(os.getpid()),
                    "run": run_id,
                    "child": child,
                }
            )
        )
        handle.flush()

    @contextmanager
    def held(self, *, run_id: int = 0):
        root = self.root()
        private_dir(root)
        with (root / "lock").open("a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield Held(False)
                return
            try:
                # Read under the lock, before our own record replaces the last one.
                previous = self.state()
                self._write(handle, run_id, 0)
                yield Held(True, previous)
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def update(self, run_id: int, child: int = 0) -> None:
        """Only the process that owns the lock rewrites its record."""
        if self.state().get("pid") == os.getpid():
            with (self.root() / "lock").open("a") as handle:
                self._write(handle, run_id, child)

    def running(self, run_id: int | None = None) -> bool:
        """Whether a live executor of this user holds the lock, optionally for one run."""
        state = self.state()
        pid = state.get("pid")
        if not isinstance(pid, int) or self.worker not in command_line(pid):
            return False
        return (
            bool(process_identity(pid))
            and state.get("start") == process_identity(pid)
            and (run_id is None or state.get("run") == run_id)
        )

    def notify(self, run_id: int) -> None:
        """Ask the executor that holds `run_id` to re-check it at once. PID, start identity
        and command line are verified first; the executor also re-checks every two seconds."""
        state = self.state()
        if self.running(run_id):
            pid = state.get("pid")
            if isinstance(pid, int):
                signal_pid(pid, signal.SIGUSR1)


def wake_executor(platform: str, worker: str) -> subprocess.Popen | None:
    """Start one detached executor after a queue change or the minute tick."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return None
    log = db.home() / "logs" / platform / "worker.log"
    private_dir(log.parent)
    with log.open("ab") as out:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "bugpilot", worker],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def next_build(platform: str) -> int | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
            "WHERE r.stage='build' AND b.platform=? AND r.result='queued' "
            "ORDER BY r.id LIMIT 1",
            (platform,),
        ).fetchone()
    return row["id"] if row else None


def has_build_work(platform: str) -> bool:
    with db.connect() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE r.stage='build' AND b.platform=? "
                "AND r.result IN ('queued','building','uploading') LIMIT 1",
                (platform,),
            ).fetchone()
        )


def recover_builds(
    conn, platform: str, name: str, package: Callable[[int], Path]
) -> None:
    """Under this platform's lock, fail interrupted builds and leave queued work alone."""
    reason = "执行器中断，本轮未完成；请新建运行重试"
    for row in conn.execute(
        "SELECT r.project_id, r.number, r.id, b.step FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.stage='build' AND b.platform=? AND r.result IN ('building','uploading')",
        (platform,),
    ).fetchall():
        conn.execute(
            "UPDATE runs SET result='failed', finished_at=?, error=? WHERE id=?",
            (db.now(), reason, row["id"]),
        )
        if (
            row["step"] in ("pack", "export")
            and not conn.execute(
                "SELECT 1 FROM apks WHERE run_id=? UNION ALL SELECT 1 FROM ipas WHERE run_id=?",
                (row["id"], row["id"]),
            ).fetchone()
        ):
            target = package(row["id"])
            for path in (target, *target.parent.glob(f".{target.name}.*.part")):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.getuid()
                    and info.st_nlink == 1
                    and not info.st_mode & 0o077
                ):
                    db.on_commit(conn, partial(db.unlink_owned, path, info))
        if row["number"] is not None:
            db.event(
                conn,
                row["project_id"],
                row["number"],
                "build",
                "Worker",
                f"{name} 构建 #{row['id']} {reason}",
            )


def build_run(conn, run_id: int, platform: str) -> dict | None:
    row = conn.execute(
        "SELECT r.*, b.origin FROM runs r JOIN build_runs b ON b.run_id=r.id "
        "WHERE r.id=? AND b.platform=?",
        (run_id, platform),
    ).fetchone()
    if row is None:
        return None
    value = dict(row)
    repos = project_repos(conn, value["project_id"])
    commits = json.loads(value["commits"] or "[]")
    value["fix"] = (
        repair.commit_oid(commits[0], repos[0]["name"])
        if len(repos) == 1 and commits
        else ""
    )
    return value


def mark_build_step(run_id: int, step: str) -> None:
    with db.connect(write=True) as conn:
        conn.execute("UPDATE build_runs SET step=? WHERE run_id=?", (step, run_id))


class BuildExecutor:
    """Queue and cancellation protocol. Each platform supplies its own authorization
    and stop operations, and holds its own lock while using this executor."""

    def __init__(self, row_for: Callable, unauthorized: Callable, stop: Callable):
        self._row_for = row_for
        self._unauthorized = unauthorized
        self._stop = stop
        self.signal = threading.Event()
        self.checked = 0.0
        self.run_id = 0
        self.allowed: tuple[str, ...] = ("building",)

    def _claim(self, run_id: int) -> dict | None:
        with db.connect(write=True) as conn:
            row = self._row_for(conn, run_id)
            if row is None or row["result"] != "queued":
                return None
            reason = self._unauthorized(conn, run_id)
            if reason:
                self._stop(conn, row, reason, "Worker")
                return None
            changed = conn.execute(
                "UPDATE runs SET result='building', heartbeat=? WHERE id=? AND result='queued'",
                (int(time.time()), run_id),
            ).rowcount
            return row if changed else None

    def on_signal(self, signum, frame):
        self.signal.set()

    def cancelled(self) -> bool:
        """Check authorization immediately on signal and at least every two seconds."""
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
            return gone or bool(self._unauthorized(conn, self.run_id))

    def _check(self) -> None:
        if self.cancelled():
            raise Cancelled("已取消或授权已撤销")

    def pulse(self) -> None:
        """The heartbeat is informational. Time limits use a monotonic clock."""
        if self.run_id:
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE runs SET heartbeat=? WHERE id=?",
                    (int(time.time()), self.run_id),
                )

    def _finish_failed(
        self,
        run_id: int,
        reason: str,
        *,
        cancelled: bool,
        kind: str,
        event: str,
        detail: str,
    ) -> None:
        """A timeout fails the build. Never overwrite a concurrent stop or replacement."""
        with db.connect(write=True) as conn:
            row = self._row_for(conn, run_id)
            if not row or row["result"] not in self.allowed:
                return
            if cancelled and "时限" not in reason and "超时" not in reason:
                self._stop(conn, row, reason[:300], "Worker")
                return
            conn.execute(
                "UPDATE runs SET result='failed', finished_at=?, error=? WHERE id=?",
                (db.now(), reason[:300], run_id),
            )
            if row["number"] is None:
                return
            pid, number = row["project_id"], row["number"]
            db.event(conn, pid, number, kind, "Worker", detail)
            should_wake = notify.enqueue(conn, event, pid, number, detail=detail)
        if should_wake:
            notify.wake()


def default_deny(repos: list[str] = ()) -> list[Path]:
    """What no build may read: the user directory and the BugPilot roots, wherever they are.

    The roots normally sit inside the user directory; tests move them elsewhere, so each
    is denied on its own as well."""
    worktrees = Path(
        os.environ.get(
            "BUGPILOT_WORKTREES", str(Path.home() / ".bugpilot" / "worktrees")
        )
    ).expanduser()
    return [
        Path.home(),
        db.home(),
        previews_root(),
        worktrees,
        isolation.cache_home(),
        *(Path(path) for path in repos),
    ]


_PEM_MARKER = re.compile(rb"-----(BEGIN|END) [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_PEM = re.compile(
    rb"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----.*?"
    rb"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|\Z)",
    re.S,
)
_PEM_END = re.compile(rb"-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_TOKEN = re.compile(
    rb"\b(?:eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}|gh[pousr]_[A-Za-z0-9]{20,}|"
    rb"github_pat_[A-Za-z0-9_]{20,}|xox[a-z]-[\w-]{10,}|AKIA[A-Z0-9]{16}|AIza[\w-]{25,})"
)
_LOG_LINE_LIMIT = 64 * 1024


def scrub(data: bytes, *private: Path) -> bytes:
    """Keys, tokens and the listed private paths never reach a log or the database."""
    hidden = "[已脱敏]".encode()
    for path in private:
        data = data.replace(str(path).encode(), "[私钥文件]".encode())
    data = data.replace(str(Path.home()).encode(), b"~")
    data = _TOKEN.sub(hidden, _PEM.sub(hidden, data))
    return b"\n".join(
        hidden if runlog.contains_credential(line.decode("utf-8", "replace")) else line
        for line in data.split(b"\n")
    )


class RunLog:
    """A private log that streams untrusted output and scrubs across chunk boundaries.

    Check complete lines so a pipe read cannot split a credential from its label
    or break a PEM header. Discard oversized lines without buffering them forever."""

    def __init__(self, path: Path, *private: Path, limit=LOG_LIMIT):
        self.path = path
        self.private = private
        self.limit = limit
        self.size = 0
        self.truncated = False
        self.diag_size = 0
        self.diag_limit = DIAG_LIMIT
        self.buffer = b""
        self.in_key = False
        self.skip_line = False
        self.lock = threading.Lock()
        private_dir(path.parent)
        self.handle = runlog.open_log_writer(path, append=True)

    def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self.lock:
            if self.handle is None or self.truncated:
                return
            lines = (self.buffer + chunk).split(b"\n")
            self.buffer = lines.pop()
            for line in lines:
                if self.skip_line or len(line) > _LOG_LINE_LIMIT:
                    self._discard_line(line)
                    self.skip_line = False
                else:
                    self._emit(line + b"\n")
                if self.handle is None or self.truncated:
                    return
            if self.skip_line or len(self.buffer) > _LOG_LINE_LIMIT:
                self._discard_line(self.buffer)
                self.skip_line = True
                # Keep enough overlap to recognize a split PEM marker (at most
                # 68 bytes). Never print this suffix, even on close.
                self.buffer = self.buffer[-68:]

    def _track_keys(self, data: bytes) -> None:
        for marker in _PEM_MARKER.finditer(data):
            self.in_key = marker[1] == b"BEGIN"

    def _discard_line(self, data: bytes) -> None:
        if not self.skip_line:
            self._emit("[已省略超长日志行]\n".encode())
        self._track_keys(data)

    def _emit(self, data: bytes) -> None:
        if self.in_key:
            end = _PEM_END.search(data)
            if end is None:
                return
            data = data[end.end() :]
            self.in_key = False
        clean = scrub(data, *self.private)
        self._track_keys(data)
        if self.size + len(clean) >= self.limit:
            # The mark is always last: whatever is still buffered is dropped with the rest.
            # Keep the pinned FD open so `write_diagnostic` can still append a bounded tail
            # without reopening the path.
            clean = clean[: max(self.limit - self.size, 0)] + LOG_TRUNCATED
            self.buffer = b""
            self.truncated = True
        self.size += len(clean)
        os.write(self.handle, clean)

    def write_diagnostic(self, text: str) -> None:
        """Append scrubbed diagnostic lines using an independent 4 KiB budget on the same FD."""
        if not text:
            return
        with self.lock:
            if self.handle is None or self.diag_size >= self.diag_limit:
                return
            if self.buffer and not self.skip_line and not self.truncated:
                tail, self.buffer = self.buffer, b""
                self._emit(tail + b"\n")
            scrubbed = scrub(text.encode("utf-8", "replace"), *self.private).decode(
                "utf-8", "replace"
            )
            safe = "\n".join(runlog.safe_line(line) for line in scrubbed.splitlines())
            payload = (safe + "\n").encode("utf-8", "replace")
            remaining = self.diag_limit - self.diag_size
            if len(payload) > remaining:
                clipped = payload[: max(remaining - 1, 0)].decode("utf-8", "ignore")
                payload = (clipped + "\n").encode("utf-8")[:remaining]
            if not payload:
                return
            try:
                os.write(self.handle, payload)
                self.diag_size += len(payload)
            except OSError:
                pass

    def close(self) -> None:
        with self.lock:
            self._close_locked()

    def _close_locked(self) -> None:
        """Called with the lock held; writes are ignored from here on."""
        if self.handle is None:
            return
        try:
            if self.buffer and not self.skip_line and not self.truncated:
                tail, self.buffer = self.buffer, b""
                self._emit(tail)
        finally:
            if self.handle is not None:
                os.close(self.handle)
                self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _compact_frame_path(filename: str) -> str:
    """Keep only `bugpilot/...` relative paths or stdlib basenames; never host absolute paths."""
    normalized = filename.replace("\\", "/")
    if "/bugpilot/" in normalized:
        return "bugpilot/" + normalized.rsplit("/bugpilot/", 1)[1]
    return Path(filename).name


def format_exception_diagnostic(
    *, stage: str, exc: BaseException, private: tuple[Path, ...] = ()
) -> str:
    """Format a credential-free diagnostic block (stage, type+errno, summary, compact frames)."""
    if isinstance(exc, OSError) and exc.errno is not None:
        code_name = errno.errorcode.get(exc.errno, "UNKNOWN")
        head = f"{type(exc).__name__} (errno={exc.errno} {code_name})"
    else:
        head = type(exc).__name__
    raw_summary = " ".join(str(exc).splitlines()).strip()
    scrubbed = scrub(raw_summary.encode("utf-8", "replace"), *private).decode(
        "utf-8", "replace"
    )
    summary = runlog.safe_line(scrubbed)[:512]
    frames = traceback.extract_tb(exc.__traceback__)[-12:] if exc.__traceback__ else []
    lines = [
        f"\n== 异常诊断 [{stage}] ==",
        f"类型: {head}",
        f"摘要: {summary or '(空)'}",
    ]
    if frames:
        lines.append("栈帧:")
        for frame in frames:
            lines.append(
                f"  at {_compact_frame_path(frame.filename)}:{frame.lineno} in {frame.name}"
            )
    return "\n".join(lines) + "\n"


def log_exception(log, *, stage: str, exc: BaseException) -> str:
    """Write a scrubbed, credential-free exception diagnostic to `log` and return it."""
    private = tuple(getattr(log, "private", ())) if log is not None else ()
    text = format_exception_diagnostic(stage=stage, exc=exc, private=private)
    _emit_diagnostic(log, text)
    return text


def write_stderr_diagnostic(
    *, stage: str, exc: BaseException, private: tuple[Path, ...] = ()
) -> None:
    """Fallback single-line scrubbed diagnostic to stderr when RunLog itself cannot open."""
    if isinstance(exc, OSError) and exc.errno is not None:
        code_name = errno.errorcode.get(exc.errno, "UNKNOWN")
        head = f"{type(exc).__name__} (errno={exc.errno} {code_name})"
    else:
        head = type(exc).__name__
    raw_summary = " ".join(str(exc).splitlines()).strip()
    scrubbed = scrub(raw_summary.encode("utf-8", "replace"), *private).decode(
        "utf-8", "replace"
    )
    summary = runlog.safe_line(scrubbed)[:300]
    try:
        sys.stderr.write(f"[bugpilot-diag] stage={stage} {head}: {summary}\n")
        sys.stderr.flush()
    except OSError:
        pass


def run_logged(
    argv,
    *,
    cwd: Path,
    env: dict,
    profile: str,
    log: RunLog,
    timeout: float,
    cancel: Callable[[], bool],
    pulse: Callable[[], None] | None = None,
    stdin: bytes | None = None,
    on_start: Callable[[int], None] | None = None,
) -> tuple[int, int]:
    """Run one sandboxed command in its own session, streaming its output through `log`.

    The whole process group is killed on timeout or as soon as `cancel()` turns true.
    Returns (exit code, session leader PID) so callers can hunt for escaped leftovers."""
    process = subprocess.Popen(
        [isolation.SANDBOX, "-p", profile, *map(str, argv)],
        cwd=cwd,
        env=env,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        start_new_session=True,
    )
    stream = process.stdout
    assert stream is not None
    succeeded = False
    try:
        if on_start is not None:
            on_start(process.pid)
        # A descendant can inherit either pipe. Keep both nonblocking and owned by
        # this thread so cancellation never waits on a buffered reader or writer.
        pending = memoryview(stdin or b"")
        beat = time.monotonic()
        deadline = beat + timeout
        draining = False
        with selectors.DefaultSelector() as pipes:
            os.set_blocking(stream.fileno(), False)
            pipes.register(stream, selectors.EVENT_READ)
            if process.stdin is not None:
                os.set_blocking(process.stdin.fileno(), False)
                pipes.register(process.stdin, selectors.EVENT_WRITE)
            while process.poll() is None or pipes.get_map():
                if cancel():
                    raise Cancelled("已取消")
                now = time.monotonic()
                if process.returncode is not None and not draining:
                    # Allow only a bounded drain after the leader exits. In
                    # particular a detached writer may never send EOF.
                    draining = True
                    deadline = min(deadline, now + 0.5)
                    if process.stdin is not None and not process.stdin.closed:
                        pipes.unregister(process.stdin)
                        process.stdin.close()
                if pulse and now - beat >= 10:
                    beat = now
                    pulse()
                wait = min(0.5, deadline - time.monotonic())
                if wait <= 0:
                    if draining:
                        raise PreviewError("构建结束后输出管道未关闭")
                    raise Cancelled("超时")
                if not pipes.get_map():
                    try:
                        process.wait(timeout=wait)
                    except subprocess.TimeoutExpired:
                        pass
                    continue
                for key, _ in pipes.select(wait):
                    if key.fileobj is stream:
                        chunk = stream.read(65536)
                        if chunk:
                            log.write(chunk)
                        elif chunk == b"":
                            pipes.unregister(stream)
                    else:
                        try:
                            written = process.stdin.write(pending)
                        except BrokenPipeError:
                            written = 0
                        if written:
                            pending = pending[written:]
                        if not pending or written == 0:
                            pipes.unregister(process.stdin)
                            process.stdin.close()
        if pending and not process.returncode:
            raise PreviewError("构建子进程未接收完整输入")
        succeeded = True
        return process.returncode, process.pid
    finally:
        stream.close()
        if process.stdin is not None:
            process.stdin.close()
        sweep_process_group(
            process,
            term_grace=5.0,
            sweep_grace=3.0,
            require_scan=True,
            log=log,
            suppress_errors=not succeeded,
        )


def read_regular(path: Path | str, limit: int, *, dir_fd: int | None = None) -> bytes:
    """Check the opened file before reading; a concurrent write cannot exceed the bound."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not 0 < info.st_size <= limit
        ):
            raise OSError("文件类型、归属或大小不合规")
        data = handle.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise OSError("文件为空或超出大小上限")
    return data


QR_BYTES = 2 * 1024 * 1024
_QR_SIDE = 2048
_QR_PIXELS = 4_000_000


def qr_png(data: bytes) -> bytes:
    """Re-encode what the code step wrote as a static PNG without metadata.

    Only a real PNG or JPEG of bounded size passes; the format is never assumed."""
    if not 0 < len(data) <= QR_BYTES:
        raise PreviewError("二维码输出缺失或超过大小上限")
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG")) as image:
            if (
                image.width > _QR_SIDE
                or image.height > _QR_SIDE
                or image.width * image.height > _QR_PIXELS
                or getattr(image, "is_animated", False)
                or getattr(image, "n_frames", 1) != 1
            ):
                raise PreviewError("二维码不是尺寸合规的静态图片")
            clean = image.convert("RGB")
            clean.info.clear()
            out = io.BytesIO()
            clean.save(out, format="PNG")
            return out.getvalue()
    except PreviewError:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        ValueError,
        OSError,
        SyntaxError,
    ) as exc:
        raise PreviewError("二维码不是有效的 PNG 或 JPEG 图片") from exc


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def listed_json(raw: str) -> list[str]:
    """Parse a JSON list of strings stored in SQLite; malformed values fall back to []."""
    try:
        value = json.loads(raw or "null")
    except ValueError:
        return []
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    return []


def relative_paths(values: list[str], what: str) -> list[str]:
    """Repository-relative safe POSIX paths without traversal or trailing slashes."""
    normalized: list[str] = []
    for raw in values:
        value = raw.rstrip("/")
        path = PurePosixPath(value)
        if (
            not value
            or raw.endswith("/")
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in raw
            or path.as_posix() != value
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        ):
            raise PreviewError(f"{what}须是仓库内的相对路径：{raw}")
        if value not in normalized:
            normalized.append(value)
    return normalized


def git_ignored(repo: Path, git_home: Path, name: str) -> bool:
    """Whether Git ignores this existing path of the business repository. The path goes in
    on stdin: `check-ignore` takes no pathspecs, so it cannot run under the literal-pathspec
    environment every other Git call uses, and stdin is never parsed for magic."""
    env = repair._git_env(git_home)
    del env["GIT_LITERAL_PATHSPECS"]
    git = [repair._GIT, "-c", "core.fsmonitor=false", "-C", str(repo)]
    try:
        done = subprocess.run(
            [*git, "check-ignore", "--stdin", "-z"],
            input=f"{name}\0".encode(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and done.stdout == f"{name}\0".encode()


def check_restorable(repo: Path, names: list[str]) -> None:
    """At registration: each restored path exists in the repository and is ignored by Git."""
    with tempfile.TemporaryDirectory(prefix="bugpilot-restore-git-") as name:
        git_home = Path(name)
        for item in names:
            if not (repo / item).exists() or not git_ignored(repo, git_home, item):
                raise PreviewError(f"挂回的路径不存在，或没有被 Git 忽略：{item}")


def link_restored(
    source: Path, names: list[str], repo: Path, git_home: Path
) -> list[Path]:
    """Symlink the registered ignored paths of the business repository into the snapshot
    and return where they lead, for the sandbox's read list. Only ignored paths may be
    restored: a tracked file is already in the snapshot."""
    relative_paths(names, "挂回路径")
    targets = []
    for name in names:
        target, link = repo / name, source / name
        if link.exists() or link.is_symlink():
            raise PreviewError(f"挂回的路径与快照里的文件重名：{name}")
        if not target.exists() or not git_ignored(repo, git_home, name):
            raise PreviewError(f"挂回的路径不存在，或没有被 Git 忽略：{name}")
        link.parent.mkdir(parents=True, exist_ok=True)
        resolved = target.resolve()
        os.symlink(resolved, link)
        targets.append(resolved)
    return targets


_AUTO_RESTORE_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "pods",
        "vendor",
        "bower_components",
        ".venv",
        "venv",
        "env",
        ".bundle",
        "__pypackages__",
        "build",
        ".build",
        ".buildlog",
        "dist",
        "out",
        "output",
        "target",
        "unpackage",
        "coverage",
        ".nyc_output",
        "deriveddata",
        "archives",
        "captures",
        ".dart_tool",
        ".fvm",
        ".pub-cache",
        ".pub",
        ".swiftpm",
        ".generated",
        ".android",
        ".ios",
        ".atom",
        ".vagrant",
        "migrate_working_dir",
        "ephemeral",
        ".symlinks",
        "app.framework",
        "flutter.framework",
        "flutter_assets",
        ".gradle",
        ".kotlin",
        ".cxx",
        ".vite",
        ".nuxt",
        ".next",
        ".turbo",
        ".parcel-cache",
        ".angular",
        ".svelte-kit",
        ".expo",
        ".webpack",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".eggs",
        ".idea",
        ".vscode",
        ".fleet",
        ".hbuilderx",
        ".zcode",
        ".cursor",
        ".claude",
        ".codex",
        ".gemini",
        ".agents",
        ".impeccable",
        ".playwright-mcp",
        "xcuserdata",
        ".backup",
        "evidence",
        "prototype",
        "tmp",
        "temp",
        "logs",
    }
)
_AUTO_RESTORE_TRANSIENT_CACHES = frozenset(
    {
        "vite",
        "eslint",
        "prettier",
        "tsbuildinfo",
        "typescript",
        "babel",
        "webpack",
        "jest",
        "vitest",
        "turbo",
        "nx",
    }
)
_AUTO_RESTORE_SKIP_FILES = frozenset(
    {
        "local.properties",
        "gradlew",
        "gradlew.bat",
        "gradle-wrapper.jar",
        "Generated.xcconfig",
        "flutter_export_environment.sh",
        "Flutter.podspec",
        "ServiceDefinitions.json",
        ".last_build_id",
        "app.flx",
        "app.zip",
        ".flutter-plugins",
        ".flutter-plugins-dependencies",
        ".packages",
        ".metadata",
        "GeneratedPluginRegistrant.java",
        "GeneratedPluginRegistrant.kt",
        "GeneratedPluginRegistrant.m",
        "GeneratedPluginRegistrant.h",
        "GeneratedPluginRegistrant.swift",
        "Podfile.lock",
        "pubspec.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        ".history",
        ".sconsign.dblite",
        "dgph",
        ".DS_Store",
        "Thumbs.db",
    }
)
_AUTO_RESTORE_SKIP_EXTS = (
    ".log",
    ".tsbuildinfo",
    ".pyc",
    ".pyo",
    ".pyd",
    ".class",
    ".dex",
    ".apk",
    ".aab",
    ".ap_",
    ".ipa",
    ".hprof",
    ".pid",
    ".sock",
    ".swp",
    ".swo",
    ".tmp",
    ".bak",
    ".orig",
    ".iml",
    ".ipr",
    ".iws",
    ".symbols",
    ".pbxuser",
    ".mode1v3",
    ".mode2v3",
    ".perspectivev3",
    ".moved-aside",
    ".suo",
    ".user",
    ".userosscache",
    ".docstates",
)
_AUTO_RESTORE_MAX_FILE = 64 * 1024 * 1024
_AUTO_RESTORE_MAX_TOTAL = 256 * 1024 * 1024
_AUTO_RESTORE_MAX_COUNT = 500


def _skip_auto_restore_rel(rel: str, *, is_dir: bool, platform: str) -> bool:
    parts = PurePosixPath(rel).parts
    if not parts:
        return True
    low_rel = rel.lower()
    if low_rel.startswith(
        (
            "android/app/debug",
            "android/app/profile",
            "android/app/release",
            "doc/api",
        )
    ) and (
        len(low_rel)
        in (
            len("android/app/debug"),
            len("android/app/profile"),
            len("android/app/release"),
            len("doc/api"),
        )
        or low_rel.startswith(
            (
                "android/app/debug/",
                "android/app/profile/",
                "android/app/release/",
                "doc/api/",
            )
        )
    ):
        return True
    dir_parts = parts if is_dir else parts[:-1]
    for part in dir_parts:
        low = part.lower()
        if (
            low in _AUTO_RESTORE_SKIP_DIRS
            or low.endswith(".egg-info")
            or low.endswith(".dsym")
        ):
            return True
    if (
        len(parts) >= 2
        and parts[0] == ".cache"
        and parts[1].lower() in _AUTO_RESTORE_TRANSIENT_CACHES
    ):
        return True
    if not is_dir:
        name = parts[-1]
        low_name = name.lower()
        if (
            name in _AUTO_RESTORE_SKIP_FILES
            or low_name.endswith(_AUTO_RESTORE_SKIP_EXTS)
            or (low_name.startswith("app.") and low_name.endswith(".map.json"))
            or name.endswith("~")
        ):
            return True
        if (
            platform == "wechat"
            and low_name.endswith(".key")
            and ("private." in low_name or "wx" in low_name)
        ):
            return True
    return False


def auto_link_ignored_inputs(
    source: Path,
    repo: Path,
    git_home: Path,
    *,
    platform: str = "",
) -> tuple[list[Path], list[str]]:
    """Automatically symlink safe Git-ignored local config/signing/asset files read-only.

    Runs only after dependency installation and control-plane verification. Build outputs,
    package-manager caches, framework generated files (`local.properties`, `Generated.xcconfig`,
    `Pods`, `.dart_tool`, `build`, `dist`, `node_modules`) and symlinks are skipped, while
    parent directories inside `source` remain real writable directories so builds can freely
    create sibling output files alongside read-only linked configs.
    """
    try:
        repo_resolved = repo.resolve(strict=True)
    except OSError:
        return [], []

    env = repair._git_env(git_home)
    del env["GIT_LITERAL_PATHSPECS"]
    try:
        proc = subprocess.run(
            [
                repair._GIT,
                "-c",
                "core.fsmonitor=false",
                "-C",
                str(repo_resolved),
                "status",
                "--ignored",
                "--porcelain=v1",
                "-z",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return [], []
    if proc.returncode != 0:
        return [], []

    pending_files: list[tuple[str, Path, Path, str]] = []
    total_bytes = 0

    for item in proc.stdout.decode("utf-8", "replace").split("\0"):
        if not item.startswith("!! "):
            continue
        rel = item[3:].rstrip("/")
        if not rel:
            continue
        try:
            rel_norm = relative_paths([rel], "自动关联路径")[0]
        except PreviewError:
            continue
        candidate = repo_resolved / rel_norm
        try:
            if candidate.is_symlink():
                continue
            st = candidate.lstat()
        except OSError:
            continue

        if stat.S_ISREG(st.st_mode):
            if _skip_auto_restore_rel(rel_norm, is_dir=False, platform=platform):
                continue
            if st.st_size > _AUTO_RESTORE_MAX_FILE:
                continue
            try:
                resolved_file = candidate.resolve(strict=True)
            except OSError:
                continue
            if not resolved_file.is_relative_to(repo_resolved):
                continue
            if (
                len(pending_files) + 1 > _AUTO_RESTORE_MAX_COUNT
                or total_bytes + st.st_size > _AUTO_RESTORE_MAX_TOTAL
            ):
                break
            total_bytes += st.st_size
            pending_files.append((rel_norm, resolved_file, resolved_file, rel_norm))
        elif stat.S_ISDIR(st.st_mode):
            if _skip_auto_restore_rel(rel_norm, is_dir=True, platform=platform):
                continue
            try:
                resolved_dir = candidate.resolve(strict=True)
            except OSError:
                continue
            if not resolved_dir.is_relative_to(repo_resolved):
                continue
            dir_files: list[tuple[str, Path, Path, str]] = []
            dir_bytes = 0
            overflow = False
            for root_dir, dirs, fnames in os.walk(resolved_dir, followlinks=False):
                rel_dir = Path(root_dir).relative_to(repo_resolved)
                if len(rel_dir.parts) > 7:
                    dirs[:] = []
                    continue
                kept_dirs: list[str] = []
                for dname in sorted(dirs):
                    sub_path = Path(root_dir) / dname
                    sub_rel = (rel_dir / dname).as_posix()
                    if not sub_path.is_symlink() and not _skip_auto_restore_rel(
                        sub_rel, is_dir=True, platform=platform
                    ):
                        kept_dirs.append(dname)
                dirs[:] = kept_dirs
                for fname in sorted(fnames):
                    fpath = Path(root_dir) / fname
                    frel = (rel_dir / fname).as_posix()
                    if fpath.is_symlink() or _skip_auto_restore_rel(
                        frel, is_dir=False, platform=platform
                    ):
                        continue
                    try:
                        fst = fpath.lstat()
                        if (
                            not stat.S_ISREG(fst.st_mode)
                            or fst.st_size > _AUTO_RESTORE_MAX_FILE
                        ):
                            continue
                        fresolved = fpath.resolve(strict=True)
                    except OSError:
                        continue
                    if not fresolved.is_relative_to(repo_resolved):
                        continue
                    if (
                        len(pending_files) + len(dir_files) + 1
                        > _AUTO_RESTORE_MAX_COUNT
                        or total_bytes + dir_bytes + fst.st_size
                        > _AUTO_RESTORE_MAX_TOTAL
                    ):
                        overflow = True
                        break
                    dir_bytes += fst.st_size
                    top_label = (
                        "/".join(PurePosixPath(frel).parts[:2])
                        if rel_norm in (".cache", ".secrets")
                        and len(PurePosixPath(frel).parts) >= 2
                        else rel_norm
                    )
                    # Seatbelt read scope is granted per approved regular file (never the
                    # whole directory), so skipped siblings inside an ignored directory
                    # remain unreadable even by absolute path.
                    dir_files.append((frel, fresolved, fresolved, top_label))
                if overflow:
                    break
            if not overflow and dir_files:
                total_bytes += dir_bytes
                pending_files.extend(dir_files)

    read_scopes: list[Path] = []
    seen_scopes: set[Path] = set()
    labels: list[str] = []
    seen_labels: set[str] = set()
    for frel, fresolved, scope, label in pending_files:
        dest = source / frel
        if dest.exists() or dest.is_symlink():
            continue
        # Ensure no ancestor inside `source` is already a directory symlink from explicit `--restore`.
        cur = dest.parent
        under_symlink = False
        while cur != source and cur.is_relative_to(source):
            if cur.is_symlink():
                under_symlink = True
                break
            cur = cur.parent
        if under_symlink:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(fresolved, dest)
        if scope not in seen_scopes:
            seen_scopes.add(scope)
            read_scopes.append(scope)
        if label not in seen_labels:
            seen_labels.add(label)
            labels.append(label)
    return read_scopes, labels


def changed_files(repo: Path, fix: str) -> list[str] | None:
    """Changed POSIX paths relative to the repair’s baseline (first parent), read-only; None on Git failure."""
    with tempfile.TemporaryDirectory(prefix="bugpilot-watch-git-") as name:
        git_home = Path(name)
        env = repair._git_env(git_home)
        git = [repair._GIT, "-c", "core.fsmonitor=false", "-C", str(repo)]
        try:
            done = subprocess.run(
                [
                    *git,
                    "diff-tree",
                    "--no-commit-id",
                    "--name-only",
                    "-r",
                    "-z",
                    f"{fix}^",
                    fix,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        return [
            item for item in done.stdout.decode("utf-8", "replace").split("\0") if item
        ]


def matches_watch(changed: list[str], prefixes: list[str]) -> bool:
    """Whether any changed path hits a registered watch prefix (exact file or directory subtree)."""
    if not prefixes:
        return True
    for path in changed:
        for prefix in prefixes:
            if path == prefix or path.startswith(prefix + "/"):
                return True
    return False


def watch_missed(repo: Path, fix: str, watch: list[str]) -> bool:
    """An unavailable diff never suppresses an otherwise eligible automatic preview."""
    changed = changed_files(repo, fix) if watch else None
    return changed is not None and not matches_watch(changed, watch)


def repair_watch_missed(conn, pid: str, number: int, watch: list[str]) -> bool:
    """Only a current single-repository repair can be skipped for a watch miss.

    The caller still runs its own enqueue checks in every other case.
    """
    if not watch:
        return False
    repos = project_repos(conn, pid)
    if len(repos) != 1:
        return False
    bug = conn.execute(
        "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()
    if not bug or bug["status"] != "modified":
        return False
    run = latest_repair(conn, pid, number)
    fix = repair_fix(run, repos[0]["name"])
    if not fix or not run["branch"].startswith("bugpilot/"):
        return False
    return watch_missed(Path(repos[0]["path"]), fix, watch)


def _unquote_yaml_scalar(raw: str) -> str:
    text = raw.split(" #", 1)[0].strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def check_pubspec_lock(source: Path) -> None:
    """Validate Flutter/Dart `pubspec.lock` for isolated preview builds.

    Requires `pubspec.lock` to exist and permits only `sdk`, safe in-repository relative
    `path` packages, and allowlisted public HTTPS `hosted` registries carrying a 64-hex
    SHA-256 content digest. Git and private hosted dependencies are refused.
    """
    manifest = source / "pubspec.yaml"
    lockfile = source / "pubspec.lock"
    if not manifest.is_file() or manifest.is_symlink():
        raise PreviewError("快照缺少有效的 pubspec.yaml")
    if not lockfile.is_file() or lockfile.is_symlink():
        raise PreviewError("缺少 pubspec.lock：Flutter 隔离构建需要锁文件")
    try:
        raw = read_regular(lockfile, 4 * 1024 * 1024).decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise PreviewError("无法读取有效的 pubspec.lock") from exc

    packages: dict[str, dict[str, str]] = {}
    in_packages = False
    current_pkg: str | None = None
    in_desc = False
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_packages = stripped == "packages:"
            current_pkg = None
            in_desc = False
            continue
        if not in_packages:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_pkg = _unquote_yaml_scalar(stripped[:-1])
            packages[current_pkg] = {}
            in_desc = False
            continue
        if current_pkg is None:
            continue
        if indent == 4:
            if stripped == "description:":
                in_desc = True
                continue
            in_desc = False
            if ":" in stripped:
                key, val = stripped.split(":", 1)
                packages[current_pkg][key.strip()] = _unquote_yaml_scalar(val)
        elif indent == 6 and in_desc and ":" in stripped:
            key, val = stripped.split(":", 1)
            packages[current_pkg][f"desc.{key.strip()}"] = _unquote_yaml_scalar(val)

    if not packages:
        raise PreviewError("pubspec.lock 未包含任何已解析的依赖条目")

    source_resolved = source.resolve()
    for name, fields in packages.items():
        pkg_source = fields.get("source", "")
        if pkg_source == "sdk":
            continue
        if pkg_source == "path":
            rel_raw = fields.get("desc.path", "")
            rel = PurePosixPath(rel_raw)
            if not rel_raw or rel.is_absolute() or ".." in rel.parts or "\\" in rel_raw:
                raise PreviewError(f"不支持越界或绝对路径依赖：{name}")
            target = source.joinpath(*rel.parts)
            if (
                target.is_symlink()
                or not target.is_dir()
                or not target.resolve().is_relative_to(source_resolved)
            ):
                raise PreviewError(f"本地路径依赖无效或越界：{name}")
            continue
        if pkg_source == "hosted":
            url = fields.get("desc.url", "").rstrip("/")
            sha = fields.get("desc.sha256", "")
            if url not in host.TRUSTED_PUB_HOSTED_URLS:
                raise PreviewError(f"依赖 {name} 不来自受支持的公共 HTTPS Pub 包源")
            if not _HEX_SHA256.fullmatch(sha):
                raise PreviewError(f"依赖 {name} 缺少有效的 SHA-256 完整性摘要")
            continue
        raise PreviewError(f"不支持 {pkg_source or '未知'} 类型依赖：{name}")


def flutter_sdk_lock_literals(sdk_root: Path) -> list[Path]:
    """Exact literal lock/stamp files inside `sdk_root/bin/cache` that Flutter CLI touches."""
    resolved = sdk_root.resolve()
    cache = resolved / "bin" / "cache"
    return [
        cache / name
        for name in ("engine.stamp", "engine.realm", "lockfile")
        if not (cache / name).is_symlink()
    ]


def flutter_needs_l10n(source: Path) -> bool:
    """Whether the Flutter project uses synthetic gen-l10n generation."""
    if not (source / "l10n.yaml").is_file() or (source / "l10n.yaml").is_symlink():
        return False
    try:
        manifest = read_regular(source / "pubspec.yaml", 2 * 1024 * 1024).decode(
            "utf-8-sig"
        )
    except (OSError, UnicodeDecodeError):
        return False
    return bool(re.search(r"^\s+generate:\s*true\s*(?:#.*)?$", manifest, re.MULTILINE))


def resolve_flutter_toolchain(
    source: Path,
    *,
    fallback_version: str = "",
) -> tuple[Path, Path, str, Path | None, list[Path], Path | None]:
    """Resolve `(flutter_bin, sdk_root, version, fvm_bin_dir, fvm_read_scopes, fvm_cache_root)`."""
    from .. import inspect_env

    plan = detect._Plan(source)
    manifest = plan.read("pubspec.yaml") or ""
    pins = []
    for rel_file, key in (
        (".fvmrc", "flutter"),
        (".fvm/fvm_config.json", "flutterSdkVersion"),
    ):
        if plan.file(rel_file):
            cfg = plan.parse(rel_file, json.loads)
            if key in cfg:
                val = cfg[key]
                pins.append((rel_file, val if isinstance(val, str) else ""))
    if not pins and fallback_version.strip():
        pins.append(("托管工具链兜底 flutter", fallback_version.strip()))
    tests = detect._pins(plan, pins)
    dart_tests: list = []
    env_block = re.search(
        r"^environment:\s*(\n(?:[ \t]+[^\n]*\n?)*)", manifest, re.MULTILINE
    )
    if env_block:
        for label, dest in (("sdk", dart_tests), ("flutter", tests)):
            match = re.search(rf"^\s+{label}:\s*(.+)$", env_block[1], re.MULTILINE)
            if match:
                detect._range(
                    plan,
                    dest,
                    f"pubspec.yaml environment.{label}",
                    match[1].split(" #", 1)[0].strip().strip("'\""),
                )
    if plan.blockers:
        raise PreviewError("；".join(plan.blockers))
    installed = detect.installed_flutter(plan, dart_tests)
    selected: tuple[tuple[int, int, int], Path, Path] | None = None
    for ver, exe, sdk_scope in installed:
        if plan.tool(exe, sdk_scope) and all(check(ver) for check in tests):
            selected = (ver, exe, sdk_scope.resolve())
            break
    if selected is None:
        raise PreviewError(
            "未找到满足仓库声明的本机 Flutter SDK（支持 FVM、mise/asdf、Homebrew 或独立安装）"
        )

    ver_tuple, flutter_exe, sdk_root = selected
    ver_text = f"{ver_tuple[0]}.{ver_tuple[1]}.{ver_tuple[2]}"
    home = Path.home().resolve()
    fvm_cache = host.fvm_cache_root(home)
    fvm_bin_dir: Path | None = None
    fvm_reads: list[Path] = []
    fvm_path_str = inspect_env._which_trusted("fvm", home)
    if fvm_path_str:
        fvm_path = Path(fvm_path_str)
        fvm_bin_dir = fvm_path.parent
        fvm_reads.append(fvm_bin_dir)
        try:
            resolved_fvm = fvm_path.resolve(strict=True)
            fvm_reads.append(resolved_fvm.parent)
            brew_scope = detect._brew_scope(resolved_fvm, "fvm")
            if brew_scope is not None:
                fvm_reads.append(brew_scope)
            elif resolved_fvm.is_relative_to(home / ".pub-cache"):
                fvm_reads.append(home / ".pub-cache")
        except (OSError, RuntimeError):
            pass
    # Flutter's `PubDependencies.isUpToDate()` checks every `rootUri/pubspec.yaml` recorded in
    # `$FLUTTER_ROOT/packages/flutter_tools/.dart_tool/package_config.json` (typically under
    # `~/.pub-cache/hosted`). Expose only package subdirectories read-only (never `credentials.json`)
    # so `flutter` does not attempt to re-solve and write `$FLUTTER_ROOT/packages/flutter_tools/pubspec.lock`.
    host_pub_cache = home / ".pub-cache"
    if host_pub_cache.is_dir() and not host_pub_cache.is_symlink():
        for sub in ("hosted", "hosted-hashes", "bin", "global_packages", "git"):
            candidate = host_pub_cache / sub
            if candidate.is_dir() and not candidate.is_symlink():
                fvm_reads.append(candidate.resolve())
    shared_pub_hosted = isolation.cache_home() / "pub" / "hosted"
    if shared_pub_hosted.is_dir() and not shared_pub_hosted.is_symlink():
        fvm_reads.append(shared_pub_hosted.resolve())
    return flutter_exe, sdk_root, ver_text, fvm_bin_dir, fvm_reads, fvm_cache


def stage_flutter_sdk_mirror(
    sdk_root: Path, version: str, dest_fvm_root: Path
) -> tuple[Path, Path]:
    """Create a per-run writable FVM/Flutter SDK overlay inside `dest_fvm_root`.

    Flutter 3.16+ Android builds use `includeBuild("$flutterSdkPath/packages/flutter_tools/gradle")`,
    which makes Gradle write `.gradle/`, `.kotlin/`, and `build/` inside `packages/flutter_tools/gradle`.
    Copying only the small `bin/` wrapper scripts and `packages/flutter_tools/gradle` sources while
    symlinking `bin/cache` and all other SDK directories keeps the host's `~/fvm` 100% read-only.
    """
    resolved_sdk = sdk_root.resolve()
    sdk_mirror = dest_fvm_root / "versions" / version
    private_dir(dest_fvm_root)
    private_dir(dest_fvm_root / "versions")
    private_dir(sdk_mirror)

    for entry in resolved_sdk.iterdir():
        if entry.name in ("bin", "packages"):
            continue
        os.symlink(entry, sdk_mirror / entry.name)

    bin_mirror = sdk_mirror / "bin"
    private_dir(bin_mirror)
    for entry in (resolved_sdk / "bin").iterdir():
        if entry.name == "cache":
            os.symlink(entry, bin_mirror / "cache")
        elif entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, bin_mirror / entry.name, symlinks=True)
        elif entry.is_file() and not entry.is_symlink():
            shutil.copy2(entry, bin_mirror / entry.name)
        else:
            os.symlink(entry, bin_mirror / entry.name)

    pkgs_mirror = sdk_mirror / "packages"
    private_dir(pkgs_mirror)
    for pkg in (resolved_sdk / "packages").iterdir():
        if pkg.name != "flutter_tools":
            os.symlink(pkg, pkgs_mirror / pkg.name)
            continue
        ft_mirror = pkgs_mirror / "flutter_tools"
        private_dir(ft_mirror)
        for ft_entry in pkg.iterdir():
            if ft_entry.name != "gradle" or not ft_entry.is_dir():
                os.symlink(ft_entry, ft_mirror / ft_entry.name)
                continue
            shutil.copytree(
                ft_entry,
                ft_mirror / "gradle",
                symlinks=True,
                ignore=shutil.ignore_patterns(".gradle", ".kotlin", "build"),
            )

    return bin_mirror / "flutter", sdk_mirror


def is_version_only_manifest_commit(
    repo_source: Path,
    git_home: Path,
    base_rev: str,
    fix_rev: str,
    rel_path: str,
) -> bool:
    """Whether `rel_path` changed only its top-level SemVer `version` between `base_rev` and `fix_rev`."""
    name = PurePosixPath(rel_path).name
    if name == "package.json":
        checker = repair.is_version_only_package_json
    elif name in ("pubspec.yaml", "pubspec.yml"):
        checker = repair.is_version_only_pubspec
    else:
        return False
    try:
        raw = repair._git(
            repo_source,
            git_home,
            "diff-tree",
            "--no-commit-id",
            "--raw",
            "--no-renames",
            "-r",
            "-z",
            base_rev,
            fix_rev,
            "--",
            rel_path,
        )
    except repair.RepairError:
        return False
    parts = raw.split(b"\0")
    if len(parts) < 2 or not parts[0].startswith(b":"):
        return False
    meta = parts[0][1:].decode("utf-8", "replace").split()
    if len(meta) < 5:
        return False
    old_mode, new_mode, old_oid, new_oid, status = meta[:5]
    if (
        status != "M"
        or old_mode not in ("100644", "100755")
        or new_mode != old_mode
        or not repair._OID.fullmatch(old_oid)
        or not repair._OID.fullmatch(new_oid)
    ):
        return False
    try:
        old_size = int(
            repair._git(repo_source, git_home, "cat-file", "-s", old_oid)
            .decode()
            .strip()
        )
        new_size = int(
            repair._git(repo_source, git_home, "cat-file", "-s", new_oid)
            .decode()
            .strip()
        )
        if old_size > repair._MAX_MANIFEST_DIFF or new_size > repair._MAX_MANIFEST_DIFF:
            return False
        old_bytes = repair._git(repo_source, git_home, "cat-file", "blob", old_oid)
        new_bytes = repair._git(repo_source, git_home, "cat-file", "blob", new_oid)
    except (repair.RepairError, ValueError):
        return False
    return checker(old_bytes, new_bytes)


def clone_tree_if_missing(src: Path, dest: Path) -> bool:
    """Atomically copy-on-write clone a trusted host cache directory into `dest` if absent.

    Only plain directories owned by the current user (never symlinks) are cloned, using
    macOS APFS `cp -cR` so reusing an already-warmed local cache takes negligible time and
    zero extra disk space. Failures return False so callers seamlessly fall back to network.
    """
    if dest.exists() or dest.is_symlink():
        return False
    try:
        if src.is_symlink() or not src.is_dir():
            return False
        st = src.lstat()
        if st.st_uid != os.getuid():
            return False
        resolved_src = src.resolve(strict=True)
    except OSError:
        return False
    private_dir(dest.parent)
    temp = dest.parent / f".{dest.name}.{secrets.token_hex(4)}.tmp"
    try:
        proc = subprocess.run(
            ["/bin/cp", "-cR", str(resolved_src), str(temp)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0 or not temp.is_dir():
            shutil.rmtree(temp, ignore_errors=True)
            return False
        os.replace(temp, dest)
        return True
    except (OSError, subprocess.SubprocessError):
        shutil.rmtree(temp, ignore_errors=True)
        return False


def _parse_pubspec_lock_hosted(source: Path) -> list[tuple[str, str, str, str]]:
    """Return validated `(name, version, url, sha256)` entries for hosted packages in `pubspec.lock`."""
    lockfile = source / "pubspec.lock"
    try:
        raw = read_regular(lockfile, 4 * 1024 * 1024).decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    packages: dict[str, dict[str, str]] = {}
    in_packages = False
    current_pkg: str | None = None
    in_desc = False
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_packages = stripped == "packages:"
            current_pkg = None
            in_desc = False
            continue
        if not in_packages:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_pkg = _unquote_yaml_scalar(stripped[:-1])
            packages[current_pkg] = {}
            in_desc = False
            continue
        if current_pkg is None:
            continue
        if indent == 4:
            if stripped == "description:":
                in_desc = True
                continue
            in_desc = False
            if ":" in stripped:
                key, val = stripped.split(":", 1)
                packages[current_pkg][key.strip()] = _unquote_yaml_scalar(val)
        elif indent == 6 and in_desc and ":" in stripped:
            key, val = stripped.split(":", 1)
            packages[current_pkg][f"desc.{key.strip()}"] = _unquote_yaml_scalar(val)
    result: list[tuple[str, str, str, str]] = []
    for name, fields in packages.items():
        if fields.get("source") != "hosted":
            continue
        pkg_name = fields.get("desc.name") or name
        version = fields.get("version", "")
        url = fields.get("desc.url", "").rstrip("/")
        sha = fields.get("desc.sha256", "").lower()
        if (
            url in host.TRUSTED_PUB_HOSTED_URLS
            and _HEX_SHA256.fullmatch(sha)
            and _SAFE_CACHE_TOKEN.fullmatch(pkg_name)
            and _SAFE_CACHE_TOKEN.fullmatch(version)
            and ".." not in pkg_name
            and ".." not in version
        ):
            result.append((pkg_name, version, url, sha))
    return result


def seed_pub_cache_from_host(
    source: Path,
    pub_cache: Path,
    *,
    pub_url: str | None = None,
    host_pub_cache: Path | None = None,
) -> int:
    """Reuse already-cached Dart/Flutter packages from `~/.pub-cache/hosted` via APFS clone.

    Only reads `hosted/<trusted-host>/<pkg>-<ver>` and `hosted-hashes/<trusted-host>/<pkg>-<ver>.sha256`
    (never `credentials.json`), verifying the SHA-256 digest against `pubspec.lock` before cloning.
    Packages missing from the host cache are left for `flutter pub get` to download normally.
    """
    base = (host_pub_cache or (Path.home() / ".pub-cache")).expanduser()
    try:
        if base.is_symlink() or not base.is_dir():
            return 0
        if base.lstat().st_uid != os.getuid():
            return 0
        host_hosted = base / "hosted"
        host_hashes = base / "hosted-hashes"
        if host_hosted.is_symlink() or not host_hosted.is_dir():
            return 0
        if host_hashes.is_symlink() or not host_hashes.is_dir():
            return 0
    except OSError:
        return 0

    active_url = (pub_url or host.resolve_pub_urls()[0]).rstrip("/")
    target_host = urlparse(active_url).netloc
    if not target_host or not _SAFE_CACHE_TOKEN.fullmatch(target_host):
        return 0

    trusted_hosts = [
        netloc
        for url in (active_url, *sorted(host.TRUSTED_PUB_HOSTED_URLS))
        if (netloc := urlparse(url).netloc) and _SAFE_CACHE_TOKEN.fullmatch(netloc)
    ]
    trusted_hosts = list(dict.fromkeys(trusted_hosts))

    seeded = 0
    for pkg_name, version, lock_url, expected_sha in _parse_pubspec_lock_hosted(source):
        folder_name = f"{pkg_name}-{version}"
        dest_dir = pub_cache / "hosted" / target_host / folder_name
        dest_hash = pub_cache / "hosted-hashes" / target_host / f"{folder_name}.sha256"
        if dest_dir.exists() or dest_dir.is_symlink():
            continue
        lock_host = urlparse(lock_url).netloc
        search_hosts = list(
            dict.fromkeys(
                [h for h in (lock_host, *trusted_hosts) if h in trusted_hosts]
            )
        )
        for cand_host in search_hosts:
            src_dir = host_hosted / cand_host / folder_name
            src_hash = host_hashes / cand_host / f"{folder_name}.sha256"
            try:
                if (
                    src_dir.is_symlink()
                    or not src_dir.is_dir()
                    or src_hash.is_symlink()
                    or not src_hash.is_file()
                ):
                    continue
                actual_sha = (
                    read_regular(src_hash, 128)
                    .decode("ascii", "ignore")
                    .strip()
                    .lower()
                )
            except OSError:
                continue
            if actual_sha != expected_sha:
                continue
            if clone_tree_if_missing(src_dir, dest_dir):
                private_dir(dest_hash.parent)
                try:
                    dest_hash.write_text(expected_sha, encoding="ascii")
                    dest_hash.chmod(0o600)
                except OSError:
                    pass
                seeded += 1
                break
    return seeded


_WRAPPER_DIST_RE = re.compile(r"^\s*distributionUrl\s*=\s*(.+)$", re.MULTILINE)
_SAFE_DIST_NAME = re.compile(r"[A-Za-z0-9._-]+\Z")
_NM_SNAPSHOT_SCOPE_RE = re.compile(r"[A-Za-z0-9._-]{1,96}\Z")


def verify_tree_symlinks_contained(tree: Path, boundary: Path) -> bool:
    """Verify `tree` is a current-user directory and every internal symlink resolves inside `boundary`."""
    try:
        boundary_real = boundary.resolve(strict=True)
        if tree.is_symlink() or not tree.is_dir():
            return False
        st_root = tree.lstat()
        if st_root.st_uid != os.getuid():
            return False
        tree_real = tree.resolve(strict=True)
        if not tree_real.is_relative_to(boundary_real):
            return False
    except (OSError, RuntimeError):
        return False

    uid = os.getuid()
    stack = [tree_real]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    st = entry.stat(follow_symlinks=False)
                    if st.st_uid != uid:
                        return False
                    if stat.S_ISLNK(st.st_mode):
                        link_path = Path(entry.path)
                        raw_target = os.readlink(link_path)
                        candidate = (
                            Path(raw_target)
                            if os.path.isabs(raw_target)
                            else (link_path.parent / raw_target)
                        )
                        resolved = candidate.resolve(strict=False)
                        if not resolved.is_relative_to(boundary_real):
                            return False
                    elif stat.S_ISDIR(st.st_mode):
                        stack.append(Path(entry.path))
                    elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                        # Reject devices/FIFOs/hard-linked files inside cloned dependency trees.
                        return False
        except (OSError, RuntimeError):
            return False
    return True


def _has_nested_workspace_node_modules(source_root: Path, primary_nm: Path) -> bool:
    """Return True if another `node_modules` directory exists outside `primary_nm` under `source_root`."""
    try:
        root_real = source_root.resolve(strict=True)
        primary_real = primary_nm.resolve(strict=True)
    except (OSError, RuntimeError):
        return True
    stack = [root_real]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    child = Path(entry.path)
                    if child == primary_real or entry.name == ".git":
                        continue
                    if entry.name == "node_modules":
                        return True
                    stack.append(child)
        except OSError:
            return True
    return False


def npm_command(
    node: Path, npm: Path, source: Path, install_root: Path
) -> tuple[list[Path | str], str]:
    """Pin independent subprojects to their checked lock, including the snapshot key."""
    if install_root == source:
        return [node, npm], "."
    # npm otherwise searches parent workspaces even with cwd set to the child.
    relative = install_root.relative_to(source).as_posix()
    return [node, npm, "--prefix", str(install_root)], f"--prefix={relative}"


def node_modules_snapshot_key(
    node_version: str,
    control_hashes: dict[str, str],
    *,
    extra: str = "",
) -> str:
    """Deterministic SHA-256 key over runtime ABI and all lockfile/manifest control hashes."""
    machine = getattr(os.uname(), "machine", "") if hasattr(os, "uname") else ""
    payload = {
        "platform": sys.platform,
        "machine": machine,
        "node": node_version.strip(),
        "extra": extra,
        "controls": sorted(control_hashes.items()),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def restore_node_modules_snapshot(
    scope: str,
    key: str,
    dest_nm: Path,
    boundary: Path,
) -> bool:
    """APFS copy-on-write restore a sandbox-verified `node_modules` snapshot if matching `key` exists."""
    if (
        not _NM_SNAPSHOT_SCOPE_RE.fullmatch(scope)
        or not _HEX_SHA256.fullmatch(key)
        or dest_nm.exists()
        or dest_nm.is_symlink()
    ):
        return False
    entry_dir = isolation.cache_home() / "nm-snapshots" / scope / key.lower()
    snap_nm = entry_dir / "node_modules"
    try:
        if (
            entry_dir.is_symlink()
            or snap_nm.is_symlink()
            or not (snap_nm / ".package-lock.json").is_file()
        ):
            return False
    except OSError:
        return False
    if not clone_tree_if_missing(snap_nm, dest_nm):
        return False
    if not verify_tree_symlinks_contained(dest_nm, boundary):
        shutil.rmtree(dest_nm, ignore_errors=True)
        return False
    try:
        os.utime(entry_dir, None)
    except OSError:
        pass
    return True


def save_node_modules_snapshot(
    scope: str,
    key: str,
    src_nm: Path,
    source_root: Path,
    *,
    max_entries: int = 2,
) -> bool:
    """Persist a verified sandbox-installed `node_modules` tree via APFS clone and prune old keys."""
    if not _NM_SNAPSHOT_SCOPE_RE.fullmatch(scope) or not _HEX_SHA256.fullmatch(key):
        return False
    key_low = key.lower()
    try:
        if (
            src_nm.is_symlink()
            or not src_nm.is_dir()
            or not (src_nm / ".package-lock.json").is_file()
        ):
            return False
    except OSError:
        return False
    if _has_nested_workspace_node_modules(source_root, src_nm):
        return False
    if not verify_tree_symlinks_contained(src_nm, source_root):
        return False

    scope_dir = isolation.cache_home() / "nm-snapshots" / scope
    entry_dir = scope_dir / key_low
    snap_nm = entry_dir / "node_modules"
    try:
        private_dir(isolation.cache_home() / "nm-snapshots")
        private_dir(scope_dir)
        if snap_nm.is_dir() and not snap_nm.is_symlink():
            os.utime(entry_dir, None)
            return True
        private_dir(entry_dir)
        ok = clone_tree_if_missing(src_nm, snap_nm)
        if not ok:
            shutil.rmtree(entry_dir, ignore_errors=True)
            return False
        os.utime(entry_dir, None)
    except (PreviewError, OSError):
        return False

    # Prune older lockfile snapshots beyond `max_entries` (LRU by mtime).
    try:
        siblings: list[tuple[float, Path]] = []
        for child in scope_dir.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            siblings.append((child.lstat().st_mtime, child))
        siblings.sort(key=lambda item: item[0], reverse=True)
        for _, stale in siblings[max(1, max_entries) :]:
            if stale.name != key_low:
                shutil.rmtree(stale, ignore_errors=True)
    except OSError:
        pass
    return True


def host_gradle_ro_cache(
    host_gradle: Path | None = None,
) -> tuple[Path, Path] | None:
    """Return `(caches_dir, modules_2_dir)` of the host `~/.gradle` if safe to mount read-only."""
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


def _gradle_wrapper_dist_names(source: Path) -> list[str]:
    """Extract safe Gradle wrapper distribution names (e.g. `gradle-8.14.4-all`) from `source`."""
    candidates = [
        source / "gradle/wrapper/gradle-wrapper.properties",
        source / "android/gradle/wrapper/gradle-wrapper.properties",
    ]
    try:
        for sub in sorted(source.iterdir()):
            if (
                not sub.is_symlink()
                and sub.is_dir()
                and sub.name not in (".git", "node_modules")
            ):
                extra = sub / "gradle/wrapper/gradle-wrapper.properties"
                if extra not in candidates:
                    candidates.append(extra)
    except OSError:
        pass

    names: list[str] = []
    for prop_file in candidates:
        if not prop_file.is_file() or prop_file.is_symlink():
            continue
        try:
            text = read_regular(prop_file, 64 * 1024).decode("utf-8", "ignore")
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


def seed_gradle_wrapper_from_host(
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
    for dist_name in _gradle_wrapper_dist_names(source):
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
            if clone_tree_if_missing(hash_dir, dest_hash):
                seeded.append(dist_name)
                break
    return seeded
