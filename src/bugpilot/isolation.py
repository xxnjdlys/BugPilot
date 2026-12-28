"""Seatbelt policy for the Pi Agent's bash tool. Pi itself stays outside: it keeps the credentials.

The policy is best effort, not a hard boundary: the Agent may read most of the system
and use the network. Credentials and BugPilot data are unreadable, and only the task,
its temporary directories, the tool caches and the repair branch's Git data are writable.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess

from . import host


SANDBOX = host.MACOS_SANDBOX
SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
AGENT_TIMEOUT = 900
DEFAULT_BASH_TIMEOUT = 180
MAX_BASH_TIMEOUT = 420
SOFT_TURN_LIMIT = 30
# Readable everywhere else, a tool-enabled Agent still never sees these.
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


def _q(value):
    return json.dumps(str(value), ensure_ascii=False)


def _paths(paths, kind="subpath"):
    return " ".join(f"({kind} {_q(path)})" for path in dict.fromkeys(paths))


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
            if not target.is_symlink():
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


def bash_profile(task, sources, session, cwd=None, secrets=()):
    """The Seatbelt profile the Agent's bash tool runs under.

    Seatbelt matches canonical paths, and the last matching rule wins: credentials
    (the user's own directories, the BugPilot data root and any extra `secrets` such as
    Pi's agent directory) are denied first, then the task itself is allowed back in,
    including when it sits under the otherwise hidden worktree root. Ancestors only
    expose metadata so Node and npm can `lstat`/`realpath` their way down to the worktree.
    """
    status = host.probe_host(sandbox_path=SANDBOX)
    if not status.supported or not status.sandbox_ready:
        raise IsolationError(status.reason or "缺少可用的 macOS sandbox-exec")
    task = Path(task).resolve()
    session = Path(session).resolve()
    cwd = Path(cwd or task).resolve()
    worktrees = (
        Path(
            os.environ.get(
                "BUGPILOT_WORKTREES", str(Path.home() / ".bugpilot" / "worktrees")
            )
        )
        .expanduser()
        .absolute()
        .resolve()
    )
    repair = _paths(
        [
            Path(source).resolve() / ".git" / name
            for source in sources
            for name in _AGENT_GIT
        ]
    )
    # Sibling worktrees stay unreadable, but tools still need to stat ancestors.
    restrict = (
        f"(deny file-read* (subpath {_q(worktrees)}))\n"
        if task.parent == worktrees
        else ""
    )
    metadata = _paths(
        [parent for path in (task, cwd, session) for parent in path.parents],
        "literal",
    )
    flutter_locks = _paths(flutter_sdk_writable_literals(), "literal")
    extra_writes = f" {flutter_locks}" if flutter_locks else ""
    return f"""(version 1)
(allow default)
(deny file-read* {_paths([*agent_secrets(), *(Path(s).expanduser().resolve() for s in secrets)])})
{restrict}(allow file-read* (subpath {_q(task)}))
(allow file-read-metadata {metadata})
(deny file-write*)
(allow file-write* {_paths([task, session, _user_temp(), "/private/var/tmp", "/private/tmp", "/dev", cache_home()])} {repair}{extra_writes})
"""
