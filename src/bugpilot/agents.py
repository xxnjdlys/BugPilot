"""Server-owned Pi model catalogue. Web requests can only select existing IDs.

Pi keeps every credential itself; BugPilot only asks Pi which models exist and
whether a provider is ready (`pi auth check --no-refresh` never takes a credential out).
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time

from . import db, host, schedule
from .isolation import SYSTEM_PATH
from .models import AgentConfig, AgentOption, AgentSettings, AgentUpdate


CLI = "Pi"
PREFIX = "pi/"
_CHECK_TIMEOUT = 15
_CACHE_SECONDS = 300
_MAX_CHECK_WORKERS = 8
_CACHE_FILE = "agents-cache.json"
_BIN_DIRS = (
    ".n/bin",
    ".nvm/current/bin",
    ".volta/bin",
    ".local/share/mise/shims",
    ".asdf/shims",
    ".local/share/fnm/aliases/default/bin",
    "Library/Application Support/fnm/aliases/default/bin",
    "Library/pnpm",
    "/opt/homebrew/bin",
    "/usr/local/bin",
)
_lock = threading.RLock()
# agent directory -> (timestamp, models by id); Pi is not re-asked within the window.
_models: dict[str, tuple[float, dict]] = {}
# (provider, agent directory) -> (timestamp, (ready, auth type or reason)).
_states: dict[tuple[str, str], tuple[float, tuple[bool, str]]] = {}
# cache file path -> last snapshot nonce produced or consumed by this process.
_snapshot_nonces: dict[str, str] = {}


class Unavailable(Exception):
    pass


@dataclass(frozen=True)
class Profile:
    provider: str
    model: str
    images: bool = True

    @property
    def id(self):
        return f"{PREFIX}{self.provider}/{self.model}"


@dataclass(frozen=True)
class Runtime:
    profile: Profile
    # Node and Pi's bundled cli.js; never a shell or an npm launcher.
    executable: Path
    script: Path
    agent_dir: Path


def agent_dir() -> Path:
    configured = os.environ.get("BUGPILOT_PI_AGENT_DIR")
    # Pi is started from different directories, so the setting must not stay relative.
    return (
        Path(configured if configured else Path.home() / ".pi" / "agent")
        .expanduser()
        .resolve()
    )


def _env():
    # Like the launchd service: HOME, LANG and a PATH that always covers the system tools.
    return {
        "HOME": str(Path.home()),
        "PATH": os.pathsep.join(
            dict.fromkeys([*os.environ.get("PATH", "").split(os.pathsep), SYSTEM_PATH])
        ),
        "LANG": "en_US.UTF-8",
    }


def _candidates(name: str, manager_bins: list[str]) -> list[str]:
    home = Path.home().resolve()
    found = [shutil.which(name)]
    for folder in manager_bins:
        found.append(str(Path(folder) / name))
    for entry in _BIN_DIRS:
        base = Path(entry) if entry.startswith("/") else home / entry
        found.append(str(base / name))
    return [item for item in dict.fromkeys(found) if item]


def _volta_pi_scripts(home: Path) -> list[Path]:
    """Volta puts a shim in ~/.volta/bin/pi; resolve the real cli.js under image/packages."""
    pkg_root = home / ".volta/tools/image/packages/@earendil-works/pi-coding-agent"
    results: list[Path] = []
    for rel in (
        "lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js",
        "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js",
    ):
        cand = pkg_root / rel
        try:
            resolved = cand.resolve(strict=True)
            if resolved.is_file() and resolved.is_relative_to(pkg_root.resolve()):
                results.append(resolved)
        except (OSError, RuntimeError):
            continue
    return results


def _shim_manager_pi_scripts(home: Path) -> list[tuple[Path | None, Path]]:
    """Resolve Pi's bundled cli.js across pnpm global stores and mise/asdf Node installs.

    pnpm (`~/Library/pnpm/pi`), mise shims (`~/.local/share/mise/shims/pi`) and asdf shims
    (`~/.asdf/shims/pi`) install wrapper scripts rather than direct symlinks to `cli.js`.
    """
    found: list[tuple[Path | None, Path]] = []
    seen: set[Path] = set()
    bundle_tail = ("pi-coding-agent", "dist", "bundle", "cli.js")

    def add_if_valid(cand: Path, scope: Path, paired_node: Path | None = None) -> None:
        try:
            scope_real = scope.resolve(strict=True)
            if scope.is_symlink() or scope_real != scope:
                return
            resolved = cand.resolve(strict=True)
        except (OSError, RuntimeError):
            return
        if (
            resolved in seen
            or not resolved.is_file()
            or not resolved.is_relative_to(scope_real)
            or resolved.parts[-4:] != bundle_tail
        ):
            return
        node_real: Path | None = None
        if paired_node is not None:
            try:
                nr = paired_node.resolve(strict=True)
                if (
                    nr.is_file()
                    and os.access(nr, os.X_OK)
                    and nr.is_relative_to(scope_real)
                ):
                    node_real = nr
            except (OSError, RuntimeError):
                node_real = None
        seen.add(resolved)
        found.append((node_real, resolved))

    # 1. pnpm global store layouts (macOS ~/Library/pnpm/global/* and XDG ~/.local/share/pnpm/global/*).
    for pnpm_rel in ("Library/pnpm/global", ".local/share/pnpm/global"):
        pnpm_base = home / pnpm_rel
        if pnpm_base.is_symlink() or not pnpm_base.is_dir():
            continue
        try:
            store_dirs = sorted(pnpm_base.iterdir(), reverse=True)
        except OSError:
            continue
        for store_dir in store_dirs:
            if store_dir.is_symlink() or not store_dir.is_dir():
                continue
            add_if_valid(
                store_dir
                / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js",
                pnpm_base,
            )

    # 2. mise and asdf version-scoped Node global modules.
    for mgr_rel in (".local/share/mise/installs/node", ".asdf/installs/nodejs"):
        mgr_base = home / mgr_rel
        if mgr_base.is_symlink() or not mgr_base.is_dir():
            continue
        try:
            ver_dirs = sorted(mgr_base.iterdir(), reverse=True)
        except OSError:
            continue
        for ver_dir in ver_dirs:
            if ver_dir.is_symlink() or not ver_dir.is_dir():
                continue
            paired = ver_dir / "bin/node"
            for mod_prefix in ("lib/node_modules", ".npm/lib/node_modules"):
                add_if_valid(
                    ver_dir
                    / mod_prefix
                    / "@earendil-works/pi-coding-agent/dist/bundle/cli.js",
                    ver_dir,
                    paired,
                )
    return found


def _program() -> tuple[Path, Path] | None:
    home = Path.home().resolve()
    manager_bins = host.version_manager_bins(home)
    nodes = _candidates("node", manager_bins)
    service_line = host.service_node(home)
    for launcher in _candidates("pi", manager_bins):
        try:
            path = Path(launcher).resolve()
        except OSError:
            continue
        if not path.is_file() or path.parts[-4:] != (
            "pi-coding-agent",
            "dist",
            "bundle",
            "cli.js",
        ):
            continue
        # A project may require an older global Node. Keep Pi on the service line.
        if service_line is not None and str(Path(launcher).parent) in manager_bins:
            return service_line, path
        sibling = str(Path(launcher).parent / "node")
        for node in dict.fromkeys([sibling, service_line, *nodes]):
            if node is None:
                continue
            try:
                node_path = Path(node).resolve()
            except OSError:
                continue
            if node_path.is_file() and os.access(node_path, os.X_OK):
                return node_path, path
    for script in _volta_pi_scripts(home):
        if service_line is not None:
            return service_line, script
        for node in nodes:
            try:
                node_path = Path(node).resolve()
            except OSError:
                continue
            if node_path.is_file() and os.access(node_path, os.X_OK):
                return node_path, script
    for paired_node, script in _shim_manager_pi_scripts(home):
        if service_line is not None:
            return service_line, script
        for cand_node in dict.fromkeys([paired_node, *nodes]):
            if cand_node is None:
                continue
            try:
                node_path = Path(cand_node).resolve()
            except OSError:
                continue
            if node_path.is_file() and os.access(node_path, os.X_OK):
                return node_path, script
    return None


def _pi(args, directory=None, timeout=_CHECK_TIMEOUT):
    """Run Pi's bundled cli.js for `auth check`, `--list-models` or `--version`.

    Global options go through the environment: a flag in front of `auth` makes Pi
    parse the line as the main CLI and reject the subcommand's own options.
    """
    program = _program()
    if not program:
        raise Unavailable("未找到 Pi；请安装 Pi 并确认 pi 与 node 在 PATH 中")
    try:
        return subprocess.run(
            [*map(str, program), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={
                **_env(),
                "PI_CODING_AGENT_DIR": str(directory or agent_dir()),
                "PI_OFFLINE": "1",
            },
            cwd="/",
        )
    except (OSError, subprocess.SubprocessError):
        raise Unavailable("Pi 无法启动；请确认 pi 与 node 在 PATH 中") from None


def _ask(args, directory=None):
    proc = _pi(args, directory)
    if proc.returncode:
        raise Unavailable("Pi 命令失败；请在本机运行 pi auth login 后重试")
    return proc.stdout


def _default_active(
    models: dict[str, Profile] | None = None,
    states: dict[str, tuple[bool, str]] | None = None,
    *,
    refresh: bool = False,
) -> str:
    """Pick the first ready Pi model (or first listed model) when no model is saved yet."""
    if models is None:
        try:
            models = catalog(refresh=refresh)
        except Unavailable:
            return ""
    if not models:
        return ""
    if states is None:
        states = readiness(
            (profile.provider for profile in models.values()), refresh=refresh
        )
    for profile in models.values():
        if states.get(profile.provider, (False, ""))[0]:
            return profile.id
    return next(iter(models))


def config(conn: sqlite3.Connection, *, refresh: bool = False) -> AgentConfig:
    value = db.setting(conn, "agents")
    if not value:
        return AgentConfig(
            active=_default_active(refresh=refresh), favorites=[], interval_minutes=30
        )
    current = AgentConfig.model_validate_json(value)
    # Catalogue entries of the retired CLIs are dropped; a stale active ID is reported by resolve().
    return AgentConfig(
        active=current.active,
        favorites=[
            favorite for favorite in current.favorites if favorite.startswith(PREFIX)
        ],
        interval_minutes=current.interval_minutes,
    )


def _cache_path() -> Path | None:
    try:
        root = db.home()
    except Exception:
        return None
    if not root.is_dir():
        return None
    return root / _CACHE_FILE


def _read_snapshot_file(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("directories"), dict):
        return None
    return data


def _sync_shared_snapshot(directory: str) -> None:
    """Import a newer non-sensitive snapshot written by another process (e.g. CLI or sibling server)."""
    path = _cache_path()
    if path is None:
        return
    key = str(path)
    data = _read_snapshot_file(path)
    if not data:
        return
    nonce = data.get("nonce")
    if not isinstance(nonce, str) or not nonce:
        return
    with _lock:
        if _snapshot_nonces.get(key) == nonce:
            return
        entry = data["directories"].get(directory)
        if isinstance(entry, dict):
            models_at = entry.get("models_at")
            raw_models = entry.get("models")
            if isinstance(models_at, (int, float)) and isinstance(raw_models, list):
                parsed: dict[str, Profile] = {}
                for item in raw_models:
                    if (
                        isinstance(item, list)
                        and len(item) == 3
                        and isinstance(item[0], str)
                        and isinstance(item[1], str)
                        and isinstance(item[2], bool)
                    ):
                        profile = Profile(item[0], item[1], item[2])
                        parsed[profile.id] = profile
                current = _models.get(directory)
                if parsed and (current is None or float(models_at) > current[0]):
                    _models[directory] = (float(models_at), parsed)
            raw_states = entry.get("states")
            if isinstance(raw_states, dict):
                for provider, item in raw_states.items():
                    if (
                        isinstance(provider, str)
                        and isinstance(item, list)
                        and len(item) == 3
                        and isinstance(item[0], (int, float))
                        and isinstance(item[1], bool)
                        and isinstance(item[2], str)
                    ):
                        state_key = (provider, directory)
                        current_state = _states.get(state_key)
                        if current_state is None or float(item[0]) > current_state[0]:
                            _states[state_key] = (float(item[0]), (item[1], item[2]))
        _snapshot_nonces[key] = nonce


def _write_shared_snapshot(directory: str) -> None:
    """Persist non-sensitive model catalogue and readiness status atomically to data root."""
    path = _cache_path()
    if path is None:
        return
    key = str(path)
    with _lock:
        existing = _read_snapshot_file(path) or {}
        directories = (
            dict(existing["directories"])
            if isinstance(existing.get("directories"), dict)
            else {}
        )
        entry = (
            dict(directories[directory])
            if isinstance(directories.get(directory), dict)
            else {}
        )
        cached_models = _models.get(directory)
        if cached_models is not None:
            entry["models_at"] = cached_models[0]
            entry["models"] = [
                [profile.provider, profile.model, profile.images]
                for profile in cached_models[1].values()
            ]
        states_map: dict[str, list] = (
            dict(entry["states"]) if isinstance(entry.get("states"), dict) else {}
        )
        for (provider, state_dir), (ts, (is_ready, detail)) in _states.items():
            if state_dir == directory:
                states_map[provider] = [ts, is_ready, detail]
        entry["states"] = states_map
        directories[directory] = entry
        nonce = secrets.token_hex(12)
        payload = json.dumps(
            {"nonce": nonce, "directories": directories},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(payload.encode("utf-8"))
            os.replace(tmp, path)
            _snapshot_nonces[key] = nonce
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def _catalogue(directory=None, refresh=False):
    directory = str(directory or agent_dir())
    if not refresh:
        _sync_shared_snapshot(directory)
        with _lock:
            cached = _models.get(directory)
            if cached and time.time() - cached[0] < _CACHE_SECONDS:
                return dict(cached[1])
    models = {}
    # `pi --list-models` prints a plain table: provider model context max-out thinking images.
    for line in _ask(["--list-models"], directory).splitlines():
        row = line.split()
        if len(row) != 6 or row[4] not in ("yes", "no") or row[5] not in ("yes", "no"):
            continue
        profile = Profile(row[0], row[1], row[5] == "yes")
        models[profile.id] = profile
    if not models:
        raise Unavailable(
            "Pi 没有可用模型；请在本机运行 pi auth login 登录至少一个服务商"
        )
    with _lock:
        _models[directory] = (time.time(), models)
    _write_shared_snapshot(directory)
    return dict(models)


def catalog(refresh=False) -> dict[str, Profile]:
    return _catalogue(refresh=refresh)


def _check_provider(provider: str, directory: str) -> tuple[bool, str]:
    try:
        data = json.loads(
            _pi(
                ["auth", "check", "--provider", provider, "--json", "--no-refresh"],
                directory,
            ).stdout
        )
    except ValueError:
        data = None
    except Unavailable:
        # One unreachable check must not fail a page that is otherwise fine.
        data = {"status": "not_ready", "reason": "pi_unavailable"}
    if not isinstance(data, dict):
        return (False, "invalid")
    return (
        data.get("status") == "ready",
        data.get("authType") or data.get("reason") or "unknown",
    )


def readiness(providers, refresh=False, directory=None) -> dict[str, tuple[bool, str]]:
    """Provider -> (ready, auth type or reason), as Pi reports it without refreshing anything."""
    directory = str(directory or agent_dir())
    # Callers pass generators: materialise once, the result is keyed by them.
    providers = list(dict.fromkeys(providers))
    if not refresh:
        _sync_shared_snapshot(directory)
    now = time.time()
    with _lock:
        missing = [
            provider
            for provider in providers
            if refresh
            or (provider, directory) not in _states
            or now - _states[provider, directory][0] >= _CACHE_SECONDS
        ]
    if missing:
        if len(missing) == 1:
            checked = {missing[0]: _check_provider(missing[0], directory)}
        else:
            workers = min(_MAX_CHECK_WORKERS, len(missing))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    provider: pool.submit(_check_provider, provider, directory)
                    for provider in missing
                }
                checked = {
                    provider: future.result() for provider, future in futures.items()
                }
        checked_at = time.time()
        with _lock:
            for provider, found in checked.items():
                _states[provider, directory] = (checked_at, found)
        _write_shared_snapshot(directory)
    with _lock:
        return {provider: _states[provider, directory][1] for provider in providers}


def warm(directory=None, *, force: bool = False, max_age: float | None = None) -> bool:
    """Refresh Pi catalogue and provider readiness without raising on transient failures."""
    directory = str(directory or agent_dir())
    should_force = force
    if not should_force and max_age is not None:
        _sync_shared_snapshot(directory)
        with _lock:
            cached = _models.get(directory)
        if cached is None or time.time() - cached[0] >= max_age:
            should_force = True
    try:
        models = _catalogue(directory=directory, refresh=should_force)
        readiness(
            (profile.provider for profile in models.values()),
            refresh=should_force,
            directory=directory,
        )
        return True
    except Unavailable:
        return False


def start_background_refresh(
    interval: float = _CACHE_SECONDS,
    directory=None,
) -> Callable[[], None]:
    """Warm Pi catalogue on startup and refresh silently every `interval` seconds."""
    stop_event = threading.Event()
    # Small slack prevents missing a refresh cycle due to sub-second timer/probe jitter
    # while still deduplicating refreshes across sibling lan/external server processes.
    stale_after = max(0.0, interval - min(5.0, interval * 0.1))

    def loop() -> None:
        warm(directory=directory, force=False)
        while not stop_event.wait(interval):
            warm(directory=directory, max_age=stale_after)

    thread = threading.Thread(target=loop, name="bugpilot-agents-refresh", daemon=True)
    thread.start()

    def stop() -> None:
        stop_event.set()
        thread.join(timeout=2.0)

    return stop


def ready(provider, directory=None) -> tuple[bool, str]:
    return readiness([provider], directory=directory)[provider]


def version() -> str:
    return _ask(["--version"]).strip()


def resolve(active: str) -> Runtime:
    if not active:
        if not _program():
            raise Unavailable("未找到 Pi；请安装 Pi 并确认 pi 与 node 在 PATH 中")
        raise Unavailable("当前未选择修复模型，请在 Agents 页面选择模型")
    if not active.startswith(PREFIX):
        raise Unavailable("当前修复配置已失效，请在 Agents 页面重新选择模型")
    program = _program()
    if not program:
        raise Unavailable("未找到 Pi；请安装 Pi 并确认 pi 与 node 在 PATH 中")
    profile = catalog().get(active)
    if profile is None:
        raise Unavailable(
            f"模型 {active.removeprefix(PREFIX)} 不在 Pi 模型目录中，请在 Agents 页面刷新后重新选择"
        )
    return Runtime(profile, *program, agent_dir=agent_dir())


def settings(
    conn: sqlite3.Connection, update: AgentUpdate | None = None, *, refresh=False
) -> AgentSettings:
    saved = bool(db.setting(conn, "agents"))
    current = config(conn) if saved or update is not None else None
    if update is not None:
        assert current is not None
        changes = update.model_dump(exclude_unset=True)
        if not changes or None in changes.values():
            raise ValueError
        new = AgentConfig.model_validate(current.model_dump() | changes)
        models = catalog()
        if (
            new.active not in models
            or not set(new.favorites) <= models.keys()
            or len(set(new.favorites)) != len(new.favorites)
        ):
            raise ValueError
        if new.active != current.active:
            resolve(new.active)
        if new.interval_minutes != current.interval_minutes:
            schedule.reset(conn, new.interval_minutes)
        db.save_setting(conn, "agents", new.model_dump_json())
        current = new
    models = catalog(refresh=refresh)
    states = readiness(
        (profile.provider for profile in models.values()), refresh=refresh
    )
    if current is None:
        current = AgentConfig(
            active=_default_active(models, states),
            favorites=[],
            interval_minutes=30,
        )
    options = [
        AgentOption(
            id=profile.id,
            cli=CLI,
            provider=profile.provider,
            model=profile.model,
            images=profile.images,
            ready=states[profile.provider][0],
        )
        for profile in models.values()
    ]
    return AgentSettings(
        **current.model_dump(),
        options=options,
        next_scan_at=schedule.next_scan_at(conn, current.interval_minutes),
    )
