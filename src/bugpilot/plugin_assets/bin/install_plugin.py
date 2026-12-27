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
import getpass
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import select
import shutil
import ssl
import sys
import tempfile
from typing import Any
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
            "Authorization": f"Bearer {code}",
        },
    )
    try:
        with opener.open(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and "result" in data:
                return True, "连接与邀请码验证通过"
            return False, "服务返回了非预期的响应格式"
    except HTTPError as exc:
        detail = ""
        try:
            body = json.loads(exc.read().decode("utf-8"))
            if isinstance(body, dict):
                detail = str(body.get("detail") or "")
        except Exception:
            detail = ""
        return False, f"鉴权或请求被拒绝（{detail or f'HTTP {exc.code}'}）"
    except (URLError, TimeoutError, OSError) as exc:
        return False, f"无法连接 {mcp_url}（{getattr(exc, 'reason', exc)}）"


def _write_atomic(target: Path, content: bytes, *, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(prefix=".bugpilot-", dir=target.parent)
    tmp = Path(tmp_str)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        if os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _merge_mcp_json(config_file: Path, server_entry: dict[str, Any]) -> None:
    existing: dict[str, Any] = {}
    if config_file.is_file():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except ValueError as exc:
            raise RuntimeError(
                f"配置文件不是合法的 JSON，已跳过修改：{config_file}"
            ) from exc
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers["bugpilot"] = server_entry
    existing["mcpServers"] = servers
    _write_atomic(
        config_file,
        (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )


def _remove_mcp_json(config_file: Path) -> bool:
    if not config_file.is_file():
        return False
    try:
        existing = json.loads(config_file.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if not isinstance(existing, dict):
        return False
    servers = existing.get("mcpServers")
    if not isinstance(servers, dict) or "bugpilot" not in servers:
        return False
    servers.pop("bugpilot", None)
    _write_atomic(
        config_file,
        (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    return True


def _merge_zcode_mcp_json(config_file: Path, server_entry: dict[str, Any]) -> None:
    existing: dict[str, Any] = {}
    if config_file.is_file():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except ValueError as exc:
            raise RuntimeError(
                f"Z Code 配置文件不是合法的 JSON：{config_file}"
            ) from exc
    mcp_obj = existing.get("mcp")
    if not isinstance(mcp_obj, dict):
        mcp_obj = {}
    servers = mcp_obj.get("servers")
    if not isinstance(servers, dict):
        servers = {}
    servers["bugpilot"] = {
        "type": "stdio",
        "command": server_entry["command"],
        "args": server_entry.get("args", []),
        "enabled": True,
    }
    mcp_obj["servers"] = servers
    existing["mcp"] = mcp_obj
    _write_atomic(
        config_file,
        (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )


def _remove_zcode_mcp_json(config_file: Path) -> bool:
    if not config_file.is_file():
        return False
    try:
        existing = json.loads(config_file.read_text(encoding="utf-8"))
    except ValueError:
        return False
    if not isinstance(existing, dict):
        return False
    mcp_obj = existing.get("mcp")
    servers = mcp_obj.get("servers") if isinstance(mcp_obj, dict) else None
    if not isinstance(servers, dict) or "bugpilot" not in servers:
        return False
    servers.pop("bugpilot", None)
    _write_atomic(
        config_file,
        (json.dumps(existing, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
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


def detect_agents(home: Path | None = None) -> dict[str, bool]:
    h = home or Path.home()
    is_win = os.name == "nt"
    is_mac = sys.platform == "darwin"
    cd_cfg = _claude_desktop_config(h, is_windows=is_win, is_macos=is_mac)
    oc_dir = _opencode_dir(h, is_windows=is_win)
    return {
        "antigravity": (h / ".gemini").is_dir(),
        "claude-code": (h / ".claude").is_dir() or (h / ".claude.json").is_file(),
        "claude-desktop": cd_cfg.parent.is_dir(),
        "codex": (h / ".codex").is_dir(),
        "cursor": (h / ".cursor").is_dir(),
        "zcode": (h / ".zcode").is_dir(),
        "kimi-code": (h / ".kimi-code").is_dir() or (h / ".kimi").is_dir(),
        "minimax-code": (h / ".minimax").is_dir() or (h / ".minimax-code").is_dir(),
        "qwen-code": (h / ".qwen").is_dir(),
        "trae": (h / ".trae").is_dir() or (h / ".trae-cn").is_dir(),
        "opencode": oc_dir.is_dir(),
        "windsurf": (h / ".codeium" / "windsurf").is_dir(),
        "github-copilot": (h / ".copilot").is_dir(),
    }


def stage_runtime(cfg_dir: Path, url: str, code: str) -> Path:
    runtime = cfg_dir / "runtime"
    (runtime / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(
        BUNDLE_ROOT / "bin" / "bugpilot_mcp_bridge.py",
        runtime / "bin" / "bugpilot_mcp_bridge.py",
    )
    for extra in ("plugin_server.json", "tools_catalog.json"):
        src = BUNDLE_ROOT / extra
        if src.is_file():
            shutil.copy2(src, runtime / extra)
    ca_src = BUNDLE_ROOT / "cert" / "bugpilot-root-ca.crt"
    if ca_src.is_file():
        (runtime / "cert").mkdir(parents=True, exist_ok=True)
        shutil.copy2(ca_src, runtime / "cert" / "bugpilot-root-ca.crt")
    creds = {"url": url, "code": code}
    _write_atomic(
        cfg_dir / "credentials.json",
        (json.dumps(creds, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    return runtime / "bin" / "bugpilot_mcp_bridge.py"


def _copy_skill_dir(skill_name: str, dest_skills_root: Path) -> None:
    src = BUNDLE_ROOT / "skills" / skill_name / "SKILL.md"
    if not src.is_file():
        return
    data = src.read_bytes()
    skill_dir = dest_skills_root / skill_name
    _write_atomic(skill_dir / "SKILL.md", data)
    manifest = {"owner": "bugpilot", "files": {"SKILL.md": _sha256(data)}}
    _write_atomic(
        skill_dir / MANAGED_FILE,
        (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
    )


def _remove_managed_dir(target: Path) -> bool:
    for marker_name in (MANAGED_FILE, MINIMAX_MANAGED_FILE):
        marker = target / marker_name
        if marker.is_file() and not target.is_symlink():
            shutil.rmtree(target)
            return True
    return False


def install_to_agents(
    bridge_script: Path,
    selected: list[str],
    *,
    home: Path | None = None,
) -> list[str]:
    h = home or Path.home()
    is_win = os.name == "nt"
    is_mac = sys.platform == "darwin"
    python_cmd = sys.executable or ("python" if is_win else "python3")
    mcp_entry = {"command": python_cmd, "args": [str(bridge_script)]}
    installed: list[str] = []

    if "antigravity" in selected:
        plug_dir = h / ".gemini" / "config" / "plugins" / "bugpilot"
        files_written: dict[str, str] = {}
        for rel in (
            "plugin.json",
            "assets/logo.svg",
            "skills/bugpilot/SKILL.md",
        ):
            src = BUNDLE_ROOT / rel
            if src.is_file():
                raw = src.read_bytes()
                _write_atomic(plug_dir / rel, raw)
                files_written[rel] = _sha256(raw)
        mcp_bytes = (
            json.dumps(
                {"mcpServers": {"bugpilot": mcp_entry}}, ensure_ascii=False, indent=2
            )
            + "\n"
        ).encode("utf-8")
        _write_atomic(plug_dir / "mcp_config.json", mcp_bytes)
        files_written["mcp_config.json"] = _sha256(mcp_bytes)
        _write_atomic(
            plug_dir / MANAGED_FILE,
            (
                json.dumps({"owner": "bugpilot", "files": files_written}, indent=2)
                + "\n"
            ).encode("utf-8"),
        )
        installed.append(f"antigravity ({plug_dir})")

    if "claude-code" in selected:
        _copy_skill_dir("bugpilot", h / ".claude" / "skills")
        _merge_mcp_json(h / ".claude.json", mcp_entry)
        installed.append(f"claude-code ({h / '.claude'})")

    if "claude-desktop" in selected:
        cd_cfg = _claude_desktop_config(h, is_windows=is_win, is_macos=is_mac)
        _merge_mcp_json(cd_cfg, mcp_entry)
        installed.append(f"claude-desktop ({cd_cfg})")

    if "codex" in selected:
        _copy_skill_dir("bugpilot", h / ".codex" / "skills")
        installed.append(f"codex ({h / '.codex' / 'skills' / 'bugpilot'})")

    if "cursor" in selected:
        _copy_skill_dir("bugpilot", h / ".cursor" / "skills")
        cursor_cfg = h / ".cursor" / "mcp.json"
        _merge_mcp_json(cursor_cfg, mcp_entry)
        installed.append(f"cursor ({cursor_cfg})")

    if "zcode" in selected:
        _copy_skill_dir("bugpilot", h / ".zcode" / "skills")
        zcode_cfg = h / ".zcode" / "cli" / "config.json"
        _merge_zcode_mcp_json(zcode_cfg, mcp_entry)
        installed.append(f"zcode ({h / '.zcode'})")

    if "kimi-code" in selected:
        kimi_code_root = h / ".kimi-code"
        kimi_legacy_root = h / ".kimi"
        if kimi_code_root.is_dir() or not kimi_legacy_root.is_dir():
            _copy_skill_dir("bugpilot", kimi_code_root / "skills")
            _merge_mcp_json(kimi_code_root / "mcp.json", mcp_entry)
            installed.append(f"kimi-code ({kimi_code_root})")
        else:
            _copy_skill_dir("bugpilot", kimi_legacy_root / "skills")
            installed.append(f"kimi-code ({kimi_legacy_root})")

    if "minimax-code" in selected:
        plug_dir = h / ".minimax" / "plugins" / "bugpilot"
        claude_manifest = json.loads(
            (BUNDLE_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        mm_manifest = (
            json.dumps(
                {
                    "$schema": AGENT_PLUGINS_PLUGIN_SCHEMA,
                    "name": "bugpilot",
                    "version": claude_manifest.get("version", "0.1.1"),
                    "description": claude_manifest.get("description", "BugPilot"),
                    "author": {"name": "BugPilot"},
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        bare_py = ("py" if shutil.which("py") else "python") if is_win else "python3"
        mm_mcp = (
            json.dumps(
                {
                    "$schema": AGENT_PLUGINS_MCP_SCHEMA,
                    "mcpServers": {
                        "bugpilot": {
                            "type": "stdio",
                            "command": bare_py,
                            "args": [str(bridge_script)],
                        }
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        skill_bytes = (BUNDLE_ROOT / "skills" / "bugpilot" / "SKILL.md").read_bytes()
        _write_atomic(plug_dir / "plugin.json", mm_manifest)
        _write_atomic(plug_dir / "mcp.json", mm_mcp)
        _write_atomic(plug_dir / "skills" / "bugpilot" / "SKILL.md", skill_bytes)
        _write_atomic(
            plug_dir / MINIMAX_MANAGED_FILE,
            (
                json.dumps(
                    {
                        "owner": "bugpilot",
                        "files": {
                            "plugin.json": _sha256(mm_manifest),
                            "mcp.json": _sha256(mm_mcp),
                            "skills/bugpilot/SKILL.md": _sha256(skill_bytes),
                        },
                    },
                    indent=2,
                )
                + "\n"
            ).encode("utf-8"),
        )
        installed.append(f"minimax-code ({plug_dir})")

    if "qwen-code" in selected:
        _copy_skill_dir("bugpilot", h / ".qwen" / "skills")
        _merge_mcp_json(h / ".qwen" / "settings.json", mcp_entry)
        installed.append(f"qwen-code ({h / '.qwen'})")

    if "trae" in selected:
        trae_roots = [r for r in (h / ".trae", h / ".trae-cn") if r.is_dir()]
        if not trae_roots:
            trae_roots = [h / ".trae"]
        for tr in trae_roots:
            _copy_skill_dir("bugpilot", tr / "skills")
        installed.append(f"trae ({trae_roots[0] / 'skills'})")

    if "opencode" in selected:
        oc_skills = _opencode_dir(h, is_windows=is_win) / "skills"
        _copy_skill_dir("bugpilot", oc_skills)
        installed.append(f"opencode ({oc_skills})")

    if "windsurf" in selected:
        ws_root = h / ".codeium" / "windsurf"
        _copy_skill_dir("bugpilot", ws_root / "skills")
        _merge_mcp_json(ws_root / "mcp_config.json", mcp_entry)
        installed.append(f"windsurf ({ws_root})")

    if "github-copilot" in selected:
        _copy_skill_dir("bugpilot", h / ".copilot" / "skills")
        installed.append(f"github-copilot ({h / '.copilot' / 'skills'})")

    return installed


def uninstall_from_agents(
    selected: list[str], *, home: Path | None = None
) -> list[str]:
    h = home or Path.home()
    is_win = os.name == "nt"
    is_mac = sys.platform == "darwin"
    removed: list[str] = []
    if "antigravity" in selected:
        if _remove_managed_dir(h / ".gemini" / "config" / "plugins" / "bugpilot"):
            removed.append("antigravity")
    if "claude-code" in selected:
        s_ok = _remove_managed_dir(h / ".claude" / "skills" / "bugpilot")
        m_ok = _remove_mcp_json(h / ".claude.json")
        if s_ok or m_ok:
            removed.append("claude-code")
    if "claude-desktop" in selected:
        cd_cfg = _claude_desktop_config(h, is_windows=is_win, is_macos=is_mac)
        if _remove_mcp_json(cd_cfg):
            removed.append("claude-desktop")
    if "codex" in selected:
        if _remove_managed_dir(h / ".codex" / "skills" / "bugpilot"):
            removed.append("codex")
    if "cursor" in selected:
        s_ok = _remove_managed_dir(h / ".cursor" / "skills" / "bugpilot")
        m_ok = _remove_mcp_json(h / ".cursor" / "mcp.json")
        if s_ok or m_ok:
            removed.append("cursor")
    if "zcode" in selected:
        s_ok = _remove_managed_dir(h / ".zcode" / "skills" / "bugpilot")
        m_ok = _remove_zcode_mcp_json(h / ".zcode" / "cli" / "config.json")
        if s_ok or m_ok:
            removed.append("zcode")
    if "kimi-code" in selected:
        s1 = _remove_managed_dir(h / ".kimi-code" / "skills" / "bugpilot")
        s2 = _remove_managed_dir(h / ".kimi" / "skills" / "bugpilot")
        m_ok = _remove_mcp_json(h / ".kimi-code" / "mcp.json")
        if s1 or s2 or m_ok:
            removed.append("kimi-code")
    if "minimax-code" in selected:
        if _remove_managed_dir(h / ".minimax" / "plugins" / "bugpilot"):
            removed.append("minimax-code")
    if "qwen-code" in selected:
        s_ok = _remove_managed_dir(h / ".qwen" / "skills" / "bugpilot")
        m_ok = _remove_mcp_json(h / ".qwen" / "settings.json")
        if s_ok or m_ok:
            removed.append("qwen-code")
    if "trae" in selected:
        s1 = _remove_managed_dir(h / ".trae" / "skills" / "bugpilot")
        s2 = _remove_managed_dir(h / ".trae-cn" / "skills" / "bugpilot")
        if s1 or s2:
            removed.append("trae")
    if "opencode" in selected:
        oc_skills = _opencode_dir(h, is_windows=is_win) / "skills"
        if _remove_managed_dir(oc_skills / "bugpilot"):
            removed.append("opencode")
    if "windsurf" in selected:
        ws_root = h / ".codeium" / "windsurf"
        s_ok = _remove_managed_dir(ws_root / "skills" / "bugpilot")
        m_ok = _remove_mcp_json(ws_root / "mcp_config.json")
        if s_ok or m_ok:
            removed.append("windsurf")
    if "github-copilot" in selected:
        if _remove_managed_dir(h / ".copilot" / "skills" / "bugpilot"):
            removed.append("github-copilot")
    return removed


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


def interactive_multiselect(
    title: str,
    detected: dict[str, bool],
) -> list[str] | None:
    """npx-style Space-to-toggle + Enter-to-confirm selector across macOS, Linux, and Windows."""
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

    can_posix_raw = (
        os.name != "nt"
        and termios is not None
        and tty is not None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )
    can_win_raw = (
        os.name == "nt"
        and msvcrt is not None
        and sys.stdin.isatty()
        and sys.stdout.isatty()
    )

    if not (can_posix_raw or can_win_raw):
        print(title)
        avail = [a for a in ordered if a in enabled_set]
        for idx, agent_id in enumerate(avail, 1):
            tag = "已检测到" if detected.get(agent_id) else "未检测到"
            print(f"  [ ] {idx}. {AGENT_LABELS[agent_id]:16s} ({tag})")
        raw = (
            input("请输入要安装的序号（逗号分隔，如 1,2；输入 a 全选；q 取消）: ")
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
            tag = c("已检测到", "2") if detected.get(agent_id) else c("未检测到", "2")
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
    ap = argparse.ArgumentParser(description="安装或移除 BugPilot 跨平台 AI 助手插件")
    ap.add_argument(
        "--url", default="", help="BugPilot 服务地址（如 https://192.168.1.20:8443）"
    )
    ap.add_argument("--code", default="", help="个人邀请码（省略则在交互终端隐藏输入）")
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
        "--uninstall", action="store_true", help="移除已安装的 BugPilot 插件与凭据"
    )
    ap.add_argument("--skip-verify", action="store_true", help="跳过在线连通性验证")
    ap.add_argument("--no-input", action="store_true", help="非交互模式")
    ns = ap.parse_args(argv)

    detected = detect_agents()
    if ns.list:
        for name, present in detected.items():
            mark = "已检测到" if present else "未检测到"
            print(f"  {AGENT_LABELS[name]:16s} ({name:14s}) {mark}")
        return 0

    if ns.path is not None:
        custom_skills = ns.path.expanduser().resolve()
        if ns.uninstall:
            removed_custom = _remove_managed_dir(custom_skills / "bugpilot")
            msg = f"{custom_skills / 'bugpilot'}" if removed_custom else "无受管条目"
            print(f"已从自定义目录清理 BugPilot Skill：{msg}")
            if not ns.agent and not ns.all_detected:
                return 0
        else:
            _copy_skill_dir("bugpilot", custom_skills)
            print(f"✓ 已安装 BugPilot Skill 至：{custom_skills / 'bugpilot'}")
            if not ns.agent and not ns.all_detected:
                return 0

    cfg_dir = user_config_dir()

    if ns.uninstall:
        targets = list(dict.fromkeys(ns.agent)) if ns.agent else list(ALL_AGENTS)
        removed = uninstall_from_agents(targets)
        if not ns.agent and cfg_dir.is_dir():
            shutil.rmtree(cfg_dir)
        print(
            "已清理 BugPilot 插件配置："
            + ("、".join(removed) if removed else "无已安装项")
        )
        return 0

    if ns.agent:
        targets = list(dict.fromkeys(ns.agent))
    elif ns.all_detected or ns.no_input or not sys.stdin.isatty():
        targets = [k for k, ok in detected.items() if ok]
    else:
        try:
            picked = interactive_multiselect(
                "选择要接入 BugPilot 插件的 AI 助手", detected
            )
        except (KeyboardInterrupt, EOFError):
            print("\n已取消操作。", file=sys.stderr)
            return 130
        if picked is None:
            return 0
        if not picked:
            print(
                "未勾选任何 AI 助手，未执行安装（请按空格键勾选目标后再按回车确认，或加 --all 一键安装全部）。"
            )
            return 0
        targets = picked

    bundled_meta = {}
    meta_file = BUNDLE_ROOT / "plugin_server.json"
    if meta_file.is_file():
        try:
            bundled_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except ValueError:
            bundled_meta = {}
    saved_creds = {}
    cred_file = cfg_dir / "credentials.json"
    if cred_file.is_file():
        try:
            saved_creds = json.loads(cred_file.read_text(encoding="utf-8"))
        except ValueError:
            saved_creds = {}

    default_url = (
        ns.url
        or os.environ.get("BUGPILOT_URL", "").strip()
        or str(saved_creds.get("url") or "").strip()
        or str(bundled_meta.get("base_url") or "").strip()
    )
    if not ns.url and not ns.no_input and sys.stdin.isatty():
        prompt = (
            f"BugPilot 服务地址 [{default_url}]: "
            if default_url
            else "BugPilot 服务地址: "
        )
        entered = input(prompt).strip()
        raw_url = entered or default_url
    else:
        raw_url = default_url
    mcp_url = normalize_mcp_url(raw_url)
    if not mcp_url:
        print(
            "错误：缺少 BugPilot 服务地址（请传 --url 或在交互终端输入）。",
            file=sys.stderr,
        )
        return 2

    code = ns.code or os.environ.get("BUGPILOT_CODE", "").strip()
    saved_code = str(saved_creds.get("code") or "").strip()
    if not code and not ns.no_input and sys.stdin.isatty():
        hint = "（直接回车沿用已保存的邀请码）" if saved_code else ""
        entered_code = getpass.getpass(
            f"请输入你的 BugPilot 个人邀请码{hint}: "
        ).strip()
        code = entered_code or saved_code
    elif not code:
        code = saved_code
    if not code:
        print(
            "错误：缺少个人邀请码（请在交互终端输入或通过 BUGPILOT_CODE 传入）。",
            file=sys.stderr,
        )
        return 2

    ca_file = BUNDLE_ROOT / "cert" / "bugpilot-root-ca.crt"
    if not ns.skip_verify:
        ok, msg = verify_connection(
            mcp_url, code, ca_file if ca_file.is_file() else None
        )
        if not ok:
            print(f"连接验证未通过：{msg}", file=sys.stderr)
            return 1
        print(f"✓ {msg}")

    if not targets:
        print(
            "未在本机默认目录检测到已安装的 AI 助手，可使用 --agent 指定目标（支持："
            + "、".join(ALL_AGENTS)
            + "）。",
            file=sys.stderr,
        )
        return 1

    bridge_path = stage_runtime(cfg_dir, mcp_url, code)
    installed = install_to_agents(bridge_path, targets)
    print("✓ 已安装 BugPilot 插件至：" + "、".join(installed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
