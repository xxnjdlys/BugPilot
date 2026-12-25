"""Safety helpers shared by isolated preview recipes: managed directories, path checks,
streaming snapshots, Seatbelt profiles, a scrubbing log and identity-checked process control.

Like `isolation.py` everything here is best effort: it narrows what an untrusted build can
see and reach, and is not a hard boundary."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unicodedata

from PIL import Image, UnidentifiedImageError

from .. import db, isolation, repair


MARKER = ".bugpilot-preview"
# The hidden subcommand that runs the WeChat executor; its name is part of the identity check.
WORKER = "wechat-worker"
LOG_LIMIT = 8 * 1024 * 1024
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


def private_dir(path: Path, mode=0o700) -> None:
    path.mkdir(mode=mode, parents=True, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.getuid():
        raise PreviewError(f"预览路径必须归当前用户所有且不能是符号链接：{path}")
    path.chmod(mode)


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
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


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


def kill_group(process: subprocess.Popen, grace=5) -> None:
    """End a process and everything it started; each build step runs in its own session."""
    for signum, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, grace)):
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signum)
        except (OSError, ProcessLookupError):
            try:
                process.kill()
            except OSError:
                pass
            return
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue


def _ps() -> list[tuple[int, int, bytes]]:
    """(pid, uid, command line) of every process; a listing that cannot be read is empty."""
    try:
        listing = subprocess.run(
            ["/bin/ps", "-axo", "pid=,uid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            timeout=5,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in listing.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[1].isdigit():
            found.append((int(parts[0]), int(parts[1]), parts[2].encode()))
    return found


def leftovers(run: Path) -> list[int]:
    """Processes of this user whose command line still names the run directory."""
    return _related(str(run).encode())


def session_members(leader: int) -> list[int]:
    """Processes still in the session, or the process group, that a sandboxed step started
    (its PID leads both). Checked through getpgid/getsid: `ps -o sess` prints 0 on current
    macOS. A process that called setsid is out of reach, by design."""
    found = []
    for pid, uid, _ in _ps():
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
        for pid, uid, command in _ps()
        if uid == os.getuid() and pid != os.getpid() and needle in command
    ]


def end_processes(pids: list[int], grace=5) -> list[int]:
    """Terminate then kill; returns the PIDs that are still alive afterwards."""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        for pid in pids:
            try:
                os.kill(pid, signum)
            except (OSError, ProcessLookupError):
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            pids = [pid for pid in pids if pid_exists(pid)]
            if not pids:
                return []
    return pids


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
    *, deny: list[Path], read: list[Path], write: list[Path], network: str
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
    allowed = [*read, *write]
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
        [parent for path in allowed for parent in Path(path).resolve().parents],
        "literal",
    )
    return f"""(version 1)
(allow default)
(deny file-read* {_paths(Path(path).resolve() for path in deny)})
(allow file-read* {_paths(Path(path).resolve() for path in allowed)})
(allow file-read-metadata {metadata})
{rules}
(deny file-write*)
(allow file-write* {_paths([*(Path(path).resolve() for path in write), Path("/dev")])})
(deny appleevent-send)
(deny process-exec {_paths(_HOST_TOOLS, "literal")})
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
            try:
                os.kill(state["pid"], signal.SIGUSR1)
            except (OSError, KeyError, TypeError):
                pass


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


_PEM_BEGIN = re.compile(rb"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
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
# Keys and tokens never contain whitespace or quotes: cutting only at a delimiter keeps
# each one whole, whatever the chunk boundaries of the pipe.
_DELIMITERS = (b"\n", b" ", b'"', b"'", b",", b";", b":")
_HOLD = 8192


def scrub(data: bytes, *private: Path) -> bytes:
    """Keys, tokens and the listed private paths never reach a log or the database."""
    hidden = "[已脱敏]".encode()
    for path in private:
        data = data.replace(str(path).encode(), "[私钥文件]".encode())
    data = data.replace(str(Path.home()).encode(), b"~")
    return _TOKEN.sub(hidden, _PEM.sub(hidden, data))


class RunLog:
    """A private log that streams untrusted output and scrubs across chunk boundaries.

    Output is only cut at a delimiter, so a key or token is never split between two writes;
    an unfinished key block holds the stream until its END line, so the base64 body lines of
    a split key are never written either. After `limit` bytes only a truncation mark remains."""

    def __init__(self, path: Path, *private: Path, limit=LOG_LIMIT):
        self.path = path
        self.private = private
        self.limit = limit
        self.size = 0
        self.buffer = b""
        self.in_key = False
        self.lock = threading.Lock()
        private_dir(path.parent)
        self.handle = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600
        )

    def write(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self.lock:
            if self.handle is None:
                return
            self.buffer += chunk
            # A very long line without any delimiter is cut anyway to bound memory.
            limit = (
                len(self.buffer) - _HOLD
                if len(self.buffer) >= 65536
                else len(self.buffer)
            )
            cut = max(self.buffer.rfind(mark, 0, limit) for mark in _DELIMITERS) + 1
            if cut <= 0:
                cut = limit if len(self.buffer) >= 65536 else 0
            if cut <= 0:
                return
            emit, self.buffer = self.buffer[:cut], self.buffer[cut:]
            self._emit(emit)

    def _emit(self, data: bytes) -> None:
        if self.in_key:
            end = _PEM_END.search(data)
            if end is None:
                return
            data = data[end.end() :]
            self.in_key = False
        clean = scrub(data, *self.private)
        begin = _PEM_BEGIN.search(data)
        if begin and not _PEM_END.search(data, begin.end()):
            self.in_key = True
        if self.size + len(clean) >= self.limit:
            # The mark is always last: whatever is still buffered is dropped with the rest.
            clean = clean[: max(self.limit - self.size, 0)] + LOG_TRUNCATED
            self.buffer = b""
        self.size += len(clean)
        os.write(self.handle, clean)
        if self.size >= self.limit:
            self._close_locked()

    def close(self) -> None:
        with self.lock:
            self._close_locked()

    def _close_locked(self) -> None:
        """Called with the lock held; writes are ignored from here on."""
        if self.handle is None:
            return
        try:
            if self.buffer and not self.in_key:
                tail = scrub(self.buffer, *self.private)
                os.write(self.handle, tail)
        finally:
            self.buffer = b""
            os.close(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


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
        start_new_session=True,
    )
    stream = process.stdout
    assert stream is not None

    def pump():
        while chunk := stream.read1(65536):
            log.write(chunk)

    try:
        if on_start is not None:
            on_start(process.pid)
        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        if stdin is not None:
            try:
                process.stdin.write(stdin)
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        deadline = time.monotonic() + timeout
        beat = time.monotonic()
        try:
            while process.poll() is None:
                if cancel():
                    raise Cancelled("已取消")
                if time.monotonic() > deadline:
                    raise Cancelled("超时")
                if pulse and time.monotonic() - beat >= 10:
                    beat = time.monotonic()
                    pulse()
                time.sleep(0.5)
        except BaseException:
            kill_group(process)
            reader.join(timeout=10)
            raise
        reader.join(timeout=10)
        return process.returncode, process.pid
    finally:
        # Nothing may outlive the step, whichever way it ended.
        stream.close()
        if process.poll() is None:
            kill_group(process)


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


def changed_files(repo: Path, fix: str) -> list[str] | None:
    """Changed POSIX paths of a single-parent repair commit, read-only; None on Git failure."""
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
