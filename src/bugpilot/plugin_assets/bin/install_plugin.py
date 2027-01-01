#!/usr/bin/env python3
"""Cross-platform installer for the portable BugPilot Agent Plugin bundle.

Designed for team members or developers on another computer (Windows, Linux, or macOS)
where the BugPilot server itself is NOT installed:
1. Prompts for the BugPilot server URL (pre-filled from `plugin_server.json`) and the
   user's personal invite code (hidden input), then verifies connectivity against `/api/mcp`.
2. Stores credentials at user-only permissions (`0600` on Unix) under the OS user config
   directory (`~/.config/bugpilot-agent/` or `%APPDATA%\\BugPilotAgent\\`) together with
   a durable copy of the stdio bridge and public LAN root CA (`root.crt`).
3. Installs the BugPilot Plugin (`SKILL.md` + MCP configuration) into detected local
   AI Agent Apps (Antigravity, Claude Code, Claude Desktop, Codex, Cursor, Z Code,
   Kimi Code, MiniMax Code, Qwen Code, Trae, OpenCode, Windsurf, GitHub Copilot).
"""

from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import errno
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import select
import shutil
import ssl
import stat
import sys
import tempfile
from typing import Any, NamedTuple
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

try:
    import termios
    import tty
except ImportError:
    termios = None  # type: ignore[assignment]
    tty = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent
MANAGED_FILE = ".bugpilot-managed.json"
MINIMAX_MANAGED_FILE = "bugpilot-managed.json"
AGENT_PLUGINS_PLUGIN_SCHEMA = (
    "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
)
AGENT_PLUGINS_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
ALL_AGENTS = (
    "antigravity",
    "claude-code",
    "claude-desktop",
    "codex",
    "cursor",
    "zcode",
    "kimi-code",
    "minimax-code",
    "qwen-code",
    "trae",
    "opencode",
    "windsurf",
    "github-copilot",
)
AGENT_LABELS: dict[str, str] = {
    "antigravity": "Antigravity",
    "claude-code": "Claude Code",
    "claude-desktop": "Claude Desktop",
    "codex": "Codex",
    "cursor": "Cursor",
    "zcode": "Z Code",
    "kimi-code": "Kimi Code",
    "minimax-code": "MiniMax Code",
    "qwen-code": "Qwen Code",
    "trae": "Trae",
    "opencode": "OpenCode",
    "windsurf": "Windsurf",
    "github-copilot": "GitHub Copilot",
}


def user_config_dir(
    home: Path | None = None, *, is_windows: bool | None = None
) -> Path:
    win = (os.name == "nt") if is_windows is None else is_windows
    base_home = home or Path.home()
    if win:
        appdata = os.environ.get("APPDATA", "").strip() if home is None else ""
        roaming = Path(appdata) if appdata else (base_home / "AppData" / "Roaming")
        return roaming / "BugPilotAgent"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip() if home is None else ""
    cfg = Path(xdg) if xdg else (base_home / ".config")
    return cfg / "bugpilot-agent"


def normalize_mcp_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
        valid = (
            parsed.hostname
            and parsed.username is None
            and parsed.port != 0
            and not (parsed.query or parsed.fragment or parsed.params)
            and not any(
                c.isspace() or not c.isprintable() or c in "?#\\" for c in cleaned
            )
            and (
                cleaned.startswith("https://")
                or (
                    cleaned.startswith("http://")
                    and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "服务地址须使用 HTTPS（本机回环可用 HTTP），不可带凭据、查询参数或片段"
        )
    if cleaned.endswith("/api/mcp"):
        return cleaned
    if cleaned.endswith("/api"):
        return f"{cleaned}/mcp"
    return f"{cleaned}/api/mcp"


def _bypass_proxy(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host or host in {"127.0.0.1", "localhost", "::1"} or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback
    except ValueError:
        return False


def verify_connection(
    mcp_url: str, code: str, ca_file: Path | None
) -> tuple[bool, str]:
    handlers: list[Any] = []
    if _bypass_proxy(mcp_url):
        handlers.append(ProxyHandler({}))
    if mcp_url.startswith("https://"):
        ctx = ssl.create_default_context()
        if ca_file is not None and ca_file.is_file():
            ctx.load_verify_locations(cafile=str(ca_file))
        handlers.append(HTTPSHandler(context=ctx))
    opener = build_opener(*handlers)
    payload = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}
    ).encode("utf-8")
    req = Request(
        mcp_url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    req.add_unredirected_header("Authorization", f"Bearer {code}")
    try:
        with opener.open(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and "result" in data:
                return True, "连接与邀请码验证通过"
            return False, "服务返回了非预期的响应格式"
    except HTTPError as exc:
        return False, f"鉴权或请求被拒绝（HTTP {exc.code}），请核对服务地址和个人邀请码"
    except (URLError, TimeoutError, OSError, ValueError):
        return False, "无法验证服务，请检查网络、服务地址与证书信任状态"


def _json_bytes(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode()


def _object(raw: bytes, path: Path) -> dict[str, Any]:
    def lossless_float(number: str) -> float:
        # The shared JSON will be serialized again, including other clients' values.
        value = float(number)
        if Decimal(number) != Decimal(str(value)):
            raise ValueError("数值超出可无损写回的精度")
        return value

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("重复的 JSON 键")
        return obj

    try:
        obj = json.loads(
            raw.decode("utf-8"), object_pairs_hook=unique, parse_float=lossless_float
        )
        if isinstance(obj, dict):
            return obj
    except (ValueError, InvalidOperation):
        pass
    raise ValueError(f"配置需为可无损读取且键名唯一的 JSON 对象，已停止修改：{path}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_path(path: Path) -> None:
    """Reject linked parents as well as linked, dangling or non-regular targets."""
    path = path.absolute()
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            # macOS exposes temporary directories under two system aliases.
            if (
                sys.platform == "darwin"
                and part in (Path("/tmp"), Path("/var"))
                and os.readlink(part) == f"private{part}"
            ):
                continue
            raise ValueError(f"路径包含符号链接，已停止修改：{part}")
        if part != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"路径中的目录无效：{part}")


def _read_file(path: Path) -> bytes | None:
    _check_path(path)
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError(f"目标不是普通文件：{path}")
        return path.read_bytes()
    except FileNotFoundError:
        return None


class Changes:
    """Validate the whole selection before writing, then recheck before each mutation."""

    def __init__(self) -> None:
        self.before: dict[Path, bytes | None] = {}
        self.pending: dict[Path, tuple[bytes | None, int, Path | None]] = {}
        self.empty_dirs: set[Path] = set()

    def read(self, path: Path) -> bytes | None:
        if path not in self.before:
            self.before[path] = _read_file(path)
        return self.before[path]

    def set(
        self,
        path: Path,
        data: bytes | None,
        *,
        mode: int = 0o644,
        marker: Path | None = None,
    ) -> None:
        if self.read(path) != data:
            self.pending[path] = data, mode, marker

    def _check(self, path: Path) -> None:
        if _read_file(path) != self.before[path]:
            raise ValueError(f"文件在操作期间发生变化，已停止修改：{path}")

    def apply(self) -> None:
        for path in self.before:
            self._check(path)
        try:
            self._apply()
        except OSError as exc:
            raise OSError(
                f"写入中断，部分文件可能已更新（{exc}）。请核对并备份冲突项，"
                "只移开确认属于本次操作的残留文件或配置项，再重试。"
            ) from exc

    def _apply(self) -> None:
        for path, (data, mode, marker) in self.pending.items():
            if data is None:
                if marker is not None:
                    self._check(marker)
                self._check(path)
                path.unlink()
                continue
            _check_path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            _check_path(path)
            fd, tmp_name = tempfile.mkstemp(prefix=".bugpilot-", dir=path.parent)
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                if os.name != "nt":
                    os.chmod(tmp, mode)
                if marker is not None:
                    self._check(marker)
                self._check(path)
                if self.before[path] is None:
                    os.link(tmp, path)  # A concurrent creator must win.
                else:
                    os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        for folder in sorted(self.empty_dirs, key=lambda p: len(p.parts), reverse=True):
            _check_path(folder)
            try:
                folder.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT):
                    raise


def _managed_files(
    changes: Changes,
    root: Path,
    files: dict[str, bytes] | None,
    expected: set[str],
    *,
    marker_name: str = MANAGED_FILE,
    version: str = "",
) -> bool:
    """Only operate on the exact, built-in file set, never paths supplied by a marker."""
    marker = root / marker_name
    raw = changes.read(marker)
    if raw is None:
        if files is None:
            return False
        if root.exists():
            raise ValueError(f"同名目录无 BugPilot 受管记录，已保留：{root}")
    else:
        manifest = _object(raw, marker)
        hashes = manifest.get("files")
        # Host manifests have always included a version. Portable ones omit it.
        if (
            manifest.get("owner") != "bugpilot"
            or manifest.keys()
            != ({"owner", "files", "version"} if version else {"owner", "files"})
            or (version and not isinstance(manifest.get("version"), str))
            or not isinstance(hashes, dict)
            or hashes.keys() != expected
        ):
            raise ValueError(f"无法确认受管目录归属，已保留：{root}")
        for name in expected:
            data = changes.read(root / name)
            if data is None or _sha256(data) != hashes[name]:
                raise ValueError(f"受管文件已更改或缺失，已保留：{root / name}")

    if files is None:
        for name in expected:
            path = root / name
            changes.set(path, None, marker=marker)
            for folder in path.parents:
                changes.empty_dirs.add(folder)
                if folder == root:
                    break
        changes.set(marker, None)
    else:
        if files.keys() != expected:
            raise ValueError(f"插件包文件不完整：{root}")
        for name, data in files.items():
            if raw is None and changes.read(root / name) is not None:
                raise ValueError(f"同名文件已存在，已保留：{root / name}")
            changes.set(
                root / name,
                data,
                mode=0o755 if name == "bin/launch_mcp.py" else 0o644,
                marker=marker,
            )
        manifest = {
            "owner": "bugpilot",
            "files": {name: _sha256(data) for name, data in files.items()},
        }
        if version:
            manifest["version"] = version
        changes.set(marker, _json_bytes(manifest))
    return True


def change_skills(
    changes: Changes, root: Path, *, version: str = "", uninstall: bool = False
) -> list[str]:
    names = ("bugpilot", "bugpilot-onboard") if version else ("bugpilot",)
    updated = []
    for name in names:
        files = (
            None
            if uninstall
            else {"SKILL.md": (BUNDLE_ROOT / "skills" / name / "SKILL.md").read_bytes()}
        )
        if _managed_files(changes, root / name, files, {"SKILL.md"}, version=version):
            updated.append(name)
    return updated


def _change_mcp(
    changes: Changes,
    config: Path,
    entry: dict[str, Any] | None,
    *,
    zcode: bool,
    host: bool,
    tracked: bool,
) -> bool:
    # Store ownership outside client JSON. Strict MCP schemas reject custom keys.
    marker = config.with_name(f".{config.name.lstrip('.')}.bugpilot-managed.json")
    previous = changes.read(marker)
    if previous is None and entry is None and not tracked:
        return False
    raw = changes.read(config)
    obj = {} if raw is None else _object(raw, config)
    keys = ("mcp", "servers") if zcode else ("mcpServers",)
    servers = obj
    for key in keys:
        servers = servers.setdefault(key, {})
        if not isinstance(servers, dict):
            raise ValueError(f"配置中的 {'.'.join(keys)} 必须为 JSON 对象：{config}")

    def receipt() -> dict[str, str]:
        canonical = json.dumps(
            servers["bugpilot"], sort_keys=True, allow_nan=False
        ).encode()
        return {
            "owner": "bugpilot",
            "mode": "host" if host else "portable",
            "config": config.name,
            "key": ".".join((*keys, "bugpilot")),
            "sha256": _sha256(canonical),
        }

    if previous is not None:
        if "bugpilot" not in servers or _object(previous, marker) != receipt():
            raise ValueError(f"BugPilot MCP 条目已更改或归属不明，已保留：{config}")
    elif "bugpilot" in servers:
        raise ValueError(f"已有同名 bugpilot MCP 条目且无受管记录，已保留：{config}")
    elif entry is None:
        # A shared client can be recorded before publishing its first MCP.
        # With neither entry nor receipt, there is no reference left to remove.
        return True

    if entry is None:
        del servers["bugpilot"]
    else:
        servers["bugpilot"] = (
            {"type": "stdio", **entry, "enabled": True} if zcode else entry
        )
        if previous is not None and _object(previous, marker) == receipt():
            return True
    changes.set(config, _json_bytes(obj), mode=0o600, marker=marker)
    changes.set(marker, None if entry is None else _json_bytes(receipt()), mode=0o600)
    return True


def _claude_desktop_config(home: Path, *, is_windows: bool, is_macos: bool) -> Path:
    if is_windows:
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else (home / "AppData" / "Roaming")
        return base / "Claude" / "claude_desktop_config.json"
    if is_macos:
        return (
            home
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (home / ".config")
    return base / "Claude" / "claude_desktop_config.json"


def _opencode_dir(home: Path, *, is_windows: bool) -> Path:
    if not is_windows:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg:
            return Path(xdg) / "opencode"
    return home / ".config" / "opencode"


class AgentPaths(NamedTuple):
    detected: bool
    skills: tuple[Path, ...] = ()
    config: Path | None = None
    plugin: Path | None = None

    @property
    def target(self) -> Path:
        if self.plugin is not None:
            return self.plugin
        if self.skills:
            return self.skills[0]
        assert self.config is not None
        return self.config


def agent_paths(
    home: Path,
    *,
    desktop: Path | None = None,
    opencode: Path | None = None,
) -> dict[str, AgentPaths]:
    win = os.name == "nt"
    desktop = desktop or _claude_desktop_config(
        home, is_windows=win, is_macos=sys.platform == "darwin"
    )
    opencode = opencode or _opencode_dir(home, is_windows=win)
    kimi = home / ".kimi-code"
    legacy = home / ".kimi"
    if not kimi.is_dir() and legacy.is_dir():
        kimi = legacy
    trae = tuple(
        root / "skills" for root in (home / ".trae", home / ".trae-cn") if root.is_dir()
    )
    windsurf = home / ".codeium/windsurf"
    return {
        "antigravity": AgentPaths(
            (home / ".gemini").is_dir(), plugin=home / ".gemini/config/plugins/bugpilot"
        ),
        "claude-code": AgentPaths(
            (home / ".claude").is_dir() or (home / ".claude.json").is_file(),
            (home / ".claude/skills",),
            home / ".claude.json",
        ),
        "claude-desktop": AgentPaths(desktop.parent.is_dir(), config=desktop),
        "codex": AgentPaths((home / ".codex").is_dir(), (home / ".codex/skills",)),
        "cursor": AgentPaths(
            (home / ".cursor").is_dir(),
            (home / ".cursor/skills",),
            home / ".cursor/mcp.json",
        ),
        "zcode": AgentPaths(
            (home / ".zcode").is_dir(),
            (home / ".zcode/skills",),
            home / ".zcode/cli/config.json",
        ),
        "kimi-code": AgentPaths(
            kimi.is_dir(),
            (kimi / "skills",),
            None if kimi == legacy else kimi / "mcp.json",
        ),
        "minimax-code": AgentPaths(
            (home / ".minimax").is_dir() or (home / ".minimax-code").is_dir(),
            plugin=home / ".minimax/plugins/bugpilot",
        ),
        "qwen-code": AgentPaths(
            (home / ".qwen").is_dir(),
            (home / ".qwen/skills",),
            home / ".qwen/settings.json",
        ),
        "trae": AgentPaths(bool(trae), trae or (home / ".trae/skills",)),
        "opencode": AgentPaths(opencode.is_dir(), (opencode / "skills",)),
        "windsurf": AgentPaths(
            windsurf.is_dir(), (windsurf / "skills",), windsurf / "mcp_config.json"
        ),
        "github-copilot": AgentPaths(
            (home / ".copilot").is_dir(), (home / ".copilot/skills",)
        ),
    }


def detect_agents(home: Path | None = None) -> dict[str, bool]:
    return {
        name: paths.detected for name, paths in agent_paths(home or Path.home()).items()
    }


def _change_plugin(
    changes: Changes,
    root: Path,
    agent: str,
    entry: dict[str, Any] | None,
    *,
    version: str,
    launcher: bytes | None,
    windows: bool,
) -> bool:
    minimax = agent == "minimax-code"
    expected = {"plugin.json", "skills/bugpilot/SKILL.md"}
    if version:
        expected.add("skills/bugpilot-onboard/SKILL.md")
    if minimax:
        expected.add("mcp.json")
        if version:
            expected.add("bin/launch_mcp.py")
    else:
        expected.update(("assets/logo.svg", "mcp_config.json"))
    files = None
    if entry is not None:
        files = {
            rel: (BUNDLE_ROOT / rel).read_bytes()
            for rel in sorted(expected)
            if rel.startswith(("skills/", "assets/"))
        }
        if minimax:
            manifest = json.loads(
                (BUNDLE_ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8")
            )
            files["plugin.json"] = _json_bytes(
                {
                    "$schema": AGENT_PLUGINS_PLUGIN_SCHEMA,
                    "name": "bugpilot",
                    "version": version or manifest["version"],
                    "description": manifest["description"],
                    "author": {"name": "BugPilot"},
                }
            )
            if version:
                assert launcher is not None
                files["bin/launch_mcp.py"] = launcher
            bare_py = (
                ("py" if shutil.which("py") else "python") if windows else "python3"
            )
            files["mcp.json"] = _json_bytes(
                {
                    "$schema": AGENT_PLUGINS_MCP_SCHEMA,
                    "mcpServers": {
                        "bugpilot": {
                            "type": "stdio",
                            "command": bare_py,
                            "args": ["${PLUGIN_ROOT}/bin/launch_mcp.py"]
                            if version
                            else entry["args"],
                            "env": {"PYTHONUTF8": "1"},
                        }
                    },
                }
            )
        else:
            manifest = json.loads(
                (BUNDLE_ROOT / "plugin.json").read_text(encoding="utf-8")
            )
            if version:
                manifest["version"] = version
            files["plugin.json"] = _json_bytes(manifest)
            files["mcp_config.json"] = _json_bytes({"mcpServers": {"bugpilot": entry}})
    return _managed_files(
        changes,
        root,
        files,
        expected,
        version=version,
        marker_name=MINIMAX_MANAGED_FILE if minimax else MANAGED_FILE,
    )


def change_agent(
    changes: Changes,
    agent: str,
    paths: AgentPaths,
    entry: dict[str, Any] | None,
    *,
    version: str = "",
    launcher: bytes | None = None,
    windows: bool = os.name == "nt",
    tracked: bool = False,
) -> bool:
    if paths.plugin is not None:
        return _change_plugin(
            changes,
            paths.plugin,
            agent,
            entry,
            version=version,
            launcher=launcher,
            windows=windows,
        )
    updated = False
    if paths.config is not None:
        updated = _change_mcp(
            changes,
            paths.config,
            entry,
            zcode=agent == "zcode",
            host=bool(version),
            tracked=tracked,
        )
    roots = paths.skills
    if agent == "kimi-code" and entry is None and paths.config is not None:
        roots += (paths.config.parent.parent / ".kimi/skills",)
    for root in roots:
        if change_skills(changes, root, version=version, uninstall=entry is None):
            updated = True
    return updated


def installed(agent: str, paths: AgentPaths, *, version: str = "") -> bool:
    try:
        return change_agent(Changes(), agent, paths, None, version=version)
    except (OSError, ValueError):
        return False


def install_to_agents(
    bridge_script: Path,
    selected: list[str],
    *,
    home: Path | None = None,
    changes: Changes | None = None,
) -> list[str]:
    plan = changes or Changes()
    paths = agent_paths(home or Path.home())
    python_cmd = sys.executable or ("python" if os.name == "nt" else "python3")
    entry = {
        "command": python_cmd,
        "args": [str(bridge_script)],
        "env": {"PYTHONUTF8": "1"},
    }
    result = []
    if changes is None and bridge_script.parts[-3:] == Path(_BRIDGE).parts:
        runtime = Runtime(plan, bridge_script.parents[2])
        if runtime.files:
            runtime._save(runtime.files, runtime.clients.union(selected))
    for name in selected:
        change_agent(plan, name, paths[name], entry)
        result.append(f"{name} ({paths[name].target})")
    if changes is None:
        plan.apply()
    return result


def uninstall_from_agents(
    selected: list[str],
    *,
    home: Path | None = None,
    changes: Changes | None = None,
    remove_credentials: bool = False,
) -> list[str]:
    plan = changes or Changes()
    paths = agent_paths(home or Path.home())
    cfg = user_config_dir(home)
    runtime = (
        Runtime(plan, cfg)
        if remove_credentials or (cfg / MANAGED_FILE).exists()
        else None
    )
    removed = []
    for name in selected:
        tracked = runtime is not None and name in runtime.clients
        if change_agent(plan, name, paths[name], None, tracked=tracked):
            removed.append(name)
    if runtime is not None:
        runtime.detach(removed, remove_credentials=remove_credentials)
    if changes is None:
        plan.apply()
    return removed


_BRIDGE = "runtime/bin/bugpilot_mcp_bridge.py"
_RUNTIME_FILES = {
    _BRIDGE,
    "runtime/plugin_server.json",
    "runtime/tools_catalog.json",
    "runtime/cert/bugpilot-root-ca.crt",
    "credentials.json",
}


class Runtime:
    """One bridge and credential file are shared by all portable clients."""

    def __init__(self, changes: Changes, root: Path) -> None:
        self.root = root
        self.plan = changes
        self.marker = root / MANAGED_FILE
        self.clients: set[str] = set()
        self.files: dict[str, bytes] = {}
        raw = changes.read(self.marker)
        if raw is not None:
            data = _object(raw, self.marker)
            clients = data.get("clients")
            hashes = data.get("files")
            if (
                data.get("owner") != "bugpilot"
                or data.keys() != {"owner", "clients", "files"}
                or not isinstance(clients, list)
                or not all(name in ALL_AGENTS for name in clients)
                or not isinstance(hashes, dict)
                or not {"credentials.json", _BRIDGE} <= hashes.keys() <= _RUNTIME_FILES
            ):
                raise ValueError(f"无法确认共享配置归属，已保留：{root}")
            self.clients = set(clients)
        else:
            hashes = {}
        for name in _RUNTIME_FILES:
            content = changes.read(root / name)
            if name == "credentials.json" and content is not None:
                permissions = (root / name).lstat()
                if permissions.st_nlink != 1:
                    raise ValueError("共享凭据存在硬链接，请先核对文件")
                if os.name != "nt" and (
                    permissions.st_uid != os.getuid() or permissions.st_mode & 0o077
                ):
                    raise ValueError(
                        "共享凭据应归当前用户所有且权限为 0600，请先核对文件权限"
                    )
            if content is None and name not in hashes:
                continue
            if content is None or _sha256(content) != hashes.get(name):
                raise ValueError(
                    f"共享文件无受管记录、已更改或缺失，已保留：{root / name}"
                )
            self.files[name] = content

    def credentials(self) -> dict[str, Any]:
        raw = self.files.get("credentials.json")
        return _object(raw, self.root / "credentials.json") if raw is not None else {}

    def _save(self, files: dict[str, bytes], clients: set[str]) -> None:
        for name in sorted(self.files.keys() | files.keys()):
            self.plan.set(
                self.root / name, files.get(name), mode=0o600, marker=self.marker
            )
        manifest = {
            "owner": "bugpilot",
            "clients": sorted(clients),
            "files": {name: _sha256(data) for name, data in sorted(files.items())},
        }
        self.plan.set(self.marker, _json_bytes(manifest) if files else None, mode=0o600)

    def stage(
        self, url: str, code: str, selected: list[str], *, update_credentials: bool
    ) -> Path:
        creds = _json_bytes({"url": url, "code": code})
        if (
            self.files
            and self.files["credentials.json"] != creds
            and not update_credentials
        ):
            raise ValueError(
                "共享凭据已存在。如需更换，请选中所有已接入的助手并显式使用 --update-credentials。"
            )
        files = {"credentials.json": creds}
        for name in sorted(_RUNTIME_FILES - {"credentials.json"}):
            src = BUNDLE_ROOT / name.removeprefix("runtime/")
            if name == _BRIDGE or src.is_file():
                files[name] = src.read_bytes()
        if self.clients.difference(selected) and files != self.files:
            raise ValueError(
                "其他助手仍使用此桥接器和凭据，请选中所有已接入的助手后再更新。"
            )
        self._save(files, self.clients.union(selected))
        return self.root / _BRIDGE

    def detach(self, removed: list[str], *, remove_credentials: bool) -> None:
        remaining = self.clients.difference(removed)
        if remove_credentials:
            if remaining:
                raise ValueError("其他助手仍使用共享凭据，请先移除其插件。")
            self._save({}, set())
            for name in self.files:
                for path in (self.root / name).parents:
                    self.plan.empty_dirs.add(path)
                    if path == self.root:
                        break
        elif removed and self.files:
            self._save(self.files, remaining)


def stage_runtime(cfg_dir: Path, url: str, code: str) -> Path:
    plan = Changes()
    bridge = Runtime(plan, cfg_dir).stage(url, code, [], update_credentials=False)
    plan.apply()
    return bridge


def _read_raw_key_posix(fd: int) -> str:
    ch = os.read(fd, 1)
    if not ch:
        return "eof"
    if ch == b"\x03":
        return "ctrl_c"
    if ch == b"\x04":
        return "eof"
    if ch in (b"\r", b"\n"):
        return "enter"
    if ch == b"\x1b":
        ready, _, _ = select.select([fd], [], [], 0.04)
        if not ready:
            return "esc"
        seq = os.read(fd, 1)
        if seq in (b"[", b"O"):
            ready2, _, _ = select.select([fd], [], [], 0.04)
            if ready2:
                code = os.read(fd, 1)
                return {b"A": "up", b"B": "down"}.get(code, "esc")
        return "esc"
    return ch.decode("utf-8", "ignore")


def _read_raw_key_win() -> str:
    assert msvcrt is not None
    ch = msvcrt.getwch()
    if ch == "\x03":
        return "ctrl_c"
    if ch in ("\r", "\n"):
        return "enter"
    if ch == "\x1b":
        return "esc"
    if ch in ("\x00", "\xe0"):
        nxt = msvcrt.getwch()
        return {"H": "up", "P": "down"}.get(nxt, "")
    return ch


def _has_tty_fd(stream) -> bool:
    try:
        return os.isatty(stream.fileno())
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def _can_prompt() -> bool:
    # Line prompts and getpass need visible output just as raw input does.
    return (
        sys.stdin.isatty()
        and sys.stdout.isatty()
        and (not _has_tty_fd(sys.stdin) or _has_tty_fd(sys.stdout))
    )


def interactive_multiselect(
    title: str,
    detected: dict[str, bool],
    installed_map: dict[str, bool] | None = None,
) -> list[str] | None:
    """npx-style Space-to-toggle + Enter-to-confirm selector across macOS, Linux, and Windows."""
    if not _can_prompt():
        return None
    any_det = any(detected.values())
    ordered = sorted(ALL_AGENTS, key=lambda a: not detected.get(a, False))
    enabled_set = {a for a in ordered if (detected.get(a, False) or not any_det)}
    selected: set[str] = set()
    index = next((i for i, a in enumerate(ordered) if a in enabled_set), 0)

    def move(cur: int, delta: int) -> int:
        total = len(ordered)
        pos = cur
        for _ in range(total):
            pos = (pos + delta) % total
            if ordered[pos] in enabled_set:
                return pos
        return cur

    use_color = (
        not bool(os.environ.get("NO_COLOR")) and os.environ.get("TERM") != "dumb"
    )
    if os.name == "nt":
        os.system("")

    def c(text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if use_color else text

    real_tty = _has_tty_fd(sys.stdin) and _has_tty_fd(sys.stdout)
    can_posix_raw = (
        os.name != "nt" and real_tty and tty is not None and termios is not None
    )
    can_win_raw = os.name == "nt" and real_tty and msvcrt is not None
    if can_posix_raw and termios is not None:
        try:
            termios.tcgetattr(sys.stdin.fileno())
            termios.tcgetattr(sys.stdout.fileno())
        except (OSError, ValueError, AttributeError, termios.error):
            can_posix_raw = False
    if not (can_posix_raw or can_win_raw):
        print(title)
        avail = [a for a in ordered if a in enabled_set]
        for idx, agent_id in enumerate(avail, 1):
            parts = ["已检测到" if detected.get(agent_id) else "未检测到"]
            if installed_map and installed_map.get(agent_id):
                parts.append("已安装")
            print(f"  [ ] {idx}. {AGENT_LABELS[agent_id]:16s} ({' / '.join(parts)})")
        raw = (
            input("请输入目标序号（逗号分隔，如 1,2；输入 a 全选；q 取消）: ")
            .strip()
            .lower()
        )
        if raw in ("q", "quit", "exit"):
            return None
        if raw == "a":
            return avail
        if not raw:
            return []
        picked: list[str] = []
        for part in raw.replace("，", ",").split(","):
            tok = part.strip()
            if tok.isdigit() and 1 <= int(tok) <= len(avail):
                val = avail[int(tok) - 1]
                if val not in picked:
                    picked.append(val)
        return picked

    drawn = 0

    def erase(n: int) -> None:
        if n <= 0:
            return
        if n > 1:
            sys.stdout.write(f"\033[{n - 1}A")
        sys.stdout.write("\r\033[J")
        sys.stdout.flush()

    def render() -> list[str]:
        lines = [
            f"{c('◆', '33')}  {c(title, '1')}  {c('↑↓ 移动 · 空格 勾选 · a 全选 · Enter 确认 · Esc 取消', '2')}"
        ]
        rail = c("│", "2")
        for i, agent_id in enumerate(ordered):
            is_cur = i == index
            is_on = agent_id in selected
            is_en = agent_id in enabled_set
            cursor = c("›", "33") if is_cur else " "
            box = c("[✓]", "32") if is_on else c("[ ]", "2")
            lbl = f"{AGENT_LABELS[agent_id]:16s}"
            tag_text = "已检测到" if detected.get(agent_id) else "未检测到"
            if installed_map and installed_map.get(agent_id):
                tag_text += " · 已安装"
            tag = c(
                tag_text, "32" if installed_map and installed_map.get(agent_id) else "2"
            )
            if not is_en:
                lbl_s = c(lbl, "2")
            elif is_cur:
                lbl_s = c(lbl, "1;36")
            else:
                lbl_s = lbl
            lines.append(f"{rail}  {cursor} {box} {lbl_s}  {tag}")
        lines.append(c("└", "2"))
        return lines

    cancelled = False
    fd = sys.stdin.fileno() if can_posix_raw else -1
    old_attrs = termios.tcgetattr(fd) if can_posix_raw and termios is not None else None
    try:
        sys.stdout.write("\033[?25l")
        sys.stdout.flush()
        if can_posix_raw and tty is not None:
            tty.setcbreak(fd)
        while True:
            if drawn:
                erase(drawn)
            out_lines = render()
            sys.stdout.write("\n".join(out_lines))
            sys.stdout.flush()
            drawn = len(out_lines)

            key = _read_raw_key_posix(fd) if can_posix_raw else _read_raw_key_win()
            if key in ("up", "k"):
                index = move(index, -1)
            elif key in ("down", "j"):
                index = move(index, 1)
            elif key == " ":
                cur_id = ordered[index]
                if cur_id in enabled_set:
                    if cur_id in selected:
                        selected.remove(cur_id)
                    else:
                        selected.add(cur_id)
            elif key in ("a", "A"):
                if selected == enabled_set:
                    selected.clear()
                else:
                    selected = set(enabled_set)
            elif key == "enter":
                break
            elif key == "ctrl_c":
                raise KeyboardInterrupt
            elif key == "eof":
                raise EOFError
            elif key in ("esc", "q", "Q"):
                cancelled = True
                break
    finally:
        if can_posix_raw and termios is not None and old_attrs is not None:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        if drawn:
            erase(drawn)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()

    if cancelled:
        print(f"{c('◇', '2')}  {c(title, '2')}  {c('· 已取消', '2')}")
        return None
    chosen = [a for a in ordered if a in selected]
    summary = "、".join(AGENT_LABELS[a] for a in chosen) if chosen else "无"
    print(f"{c('◇', '32')}  {c(title, '1')}  {c('›', '2')}  {c(summary, '36')}")
    return chosen


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="安装或移除 BugPilot 跨平台 AI 助手插件", allow_abbrev=False
    )
    ap.add_argument(
        "--url", default="", help="BugPilot 服务地址（如 https://192.168.1.20:8443）"
    )
    ap.add_argument(
        "--code",
        default="",
        help="个人邀请码（建议省略，在交互终端隐藏输入或使用 BUGPILOT_CODE）",
    )
    ap.add_argument(
        "--agent",
        action="append",
        choices=ALL_AGENTS,
        default=[],
        help="指定目标 AI 助手（省略则在交互终端使用空格键勾选）",
    )
    ap.add_argument(
        "-a",
        "--all",
        dest="all_detected",
        action="store_true",
        help="直接安装到本机已检测到的全部 AI 助手，跳过交互勾选",
    )
    ap.add_argument(
        "--path",
        type=Path,
        default=None,
        help="将 SKILL.md 同步到指定自定义技能目录（配合 --uninstall 移除）",
    )
    ap.add_argument("--list", action="store_true", help="仅列出本机检测到的 AI 助手")
    ap.add_argument(
        "--uninstall",
        action="store_true",
        help="移除选定的受管插件（默认保留共享凭据）",
    )
    ap.add_argument("--skip-verify", action="store_true", help="跳过在线连通性验证")
    ap.add_argument("--no-input", action="store_true", help="非交互模式")

    ap.add_argument(
        "--remove-credentials",
        action="store_true",
        help="在最后一个助手卸载后同时清理受管凭据和桥接器",
    )
    ap.add_argument(
        "--update-credentials",
        action="store_true",
        help="明确更换所有已接入助手的共享凭据",
    )
    ns = ap.parse_args(argv)
    try:
        return _run(ns)
    except (OSError, ValueError) as exc:
        print(f"操作失败：{exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n已取消操作。", file=sys.stderr)
        return 130


def _run(ns: argparse.Namespace) -> int:
    if ns.list:
        paths_map = agent_paths(Path.home())
        for name, target in paths_map.items():
            mark = "已检测到" if target.detected else "未检测到"
            if installed(name, target):
                mark += " · 已安装"
            print(f"  {AGENT_LABELS[name]:16s} ({name:14s}) {mark}")
        return 0

    interactive = not ns.no_input and _can_prompt()
    if ns.remove_credentials and (not ns.uninstall or ns.path is not None):
        raise ValueError("--remove-credentials 只能用于卸载 AI 助手插件。")
    if ns.update_credentials and (ns.uninstall or ns.path is not None):
        raise ValueError("--update-credentials 只能用于安装或更新 AI 助手插件。")
    if not ns.agent and not ns.all_detected and ns.path is None and not interactive:
        raise ValueError("非交互模式必须指定 --agent、--all 或 --path。")
    plan = Changes()
    if ns.path is not None:
        custom = ns.path.expanduser().absolute()
        names = change_skills(plan, custom, uninstall=ns.uninstall)
        if not ns.agent and not ns.all_detected:
            plan.apply()
            if ns.uninstall:
                msg = str(custom / "bugpilot") if names else "无受管条目"
                print(f"已从自定义目录清理 BugPilot Skill：{msg}")
            else:
                print(f"✓ 已安装 BugPilot Skill 至：{custom / 'bugpilot'}")
            return 0

    if ns.agent:
        targets = list(dict.fromkeys(ns.agent))
    else:
        paths_map = agent_paths(Path.home())
        installed_map = {
            name: installed(name, paths) for name, paths in paths_map.items()
        }
        if ns.uninstall:
            detected = installed_map
        else:
            detected = {name: paths.detected for name, paths in paths_map.items()}
        if ns.all_detected:
            targets = [name for name, present in detected.items() if present]
        else:
            if ns.uninstall and not any(detected.values()):
                print("当前未检测到已安装的受管 BugPilot 插件条目。")
                return 0
            verb = "移除" if ns.uninstall else "接入"
            picked = interactive_multiselect(
                f"选择要{verb} BugPilot 插件的 AI 助手",
                detected,
                installed_map=installed_map,
            )
            if not picked:
                print("未勾选任何 AI 助手，未做更改。")
                return 0
            targets = picked

    cfg_dir = user_config_dir()
    if ns.uninstall:
        removed = uninstall_from_agents(
            targets, changes=plan, remove_credentials=ns.remove_credentials
        )
        plan.apply()
        print(
            "已清理 BugPilot 插件配置："
            + ("、".join(removed) if removed else "无已安装项")
        )
        return 0

    if not targets:
        print("未检测到已安装的 AI 助手，请用 --agent 指定目标。", file=sys.stderr)
        return 1
    runtime = Runtime(plan, cfg_dir)
    meta = BUNDLE_ROOT / "plugin_server.json"
    bundled = _object(meta.read_bytes(), meta) if meta.is_file() else {}
    saved = runtime.credentials()
    default_url = (
        ns.url
        or os.environ.get("BUGPILOT_URL", "").strip()
        or str(saved.get("url") or "").strip()
        or str(bundled.get("base_url") or "").strip()
    )
    if not ns.url and interactive:
        prompt = (
            f"BugPilot 服务地址 [{default_url}]: "
            if default_url
            else "BugPilot 服务地址: "
        )
        default_url = input(prompt).strip() or default_url
    mcp_url = normalize_mcp_url(default_url)
    if not mcp_url:
        print(
            "错误：缺少 BugPilot 服务地址（请传 --url 或在交互终端输入）。",
            file=sys.stderr,
        )
        return 2

    code = ns.code or os.environ.get("BUGPILOT_CODE", "").strip()
    # Never send a previously saved invite code to a different endpoint.
    saved_code = str(saved.get("code") or "") if mcp_url == saved.get("url") else ""
    if not code and interactive:
        hint = "（直接回车沿用已保存的邀请码）" if saved_code else ""
        code = getpass.getpass(f"请输入你的 BugPilot 个人邀请码{hint}: ").strip()
    code = code or saved_code
    if code and (not code.isascii() or not code.isprintable()):
        raise ValueError("个人邀请码格式无效，请重新核对")
    if not code:
        print(
            "错误：缺少个人邀请码（请在交互终端输入或通过 BUGPILOT_CODE 传入）。",
            file=sys.stderr,
        )
        return 2
    # Publish the shared client list before any client can reference the bridge.
    bridge = runtime.stage(
        mcp_url, code, targets, update_credentials=ns.update_credentials
    )
    result = install_to_agents(bridge, targets, changes=plan)
    ca_file = BUNDLE_ROOT / "cert" / "bugpilot-root-ca.crt"
    if not ns.skip_verify:
        ok, msg = verify_connection(
            mcp_url, code, ca_file if ca_file.is_file() else None
        )
        if not ok:
            print(f"连接验证未通过：{msg}", file=sys.stderr)
            return 1
        print(f"✓ {msg}")

    plan.apply()
    print("✓ 已安装 BugPilot 插件至：" + "、".join(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
