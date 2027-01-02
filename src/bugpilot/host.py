"""Host capability abstraction and canonical version-manager toolchain paths.

Shared with the installer before its virtualenv exists. Keep this module stdlib-only.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

_GO_DIR_VERSION = re.compile(r"go(\d+(?:\.\d+){0,2})\Z")
_SEMVER_DIR_RE = re.compile(r"v?(\d+(?:\.\d+){0,2})\Z")
_UV_PYTHON_DIR_RE = re.compile(r"cpython-(\d+(?:\.\d+){0,2})(?:[+-].*)?\Z")
MACOS_SANDBOX = "/usr/bin/sandbox-exec"
LINUX_SANDBOX = "/usr/bin/bwrap"
PLAYWRIGHT_CACHE = (
    ".cache/ms-playwright"
    if sys.platform == "linux"
    else "Library/Caches/ms-playwright"
)
OFFICIAL_PUB_URLS: tuple[str, str] = (
    "https://pub.dev",
    "https://storage.googleapis.com",
)
MIRROR_PUB_URLS: tuple[str, str] = (
    "https://pub.flutter-io.cn",
    "https://storage.flutter-io.cn",
)
TRUSTED_PUB_HOSTED_URLS: frozenset[str] = frozenset(
    {OFFICIAL_PUB_URLS[0], MIRROR_PUB_URLS[0]}
)
TRUSTED_FLUTTER_STORAGE_URLS: frozenset[str] = frozenset(
    {OFFICIAL_PUB_URLS[1], MIRROR_PUB_URLS[1]}
)
_cached_pub_urls: tuple[str, str] | None = None
OFFICIAL_MAVEN_CENTRAL = "https://repo.maven.apache.org/maven2"
_cached_maven_official_reachable: bool | None = None

# Static relative user-home bin directories across the five recommended version
# managers (n, pyenv, SDKMAN, FVM, GVM) and common developer toolchains.
USER_MANAGER_REL_BINS: tuple[str, ...] = (
    ".local/bin",
    ".pyenv/shims",
    ".pyenv/bin",
    ".n/bin",
    ".nvm/current/bin",
    ".volta/bin",
    ".local/share/mise/shims",
    ".asdf/shims",
    ".local/share/fnm/aliases/default/bin",
    "Library/Application Support/fnm/aliases/default/bin",
    "Library/pnpm",
    "fvm/default/bin",
    ".fvm/default/bin",
    "fvm/bin",
    ".pub-cache/bin",
    ".sdkman/candidates/java/current/bin",
    ".sdkman/candidates/gradle/current/bin",
    ".sdkman/candidates/maven/current/bin",
    ".gvm/bin",
    "go/bin",
    ".rbenv/shims",
    ".cargo/bin",
)


def homebrew_roots() -> tuple[Path, Path]:
    """Prefer native Homebrew, retaining the other standard layout as fallback."""
    roots = Path("/opt/homebrew"), Path("/usr/local")
    return roots[::-1] if platform.machine() == "x86_64" else roots


HOST_TOOL_BINS: tuple[str, ...] = (
    *(str(prefix / "bin") for prefix in homebrew_roots()),
    "/opt/homebrew/sbin",
    "/usr/local/go/bin",
)


@dataclass(frozen=True)
class HostStatus:
    os_name: str
    arch: str
    is_root: bool
    supported: bool
    desktop_session: bool
    service_manager: str
    sandbox_kind: str
    sandbox_ready: bool
    default_data_home: str
    reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "os_name": self.os_name,
            "arch": self.arch,
            "is_root": self.is_root,
            "supported": self.supported,
            "desktop_session": self.desktop_session,
            "service_manager": self.service_manager,
            "sandbox_kind": self.sandbox_kind,
            "sandbox_ready": self.sandbox_ready,
            "default_data_home": self.default_data_home,
            "reason": self.reason,
        }


def default_data_home(
    home: Path | None = None, *, platform_name: str | None = None
) -> Path:
    base = (home or Path.home()).expanduser()
    target = sys.platform if platform_name is None else platform_name
    if target == "darwin":
        return base / "Library/Application Support/BugPilot"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "bugpilot"
    return base / ".local/share/bugpilot"


def _macos_desktop_session(uid: int) -> bool:
    launchctl = Path("/bin/launchctl")
    if not launchctl.is_file():
        return False
    try:
        proc = subprocess.run(
            [str(launchctl), "print", f"gui/{uid}"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def linux_sandbox_args() -> list[str]:
    """Empty root, private PID/network namespaces, no host home, config or sockets."""
    args = [
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/run",
    ]
    for name in (
        "/usr/bin",
        "/usr/sbin",
        "/usr/lib",
        "/usr/lib64",
        "/usr/share",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/etc/ld.so.cache",
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/hosts",
        "/etc/nsswitch.conf",
    ):
        if Path(name).exists():
            args.extend(["--ro-bind", name, name])
    return args


def linux_sandbox_ready() -> bool:
    """Exercise the same namespace and mount restrictions used for real commands."""
    try:
        net = os.readlink("/proc/self/ns/net")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "out").mkdir()
            (root / "private").touch()
            (root / "base").write_text("base")
            result = subprocess.run(
                [
                    LINUX_SANDBOX,
                    *linux_sandbox_args(),
                    "--ro-bind",
                    str(root / "base"),
                    "/base",
                    "--bind",
                    str(root / "out"),
                    "/out",
                    "--chdir",
                    "/out",
                    "--",
                    "/bin/sh",
                    "-ec",
                    'test ! -e "$1"; test "$(cat /base)" = base; '
                    "if echo changed > /base; then exit 1; fi; "
                    'net=$(readlink /proc/self/ns/net); test -n "$net"; test "$net" != "$2"; '
                    'test "$(grep -c : /proc/net/dev)" = 1; grep -q lo: /proc/net/dev; '
                    "echo ok > result",
                    "probe",
                    str(root / "private"),
                    net,
                ],
                env={"PATH": "/usr/bin:/bin"},
                cwd="/",
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=8,
                check=False,
            )
            return (
                result.returncode == 0
                and (root / "out/result").read_bytes() == b"ok\n"
                and (root / "base").read_bytes() == b"base"
            )
    except (OSError, subprocess.SubprocessError):
        return False


def _linux_user_manager() -> bool:
    try:
        return (
            subprocess.run(
                ["/usr/bin/systemctl", "--user", "show", "-p", "Version", "--value"],
                env={
                    "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
                    "PATH": "/usr/bin:/bin",
                },
                capture_output=True,
                timeout=5,
                check=False,
            ).returncode
            == 0
        )
    except (OSError, subprocess.SubprocessError):
        return False


def probe_host(
    *,
    sandbox_path: str | Path = MACOS_SANDBOX,
    check_desktop: bool = False,
    platform_name: str | None = None,
) -> HostStatus:
    """Inspect current OS, desktop session and sandbox backend availability."""
    current_os = sys.platform if platform_name is None else platform_name
    arch = platform.machine() or "unknown"
    uid = os.getuid() if hasattr(os, "getuid") else -1
    is_root = uid == 0
    data_dir = str(default_data_home(platform_name=current_os))

    if current_os == "darwin":
        sandbox_file = Path(sandbox_path)
        sandbox_ok = sandbox_file.is_file() and os.access(sandbox_file, os.X_OK)
        desktop_ok = (not is_root) and (
            _macos_desktop_session(uid) if check_desktop else True
        )
        reasons: list[str] = []
        if is_root:
            reasons.append("请使用普通登录用户运行 BugPilot，不要使用 root / sudo")
        if not sandbox_ok:
            reasons.append("缺少可用的 macOS sandbox-exec")
        if check_desktop and not is_root and not desktop_ok:
            reasons.append(
                "未检测到 macOS 桌面 GUI 登录会话（不支持纯 SSH 无桌面会话）"
            )
        supported = (not is_root) and sandbox_ok and desktop_ok
        return HostStatus(
            os_name="darwin",
            arch=arch,
            is_root=is_root,
            supported=supported,
            desktop_session=desktop_ok,
            service_manager="launchd",
            sandbox_kind="seatbelt",
            sandbox_ready=sandbox_ok,
            default_data_home=data_dir,
            reason="；".join(reasons),
        )

    if current_os.startswith("linux"):
        reasons = []
        ready = False
        if is_root:
            reasons.append("Linux 请使用普通登录用户，不要使用 sudo / root")
        else:
            if not _linux_user_manager():
                reasons.append(
                    "Linux 需要有效的 systemd 用户会话，请检查 systemctl --user"
                )
            if not os.access(LINUX_SANDBOX, os.X_OK):
                reasons.append("Linux 缺少 /usr/bin/bwrap，请安装 bubblewrap")
            elif not (ready := linux_sandbox_ready()):
                reasons.append(
                    "Linux Bubblewrap 隔离实测失败，请检查 bwrap 版本、用户命名空间和 AppArmor"
                )
        return HostStatus(
            os_name="linux",
            arch=arch,
            is_root=is_root,
            supported=not reasons,
            desktop_session=False,
            service_manager="systemd",
            sandbox_kind="bubblewrap",
            sandbox_ready=ready,
            default_data_home=data_dir,
            reason="；".join(reasons),
        )

    return HostStatus(
        os_name=current_os,
        arch=arch,
        is_root=is_root,
        supported=False,
        desktop_session=False,
        service_manager="none",
        sandbox_kind="none",
        sandbox_ready=False,
        default_data_home=data_dir,
        reason=f"当前版本不支持操作系统 {current_os}，仅支持 macOS 桌面会话和 Linux systemd 用户会话",
    )


def _version_key(raw: str) -> tuple[int, int, int]:
    parts = [int(part) for part in raw.split(".")]
    return (
        parts[0],
        parts[1] if len(parts) > 1 else 0,
        parts[2] if len(parts) > 2 else 0,
    )


def gvm_go_bins(home: Path | None = None) -> list[Path]:
    """Return trusted Go SDK bin directories installed by GVM (~/.gvm/gos) or ~/sdk.

    GVM normally relies on sourcing `~/.gvm/scripts/gvm` in an interactive shell.
    Enumerating canonical version directories newest-first makes GVM Go toolchains
    work cleanly inside non-interactive launchd services and Seatbelt sandboxes.
    """
    resolved_home = (home or Path.home()).expanduser().resolve()
    found: list[tuple[tuple[int, int, int], int, Path]] = []
    for priority, rel in enumerate((".gvm/gos", "sdk")):
        base = resolved_home / rel
        try:
            if base.is_symlink() or not base.is_dir():
                continue
            canonical_base = base.resolve(strict=True)
            if canonical_base != base:
                continue
            entries = list(base.iterdir())
        except (OSError, RuntimeError):
            continue
        for entry in entries:
            match = _GO_DIR_VERSION.fullmatch(entry.name)
            if not match or entry.is_symlink():
                continue
            bin_dir = entry / "bin"
            try:
                resolved_bin = bin_dir.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            if resolved_bin != bin_dir or not resolved_bin.is_dir():
                continue
            # Prefer ~/.gvm/gos ahead of ~/sdk on equal version; highest Go version first.
            found.append((_version_key(match[1]), -priority, bin_dir))
    found.sort(reverse=True)
    return [item[2] for item in found]


def _safe_canonical_dir(path: Path) -> Path | None:
    try:
        if path.is_symlink() or not path.is_dir():
            return None
        resolved = path.resolve(strict=True)
        return resolved if resolved == path else None
    except (OSError, RuntimeError):
        return None


def _safe_canonical_exec(path: Path, scope: Path) -> Path | None:
    try:
        if scope.resolve(strict=True) != scope:
            return None
        resolved = path.resolve(strict=True)
        if (
            resolved.is_relative_to(scope)
            and resolved.is_file()
            and os.access(resolved, os.X_OK)
        ):
            return resolved
    except (OSError, RuntimeError):
        pass
    return None


def _read_nvm_default_prefix(nvm_root: Path) -> str:
    alias = nvm_root / "alias/default"
    try:
        if alias.is_symlink() or not alias.is_file():
            return ""
        resolved = alias.resolve(strict=True)
        if not resolved.is_relative_to(nvm_root) or resolved.stat().st_size > 256:
            return ""
        raw = resolved.read_text(encoding="utf-8", errors="ignore").strip()
    except (OSError, RuntimeError):
        return ""
    cleaned = raw.removeprefix("v")
    return cleaned if re.fullmatch(r"\d+(?:\.\d+){0,2}", cleaned) else ""


def nvm_node_bins(home: Path | None = None) -> list[Path]:
    """Return trusted Node bin directories managed by nvm-sh (`~/.nvm/versions/node/v*/bin`)."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    nvm_root = _safe_canonical_dir(resolved_home / ".nvm")
    if nvm_root is None:
        return []
    versions_dir = _safe_canonical_dir(nvm_root / "versions/node")
    if versions_dir is None:
        return []
    default_prefix = _read_nvm_default_prefix(nvm_root)
    default_parts = (
        tuple(int(p) for p in default_prefix.split(".")) if default_prefix else ()
    )
    found: list[tuple[bool, tuple[int, int, int], Path]] = []
    try:
        entries = list(versions_dir.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _SEMVER_DIR_RE.fullmatch(entry.name)
        if not match or _safe_canonical_dir(entry) is None:
            continue
        bin_dir = _safe_canonical_dir(entry / "bin")
        if bin_dir is None or _safe_canonical_exec(bin_dir / "node", entry) is None:
            continue
        ver = _version_key(match[1])
        is_def = bool(default_parts and ver[: len(default_parts)] == default_parts)
        found.append((is_def, ver, bin_dir))
    found.sort(reverse=True)
    return [item[2] for item in found]


def fnm_node_bins(home: Path | None = None) -> list[Path]:
    """Return trusted Node bin directories managed by fnm."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    found: list[tuple[tuple[int, int, int], Path]] = []
    for rel in (
        "Library/Application Support/fnm/node-versions",
        ".local/share/fnm/node-versions",
    ):
        base = _safe_canonical_dir(resolved_home / rel)
        if base is None:
            continue
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            match = _SEMVER_DIR_RE.fullmatch(entry.name)
            if not match or _safe_canonical_dir(entry) is None:
                continue
            bin_dir = _safe_canonical_dir(entry / "installation/bin")
            if bin_dir is None or _safe_canonical_exec(bin_dir / "node", entry) is None:
                continue
            found.append((_version_key(match[1]), bin_dir))
    found.sort(reverse=True)
    return [item[1] for item in found]


def volta_node_bins(home: Path | None = None) -> list[Path]:
    """Return trusted Node bin directories managed by Volta (`~/.volta/tools/image/node`)."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    base = _safe_canonical_dir(resolved_home / ".volta/tools/image/node")
    if base is None:
        return []
    found: list[tuple[tuple[int, int, int], Path]] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _SEMVER_DIR_RE.fullmatch(entry.name)
        if not match or _safe_canonical_dir(entry) is None:
            continue
        bin_dir = _safe_canonical_dir(entry / "bin")
        if bin_dir is None or _safe_canonical_exec(bin_dir / "node", entry) is None:
            continue
        found.append((_version_key(match[1]), bin_dir))
    found.sort(reverse=True)
    return [item[1] for item in found]


def mise_tool_bins(tool: str, home: Path | None = None) -> list[Path]:
    """Return trusted tool bin directories managed by mise (`~/.local/share/mise/installs/<tool>`)."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    base = _safe_canonical_dir(resolved_home / ".local/share/mise/installs" / tool)
    if base is None:
        return []
    found: list[tuple[tuple[int, int, int], Path]] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _SEMVER_DIR_RE.fullmatch(entry.name)
        if not match or _safe_canonical_dir(entry) is None:
            continue
        bin_dir = _safe_canonical_dir(entry / "bin")
        if bin_dir is not None:
            found.append((_version_key(match[1]), bin_dir))
    found.sort(reverse=True)
    return [item[1] for item in found]


def asdf_tool_bins(tool: str, home: Path | None = None) -> list[Path]:
    """Return trusted tool bin directories managed by asdf (`~/.asdf/installs/<tool>`)."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    base = _safe_canonical_dir(resolved_home / ".asdf/installs" / tool)
    if base is None:
        return []
    found: list[tuple[tuple[int, int, int], Path]] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _SEMVER_DIR_RE.fullmatch(entry.name)
        if not match or _safe_canonical_dir(entry) is None:
            continue
        bin_dir = _safe_canonical_dir(entry / "bin")
        if bin_dir is not None:
            found.append((_version_key(match[1]), bin_dir))
    found.sort(reverse=True)
    return [item[1] for item in found]


def uv_python_bins(home: Path | None = None) -> list[Path]:
    """Return trusted Python bin directories installed by uv (`~/.local/share/uv/python`)."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    base = _safe_canonical_dir(resolved_home / ".local/share/uv/python")
    if base is None:
        return []
    found: list[tuple[tuple[int, int, int], Path]] = []
    try:
        entries = list(base.iterdir())
    except OSError:
        return []
    for entry in entries:
        match = _UV_PYTHON_DIR_RE.fullmatch(entry.name)
        if not match or _safe_canonical_dir(entry) is None:
            continue
        bin_dir = _safe_canonical_dir(entry / "bin")
        if bin_dir is not None:
            found.append((_version_key(match[1]), bin_dir))
    found.sort(reverse=True)
    return [item[1] for item in found]


def flutter_sdk_roots(home: Path | None = None) -> list[Path]:
    """Return trusted canonical Flutter SDK roots across FVM, mise/asdf, Homebrew and standard paths."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    roots: list[Path] = []

    def add_if_sdk(candidate: Path) -> None:
        sdk = _safe_canonical_dir(candidate)
        if sdk is None or sdk in roots:
            return
        if (
            _safe_canonical_exec(sdk / "bin/flutter", sdk) is None
            or not (sdk / "bin/cache/flutter.version.json").is_file()
            or not (sdk / "bin/cache/flutter_tools.snapshot").is_file()
        ):
            return
        roots.append(sdk)

    # 1. FVM version-scoped caches (preferred).
    fvm_versions: list[tuple[tuple[int, int, int], Path]] = []
    for rel in ("fvm/versions", ".fvm/versions"):
        base = _safe_canonical_dir(resolved_home / rel)
        if base is None:
            continue
        try:
            entries = list(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            match = _SEMVER_DIR_RE.fullmatch(entry.name)
            if match and _safe_canonical_dir(entry) is not None:
                fvm_versions.append((_version_key(match[1]), entry))
    fvm_versions.sort(reverse=True)
    for _, sdk in fvm_versions:
        add_if_sdk(sdk)

    # 2. mise / asdf version-managed Flutter installs.
    for rel in (".local/share/mise/installs/flutter", ".asdf/installs/flutter"):
        base = _safe_canonical_dir(resolved_home / rel)
        if base is None:
            continue
        try:
            entries = sorted(base.iterdir(), reverse=True)
        except OSError:
            continue
        for entry in entries:
            add_if_sdk(entry)

    # 3. Standard standalone Flutter SDK install directories (Homebrew & official guide).
    for standalone in (
        resolved_home / "development/flutter",
        resolved_home / "flutter",
        Path("/opt/homebrew/share/flutter"),
        Path("/usr/local/share/flutter"),
    ):
        add_if_sdk(standalone)
    for cask_root in (
        Path("/opt/homebrew/Caskroom/flutter"),
        Path("/usr/local/Caskroom/flutter"),
    ):
        if _safe_canonical_dir(cask_root) is None:
            continue
        try:
            for ver_dir in sorted(cask_root.iterdir(), reverse=True):
                if _safe_canonical_dir(ver_dir) is not None:
                    add_if_sdk(ver_dir / "flutter")
        except OSError:
            continue

    # 4. Explicit FLUTTER_ROOT environment variable (must be absolute, non-symlink, owned by user/root).
    raw_env = os.environ.get("FLUTTER_ROOT", "").strip()
    if raw_env:
        try:
            env_path = Path(raw_env).expanduser()
            if env_path.is_absolute():
                sdk = _safe_canonical_dir(env_path)
                if sdk is not None:
                    uid = sdk.stat().st_uid
                    cur_uid = os.getuid() if hasattr(os, "getuid") else uid
                    if uid in (cur_uid, 0):
                        add_if_sdk(sdk)
        except (OSError, RuntimeError):
            pass

    return roots


def version_manager_bins(
    home: Path | None = None,
    *,
    include_host_bins: bool = True,
) -> list[str]:
    """Ordered candidate bin directories for all supported version managers."""
    base = (home or Path.home()).expanduser()
    gvm_bins = [str(path) for path in gvm_go_bins(base)]
    nvm_bins = [str(path) for path in nvm_node_bins(base)]
    fnm_bins = [str(path) for path in fnm_node_bins(base)]
    volta_bins = [str(path) for path in volta_node_bins(base)]
    mise_node_bins = [str(path) for path in mise_tool_bins("node", base)]
    asdf_node_bins = [str(path) for path in asdf_tool_bins("nodejs", base)]
    uv_bins = [str(path) for path in uv_python_bins(base)]
    candidates: list[str] = []
    for rel in USER_MANAGER_REL_BINS:
        candidates.append(str(base / rel))
        if rel == ".pyenv/bin":
            candidates.extend(uv_bins)
        elif rel == ".nvm/current/bin":
            candidates.extend(nvm_bins)
        elif rel == ".volta/bin":
            candidates.extend(volta_bins)
        elif rel == ".local/share/mise/shims":
            candidates.extend(mise_node_bins)
        elif rel == ".asdf/shims":
            candidates.extend(asdf_node_bins)
        elif rel == "Library/Application Support/fnm/aliases/default/bin":
            candidates.extend(fnm_bins)
        elif rel == ".gvm/bin":
            candidates.extend(gvm_bins)
    if include_host_bins:
        candidates.extend(HOST_TOOL_BINS)
    return list(dict.fromkeys(candidates))


def node_installations(
    home: Path,
    *,
    brew: tuple[Path, ...] | None = None,
    n_roots: tuple[Path, ...] | None = None,
) -> list[tuple[str, Path, Path]]:
    """Version, immutable executable and scope. Discovery never executes a candidate.

    Aliases and version constraints are caller policy. Discovery ignores PATH, shims
    and redirected parents. Only the local preview CLI may name a custom n prefix.
    """
    home = home.expanduser().resolve()
    brew = homebrew_roots() if brew is None else brew
    prefixes = n_roots if n_roots is not None else (home / ".n", *brew)
    candidates = []

    def children(folder):
        if _safe_canonical_dir(folder) is None:
            return []
        try:
            return sorted(folder.iterdir())
        except OSError:
            return []

    def collect(folder, priority, *, tail="bin/node", cellar=False):
        for scope in children(folder):
            raw = re.sub(r"_\d+$", "", scope.name) if cellar else scope.name
            match = re.fullmatch(r"v?([0-9]{1,6}(?:\.[0-9]{1,6}){0,2})", raw)
            if not match or os.pathsep in str(scope):
                continue
            node = scope / tail
            if _safe_canonical_exec(node, scope) != node:
                continue
            version = match[1]
            # Stable service order within the same manager priority, without
            # excluding other versions that a registered project may need.
            rank = (-priority, version == "24.20.0", _version_key(version))
            candidates.append((rank, version, node, scope))

    for i, prefix in enumerate(dict.fromkeys(prefixes)):
        collect(prefix / "n/versions/node", i)
    for base, tail in (
        (home / ".nvm/versions/node", "bin/node"),
        (
            home / "Library/Application Support/fnm/node-versions",
            "installation/bin/node",
        ),
        (home / ".local/share/fnm/node-versions", "installation/bin/node"),
        (home / ".volta/tools/image/node", "bin/node"),
        (home / ".local/share/mise/installs/node", "bin/node"),
        (home / ".asdf/installs/nodejs", "bin/node"),
    ):
        collect(base, len(prefixes), tail=tail)
    for i, prefix in enumerate(brew):
        for formula in children(prefix / "Cellar"):
            if re.fullmatch(r"node(?:@\d+)?", formula.name):
                collect(formula, len(prefixes) + i + 1, cellar=True)
    return [
        (version, node, scope)
        for _, version, node, scope in sorted(candidates, reverse=True)
    ]


def service_node(home: Path) -> Path | None:
    """Pi prefers an immutable version-scoped Node.js >=24.20.0 <25."""
    for version, node, _ in node_installations(home):
        if re.fullmatch(r"24\.[0-9]{1,4}\.[0-9]{1,4}", version) and _version_key(
            version
        ) >= (24, 20, 0):
            return node
    return None


def playwright_install_hint(home: Path | None = None) -> str:
    """Return a machine-appropriate Playwright + Chromium install command."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    n_base = _safe_canonical_dir(resolved_home / ".n/n/versions/node")
    if n_base is not None:
        try:
            n_versions = sorted(
                (
                    _version_key(p.name),
                    p.name,
                )
                for p in n_base.iterdir()
                if not p.is_symlink()
                and re.fullmatch(r"24\.[0-9]{1,4}\.[0-9]{1,4}", p.name)
                and _version_key(p.name) >= (24, 20, 0)
                and (p / "bin/node").is_file()
            )
        except OSError:
            n_versions = []
        if n_versions:
            ver = n_versions[-1][1]
            return (
                f'N_PREFIX="$HOME/.n" n exec {ver} npm install --global --prefix "$HOME/.n" playwright'
                f' && N_PREFIX="$HOME/.n" n exec {ver} "$HOME/.n/bin/playwright" install chromium'
            )
    return "npm install --global playwright && playwright install chromium"


def fvm_cache_root(home: Path | None = None) -> Path | None:
    """Return a canonical, non-symlinked FVM cache root (~/fvm or ~/.fvm) if present."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    fallback: Path | None = None
    for rel in ("fvm", ".fvm"):
        candidate = resolved_home / rel
        try:
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            if candidate.resolve(strict=True) != candidate:
                continue
            versions = candidate / "versions"
            if versions.exists():
                if (
                    versions.is_symlink()
                    or not versions.is_dir()
                    or versions.resolve(strict=True) != versions
                ):
                    continue
                return candidate
            if fallback is None:
                fallback = candidate
        except (OSError, RuntimeError):
            continue
    return fallback


def reset_pub_url_cache() -> None:
    """Clear cached pub.dev reachability probe result (for deterministic tests)."""
    global _cached_pub_urls
    _cached_pub_urls = None


def _pub_official_reachable(timeout: float = 2.5) -> bool:
    """Probe direct HTTPS reachability to pub.dev without consulting user proxies."""
    req = urllib.request.Request(
        f"{OFFICIAL_PUB_URLS[0]}/api/packages/meta",
        method="HEAD",
        headers={"User-Agent": "BugPilot-Toolchain-Probe"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (OSError, ValueError, urllib.error.URLError):
        return False


def resolve_pub_urls(*, probe_timeout: float = 2.5) -> tuple[str, str]:
    """Select (PUB_HOSTED_URL, FLUTTER_STORAGE_BASE_URL) strictly within the allowlist.

    If the host environment explicitly selects the official Flutter China mirror, honor it
    immediately; otherwise probe direct reachability to pub.dev once and fall back to the
    official mirror when direct TLS handshake times out.
    """
    global _cached_pub_urls
    raw_pub = os.environ.get("PUB_HOSTED_URL", "").strip().rstrip("/")
    raw_storage = os.environ.get("FLUTTER_STORAGE_BASE_URL", "").strip().rstrip("/")
    if raw_pub == MIRROR_PUB_URLS[0]:
        storage = (
            raw_storage
            if raw_storage in TRUSTED_FLUTTER_STORAGE_URLS
            else MIRROR_PUB_URLS[1]
        )
        return (MIRROR_PUB_URLS[0], storage)
    if _cached_pub_urls is None:
        if _pub_official_reachable(timeout=probe_timeout):
            _cached_pub_urls = OFFICIAL_PUB_URLS
        else:
            _cached_pub_urls = MIRROR_PUB_URLS
    pub_url, default_storage = _cached_pub_urls
    if pub_url == OFFICIAL_PUB_URLS[0] and raw_storage in TRUSTED_FLUTTER_STORAGE_URLS:
        return (pub_url, raw_storage)
    return (pub_url, default_storage)


def reset_maven_probe_cache() -> None:
    """Clear cached Maven Central reachability probe result (for deterministic tests)."""
    global _cached_maven_official_reachable
    _cached_maven_official_reachable = None


def _maven_official_reachable(timeout: float = 2.5) -> bool:
    """Probe direct HTTPS reachability to Maven Central without consulting user proxies."""
    req = urllib.request.Request(
        f"{OFFICIAL_MAVEN_CENTRAL}/",
        method="HEAD",
        headers={"User-Agent": "BugPilot-Toolchain-Probe"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) < 500
    except urllib.error.HTTPError as exc:
        return exc.code < 500
    except (OSError, ValueError, urllib.error.URLError):
        return False


def maven_mirror_recommended(*, probe_timeout: float = 2.5) -> bool:
    """Whether Maven Central direct TLS probe timed out / failed and mirror fallback helps."""
    global _cached_maven_official_reachable
    if _cached_maven_official_reachable is None:
        _cached_maven_official_reachable = _maven_official_reachable(
            timeout=probe_timeout
        )
    return not _cached_maven_official_reachable


def copy_tree_cow(src: Path, dest: Path, *, timeout: int = 30) -> bool:
    """Copy a directory using platform copy-on-write when supported (APFS / Linux reflink)."""
    argv = (
        ["/bin/cp", "-cR", str(src), str(dest)]
        if sys.platform == "darwin"
        else ["cp", "--reflink=auto", "-R", str(src), str(dest)]
    )
    try:
        proc = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        return proc.returncode == 0 and dest.is_dir()
    except (OSError, subprocess.SubprocessError):
        return False


def copy_to_clipboard(text: str) -> bool:
    """Copy text to the host system clipboard (macOS pbcopy, Linux wl-copy/xclip/xsel)."""
    candidates: list[list[str]] = []
    if sys.platform == "darwin":
        pbcopy = shutil.which("pbcopy") or "/usr/bin/pbcopy"
        if Path(pbcopy).is_file():
            candidates.append([pbcopy])
    else:
        for cmd in (
            ["wl-copy"],
            ["xclip", "-selection", "clipboard"],
            ["xsel", "--clipboard", "--input"],
        ):
            resolved = shutil.which(cmd[0])
            if resolved:
                candidates.append([resolved, *cmd[1:]])
    for argv in candidates:
        try:
            proc = subprocess.run(
                argv,
                input=text,
                text=True,
                capture_output=True,
                check=False,
                timeout=3,
            )
            if proc.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            continue
    return False
