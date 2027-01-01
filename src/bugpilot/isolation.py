"""Seatbelt policy for the Pi Agent's bash tool. Pi itself stays outside: it keeps the credentials.

The user's home and source checkouts are hidden except for the runtime, caches
and Git metadata that verification needs. Outbound access is limited to DNS, 443
and local test services. This profile assumes trusted projects and package caches.
"""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess

from . import host


SANDBOX = host.MACOS_SANDBOX
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
AGENT_TIMEOUT = 900
DEFAULT_BASH_TIMEOUT = 180
MAX_BASH_TIMEOUT = 420
SOFT_TURN_LIMIT = 30
# Extra exclusions for other execution profiles and private manager settings.
_AGENT_SECRETS = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".codex",
    ".claude",
    ".pi",
    ".kimi",
    ".kimi-code",
    ".config/gh",
    ".config/gcloud",
    ".config/bugpilot",
    ".gradle/gradle.properties",
    ".m2/settings.xml",
    ".git-credentials",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "Library/Keychains",
)
_USER_BINS = (*host.USER_MANAGER_REL_BINS, *host.HOST_TOOL_BINS)
_AGENT_BINS = (*_USER_BINS, *SYSTEM_PATH.split(os.pathsep))
# Repair branches live under this prefix in every registered repository.
BRANCH_PREFIX = "bugpilot/"
# Of the original checkout only the repair branch's own Git data is writable.
_AGENT_GIT = (
    "objects",
    "worktrees",
    f"refs/heads/{BRANCH_PREFIX.rstrip('/')}",
    f"logs/refs/heads/{BRANCH_PREFIX.rstrip('/')}",
)
# Package caches survive every round under ~/.bugpilot/cache; the temporary HOME never sees them.
_CACHES = {
    "npm_config_cache": "npm",
    "PIP_CACHE_DIR": "pip",
    "GOMODCACHE": "go/mod",
    "GOCACHE": "go/build",
    "GRADLE_USER_HOME": "gradle",
    "PUB_CACHE": "pub",
    "CP_HOME_DIR": "cocoapods",
    "XDG_CACHE_HOME": "xdg",
}
_FLUTTER_CACHE_STAMP_FILES = ("engine.stamp", "engine.realm", "lockfile")
# Global `npm i -g` packages: a worktree has no node_modules, so `require("playwright")`
# resolves through NODE_PATH.
_GLOBAL_NODE_MODULES = ("/opt/homebrew/lib/node_modules", "/usr/local/lib/node_modules")


class IsolationError(Exception):
    """The registered task cannot be safely executed on this machine."""


def agent_secrets():
    from . import db

    home = Path.home().resolve()
    return [*(home / name for name in _AGENT_SECRETS), db.home().resolve()]


def _within_home(path: Path, home: Path) -> bool:
    try:
        path.resolve().relative_to(home)
        return True
    except (OSError, ValueError):
        return False


def _agent_path():
    home = Path.home().resolve()
    candidates = host.version_manager_bins(home, include_host_bins=True)
    for tool in ("node", "npm"):
        found = shutil.which(tool)
        if not found:
            continue
        raw = Path(found).parent
        if _within_home(raw, home):
            candidates.append(str(raw))
            try:
                candidates.append(str(raw.resolve()))
            except OSError:
                pass
    system = SYSTEM_PATH.split(os.pathsep)
    user = [
        path
        for path in dict.fromkeys(candidates)
        if path not in system and os.path.isdir(path)
    ]
    return os.pathsep.join([*user, *(path for path in system if os.path.isdir(path))])


def _global_node_modules():
    home = Path.home().resolve()
    candidates = [*_GLOBAL_NODE_MODULES]
    for rel in (
        ".n/lib/node_modules",
        ".volta/tools/image/packages/playwright/lib/node_modules",
        ".volta/tools/image/packages/playwright/node_modules",
    ):
        folder = home / rel
        if folder.is_dir():
            candidates.append(str(folder))
    for bin_dir in (
        *host.nvm_node_bins(home),
        *host.fnm_node_bins(home),
        *host.volta_node_bins(home),
        *host.mise_tool_bins("node", home),
        *host.asdf_tool_bins("nodejs", home),
    ):
        modules = bin_dir.parent / "lib/node_modules"
        if modules.is_dir() and _within_home(modules, home):
            candidates.append(str(modules))
    node = shutil.which("node")
    if node:
        for base in (Path(node).parent.parent, Path(node).resolve().parent.parent):
            modules = base / "lib/node_modules"
            if modules.is_dir() and _within_home(modules, home):
                candidates.append(str(modules))
    return os.pathsep.join(dict.fromkeys(candidates))


def _user_temp():
    # Tools that ignore TMPDIR still need the service user's own temporary directory.
    try:
        value = subprocess.run(
            ["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return Path("/nonexistent")
    return Path(value).resolve()


def cache_home() -> Path:
    configured = os.environ.get("BUGPILOT_CACHE")
    # Seatbelt matches canonical paths, so a relative or symlinked setting is resolved here.
    return (
        Path(configured if configured else Path.home() / ".bugpilot" / "cache")
        .expanduser()
        .resolve()
    )


def checked_agent_cache(protected) -> Path:
    """Validate before host-side pre-seeding as well as sandbox setup."""
    cache = cache_home()
    if any(
        path.is_relative_to(cache) or cache.is_relative_to(path)
        for path in (Path(item).resolve() for item in protected)
    ):
        raise IsolationError("隔离执行目录冲突，缓存不能覆盖仓库、密钥或任务目录")
    for tool in _CACHES.values():
        directory = cache / tool
        if directory.resolve() != directory:
            raise IsolationError("隔离缓存包含不受信任的链接")
    return cache


def cache_env():
    """Create the persistent package caches once and point every tool at its own directory."""
    env = {}
    for name, tool in _CACHES.items():
        directory = cache_home() / tool
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        env[name] = str(directory)
    return env


def _manager_roots_env() -> dict[str, str]:
    """Expose trusted read-only version-manager roots despite the temporary sandbox HOME."""
    home = Path.home().resolve()
    env: dict[str, str] = {}
    for var, rel in (
        ("N_PREFIX", ".n"),
        ("PYENV_ROOT", ".pyenv"),
        ("SDKMAN_DIR", ".sdkman"),
    ):
        candidate = home / rel
        try:
            if (
                candidate.is_dir()
                and not candidate.is_symlink()
                and candidate.resolve(strict=True) == candidate
            ):
                env[var] = str(candidate)
        except (OSError, RuntimeError):
            continue
    fvm_root = host.fvm_cache_root(home)
    if fvm_root is not None:
        env["FVM_CACHE_PATH"] = str(fvm_root)
    return env


def flutter_sdk_writable_literals(home: Path | None = None) -> list[Path]:
    """Return literal Flutter SDK startup lock/stamp files under trusted Flutter SDKs.

    Flutter's `bin/internal/shared.sh` unconditionally rewrites `bin/cache/engine.stamp`
    and `engine.realm` and locks `bin/cache/lockfile` on every invocation. Allowing only
    these exact literal paths keeps SDK binaries, scripts and snapshots read-only.
    """
    import re as _re

    resolved_home = (home or Path.home()).expanduser().resolve()
    sdk_dirs: list[Path] = []
    seen_sdks: set[Path] = set()

    def collect(sdk: Path) -> None:
        if sdk in seen_sdks or sdk.is_symlink():
            return
        try:
            if not sdk.is_dir() or sdk.resolve(strict=True) != sdk:
                return
            bin_dir = sdk / "bin"
            cache_dir = bin_dir / "cache"
            if (
                bin_dir.is_symlink()
                or not bin_dir.is_dir()
                or cache_dir.is_symlink()
                or not cache_dir.is_dir()
                or cache_dir.resolve(strict=True) != cache_dir
            ):
                return
        except (OSError, RuntimeError):
            return
        seen_sdks.add(sdk)
        sdk_dirs.append(cache_dir)

    for rel in ("fvm/versions", ".fvm/versions"):
        base = resolved_home / rel
        try:
            if (
                base.is_symlink()
                or not base.is_dir()
                or base.resolve(strict=True) != base
            ):
                continue
            entries = sorted(base.iterdir())
        except (OSError, RuntimeError):
            continue
        for sdk in entries:
            if not sdk.is_symlink() and _re.fullmatch(
                r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,2}", sdk.name
            ):
                collect(sdk)

    for sdk in host.flutter_sdk_roots(resolved_home):
        collect(sdk)

    literals: list[Path] = []
    for cache_dir in sdk_dirs:
        for filename in _FLUTTER_CACHE_STAMP_FILES:
            target = cache_dir / filename
            try:
                info = target.lstat()
            except FileNotFoundError:
                pass  # Flutter may create its own lock on first use.
            except OSError:
                continue
            else:
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    continue
            literals.append(target)
    return literals


def _load_session_toolchains(session: Path) -> dict[str, dict[str, str]] | None:
    """Read optional per-worktree toolchain fallbacks staged outside the sandbox."""
    control = session.parent / "toolchains.json"
    try:
        if not control.is_file() or control.is_symlink():
            return None
        parsed = json.loads(control.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return {
        str(k): {str(tk): str(tv) for tk, tv in v.items() if isinstance(tv, str)}
        for k, v in parsed.items()
        if isinstance(v, dict)
    }


def bash_env(session, *, repositories=(), toolchains=None):
    """The complete environment of every command the Agent runs; nothing is inherited."""
    from .inspect_env import agent_tool_env

    effective_toolchains = (
        toolchains
        if toolchains is not None
        else _load_session_toolchains(Path(session))
    )
    tools = agent_tool_env(repositories, toolchains=effective_toolchains)
    flutter_extra: dict[str, str] = {}
    sandbox_home = Path(session) / "home"
    if tools.get("FLUTTER_ROOT") or tools.get("FLUTTER_SUPPRESS_ANALYTICS"):
        pub_url, storage_url = host.resolve_pub_urls()
        flutter_extra = {
            "FLUTTER_SUPPRESS_ANALYTICS": "true",
            "COCOAPODS_DISABLE_STATS": "true",
            "PUB_HOSTED_URL": pub_url,
            "FLUTTER_STORAGE_BASE_URL": storage_url,
        }
        # Flutter CLI prioritizes Android Studio's bundled JBR (e.g. JDK 25) ahead of
        # JAVA_HOME unless `.config/flutter/settings` explicitly pins `jdk-dir`.
        if tools.get("JAVA_HOME") and sandbox_home.is_dir():
            flutter_cfg = sandbox_home / ".config" / "flutter"
            flutter_cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
            (flutter_cfg / "settings").write_text(
                json.dumps(
                    {"jdk-dir": tools["JAVA_HOME"], "enable-analytics": False},
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
    from .previews import shared

    gradle_extra: dict[str, str] = {}
    host_ro = shared.host_gradle_ro_cache()
    if host_ro is not None:
        gradle_extra["GRADLE_RO_DEP_CACHE"] = str(host_ro[0])
    return {
        **_manager_roots_env(),
        **tools,
        **flutter_extra,
        **gradle_extra,
        "PATH": os.pathsep.join(filter(None, (tools["PATH"], _agent_path()))),
        "HOME": str(sandbox_home),
        "TMPDIR": str(Path(session) / "tmp"),
        "LANG": "en_US.UTF-8",
        "CI": "true",
        "CONTINUOUS_INTEGRATION": "true",
        "npm_config_yes": "true",
        "PW_TEST_HTML_REPORT_OPEN": "never",
        "SSL_CERT_FILE": "/private/etc/ssl/cert.pem",
        # No user or system Git configuration: no credentials, no identity to push with.
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "gc.auto",
        "GIT_CONFIG_VALUE_0": "0",
        "GIT_CONFIG_KEY_1": "maintenance.auto",
        "GIT_CONFIG_VALUE_1": "false",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_EDITOR": ":",
        "GIT_PAGER": "cat",
        "GIT_AUTHOR_NAME": "BugPilot Agent",
        "GIT_AUTHOR_EMAIL": "bugpilot-agent@localhost",
        "GIT_COMMITTER_NAME": "BugPilot Agent",
        "GIT_COMMITTER_EMAIL": "bugpilot-agent@localhost",
        **cache_env(),
        "NODE_PATH": _global_node_modules(),
        # Playwright's browsers stay under the real HOME, which the temporary HOME cannot see.
        "PLAYWRIGHT_BROWSERS_PATH": str(Path.home() / "Library/Caches/ms-playwright"),
    }


def _runtime_paths(home: Path) -> list[Path]:
    # Restrict manager access to installed executables, SDKs and read-only caches.
    # Never follow a redirected manager root to an unrelated part of HOME.
    roots = [
        ".n",
        ".nvm/versions/node",
        ".volta/tools",
        ".local/share/mise/installs",
        ".asdf/installs",
        ".local/share/fnm/node-versions",
        "Library/Application Support/fnm/node-versions",
        ".local/share/uv/python",
        ".pyenv",
        ".sdkman/candidates",
        ".sdkman/src",
        ".sdkman/libexec",
        ".gvm/gos",
        ".fvm/versions",
        "fvm/versions",
        ".pub-cache/hosted",
        ".pub-cache/global_packages/fvm",
        ".rbenv/versions",
        ".rustup/toolchains",
        "Library/Android/sdk",
        "Library/Caches/ms-playwright",
    ]
    candidates = [home / path for path in (*roots, *host.USER_MANAGER_REL_BINS)]
    candidates.extend(host.flutter_sdk_roots(home))
    directories = [
        path
        for path in dict.fromkeys(candidates)
        if path.is_dir() and path.resolve() == path and path != home
    ]
    # SDKMAN's launcher reads platform and candidate names while sourcing the
    # shell API. Personal settings, extensions and other scripts stay hidden.
    for name in ("bin/sdkman-init.sh", "var/candidates", "var/platform"):
        path = home / ".sdkman" / name
        if path.is_file() and path.resolve() == path and path.stat().st_nlink == 1:
            directories.append(path)
    return directories


def bash_profile(task, sources, session, cwd=None, secrets=(), *, readonly_git=True):
    """Apply the build sandbox's local-test policy to Agent and guide commands (Git metadata read-only by default)."""
    from . import db
    from .previews import shared

    status = host.probe_host(sandbox_path=SANDBOX)
    if not status.supported or not status.sandbox_ready:
        raise IsolationError(status.reason or "缺少可用的 macOS sandbox-exec")
    home = Path.home().resolve()
    task = Path(task).resolve()
    session = Path(session).resolve()
    if cwd is not None and not Path(cwd).resolve().is_relative_to(task):
        raise IsolationError("命令工作目录必须位于当前任务内")
    sources = [Path(source).resolve() for source in sources]
    worktrees = (
        Path(os.environ.get("BUGPILOT_WORKTREES", home / ".bugpilot/worktrees"))
        .expanduser()
        .resolve()
    )
    private = [
        Path(path).expanduser().resolve() for path in (*agent_secrets(), *secrets)
    ]
    previews = shared.previews_root()
    read = _runtime_paths(home)
    if gradle := shared.host_gradle_ro_cache():
        read.append(gradle[1])
    git_dirs = [source / ".git" for source in sources]
    git_writes = (
        [] if readonly_git else [git / name for git in git_dirs for name in _AGENT_GIT]
    )
    hidden = [session, worktrees, previews, *sources, *private]
    cache = checked_agent_cache(hidden)
    writes = [task, session / "home", session / "tmp", cache, *git_writes]
    if any(path.resolve() != path for path in [*git_dirs, *writes]):
        raise IsolationError("隔离执行目录包含不受信任的链接")
    if any(
        path.is_relative_to(root)
        for root in [*writes, *git_dirs]
        for path in [home, *hidden]
    ) or any(git.is_relative_to(path) for git in git_dirs for path in private):
        raise IsolationError("隔离执行目录不能覆盖用户、密钥或仓库目录")
    # Runtime exceptions come after HOME in the profile. Do not re-open a
    # protected directory that overlaps a manager installation or its cache.
    read = [
        root
        for root in read
        if not any(
            root.is_relative_to(path) or path.is_relative_to(root) for path in hidden
        )
    ]
    profile = shared.sandbox_profile(
        deny=[
            home,
            _user_temp(),
            Path("/private/tmp"),
            Path("/private/var/tmp"),
            *hidden,
        ],
        read=[*read, *git_dirs],
        write=writes,
        network="local",
        write_literals=[
            item
            for item in flutter_sdk_writable_literals(home)
            if not any(item.is_relative_to(path) for path in hidden)
        ],
    )
    if readonly_git:
        # The Worker owns the merge index, refs and the worktree's Git pointer.
        for marker in (task / ".git", *task.glob("*/.git")):
            profile += f"(deny file-write* (subpath {json.dumps(str(marker), ensure_ascii=False)}))\n"
    # Local servers and test sockets are needed for builds. Keep the real API,
    # external origin and HTTPS gateway off limits, including custom ports.
    for port in {db.lan_port(), db.api_port(), db.external_port()}:
        profile += f'(deny network-outbound (remote ip "localhost:{port}"))\n'
    return profile
