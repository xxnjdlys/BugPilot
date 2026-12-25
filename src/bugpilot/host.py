"""Host capability abstraction and canonical version-manager toolchain paths.

BugPilot currently runs its daemon services and Seatbelt repair/build sandboxes on
logged-in macOS desktop sessions (Apple Silicon and Intel). Keeping platform
checks, default data directories, sandbox backend status and user toolchain bin
discovery in one module keeps the rest of the codebase device-independent and
prepares a clean seam for future Linux (systemd + bubblewrap) support without
ever silently degrading to unsandboxed execution.
"""

from dataclasses import dataclass
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

_GO_DIR_VERSION = re.compile(r"go(\d+(?:\.\d+){0,2})\Z")
MACOS_SANDBOX = "/usr/bin/sandbox-exec"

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
    ".sdkman/candidates/java/current/bin",
    ".sdkman/candidates/gradle/current/bin",
    ".sdkman/candidates/maven/current/bin",
    ".gvm/bin",
    "go/bin",
    ".cargo/bin",
)

HOST_TOOL_BINS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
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
        bwrap = shutil.which("bwrap")
        return HostStatus(
            os_name="linux",
            arch=arch,
            is_root=is_root,
            supported=False,
            desktop_session=False,
            service_manager="systemd",
            sandbox_kind="bubblewrap",
            sandbox_ready=bool(bwrap),
            default_data_home=data_dir,
            reason="当前版本仅正式支持 macOS 桌面会话；Linux（systemd + bubblewrap）沙箱后端尚未启用",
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
        reason=f"当前版本不支持操作系统 {current_os}，仅支持 macOS 桌面会话",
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


def version_manager_bins(
    home: Path | None = None,
    *,
    include_host_bins: bool = True,
) -> list[str]:
    """Ordered candidate bin directories for all supported version managers."""
    base = (home or Path.home()).expanduser()
    gvm_bins = [str(path) for path in gvm_go_bins(base)]
    candidates: list[str] = []
    for rel in USER_MANAGER_REL_BINS:
        candidates.append(str(base / rel))
        if rel == ".gvm/bin":
            candidates.extend(gvm_bins)
    if include_host_bins:
        candidates.extend(HOST_TOOL_BINS)
    return list(dict.fromkeys(candidates))


def service_node(home: Path) -> Path | None:
    """Prefer an immutable n cache entry over the active global alias."""
    for prefix in (home / ".n", Path("/opt/homebrew"), Path("/usr/local")):
        base = prefix / "n/versions/node"
        try:
            if base.resolve(strict=True) != base:
                continue
            versions = [
                p
                for p in base.iterdir()
                if re.fullmatch(r"24\.[0-9]{1,4}\.[0-9]{1,4}", p.name)
            ]
            for entry in sorted(
                versions,
                key=lambda p: (p.name == "24.20.0", _version_key(p.name)),
                reverse=True,
            ):
                node = entry / "bin/node"
                if (
                    _version_key(entry.name) >= (24, 20, 0)
                    and node.is_file()
                    and node.resolve() == node
                    and os.access(node, os.X_OK)
                ):
                    return node
        except (OSError, RuntimeError):
            continue
    return None
