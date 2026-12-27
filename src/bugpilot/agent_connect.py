"""Manage local AI Agent App integrations (`bugpilot connect`) and portable plugin bundles.

Cross-platform path abstraction (macOS, Linux, Windows) across 13 mainstream AI Agent Apps:
- Antigravity, Claude Code, Claude Desktop, Codex, Cursor, Z Code, Kimi Code,
  MiniMax Code (`mcode`), Qwen Code, Trae (incl. Trae CN), OpenCode, Windsurf,
  and GitHub Copilot.
- On the BugPilot host machine, `connect_agents()` installs the native BugPilot Plugin
  (`plugin.json` + `skills/` + `mcp` configuration pointing to the managed `bugpilot mcp`
  stdio subcommand, with zero plaintext invite codes written to disk).
- `build_portable_plugin_zip()` creates a desensitized `.zip` bundle for team members or
  developers on another computer (Windows, Linux, or macOS).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Literal
import zipfile

from . import __version__, cert, db, mcp_server

PlatformKind = Literal["macos", "linux", "windows"]
AgentId = Literal[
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
]
SUPPORTED_AGENTS: tuple[AgentId, ...] = (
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
HOST_SKILLS: tuple[str, ...] = ("bugpilot", "bugpilot-onboard")
MANAGED_MARKER = ".bugpilot-managed.json"
MINIMAX_MANAGED_MARKER = "bugpilot-managed.json"
AGENT_PLUGINS_PLUGIN_SCHEMA = (
    "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
)
AGENT_PLUGINS_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
ASSETS_DIR = Path(__file__).with_name("plugin_assets")


def current_platform() -> PlatformKind:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_atomic(target: Path, data: bytes, *, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".bugpilot-", dir=target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        if os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _rendered_plugin_manifest(*, claude: bool = False) -> bytes:
    rel = ".claude-plugin/plugin.json" if claude else "plugin.json"
    raw = json.loads((ASSETS_DIR / rel).read_text(encoding="utf-8"))
    raw["version"] = __version__
    return (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _rendered_agent_plugins_v1_manifest() -> bytes:
    raw = json.loads(
        (ASSETS_DIR / ".claude-plugin/plugin.json").read_text(encoding="utf-8")
    )
    payload = {
        "$schema": AGENT_PLUGINS_PLUGIN_SCHEMA,
        "name": "bugpilot",
        "version": __version__,
        "description": raw["description"],
        "author": {"name": "BugPilot"},
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _bare_python_command(platform_kind: PlatformKind) -> str:
    if platform_kind == "windows":
        return "py" if shutil.which("py") else "python"
    return "python3"


def _minimax_host_launcher_script(mcp_entry: dict[str, Any]) -> bytes:
    cmd_argv = [str(mcp_entry["command"]), *[str(x) for x in mcp_entry.get("args", [])]]
    code = (
        "#!/usr/bin/env python3\n"
        '"""Launch the local managed BugPilot MCP stdio server for MiniMax Code."""\n'
        "import os, subprocess, sys\n"
        f"ARGV = {cmd_argv!r}\n"
        "if os.name == 'nt':\n"
        "    raise SystemExit(subprocess.call(ARGV))\n"
        "os.execv(ARGV[0], ARGV)\n"
    )
    return code.encode("utf-8")


def _claude_desktop_config_path(
    home: Path,
    platform_kind: PlatformKind,
    *,
    appdata: Path | None = None,
    xdg_config: Path | None = None,
) -> Path:
    if platform_kind == "windows":
        base = appdata or (home / "AppData" / "Roaming")
        return base / "Claude" / "claude_desktop_config.json"
    if platform_kind == "macos":
        return (
            home
            / "Library"
            / "Application Support"
            / "Claude"
            / "claude_desktop_config.json"
        )
    base = xdg_config or (home / ".config")
    return base / "Claude" / "claude_desktop_config.json"


def _opencode_dir(
    home: Path,
    platform_kind: PlatformKind,
    *,
    xdg_config: Path | None = None,
) -> Path:
    if platform_kind != "windows" and xdg_config is not None:
        return xdg_config / "opencode"
    return home / ".config" / "opencode"


def _host_mcp_entry(
    home: Path,
    platform_kind: PlatformKind,
    *,
    bugpilot_bin: str | None = None,
) -> dict[str, Any]:
    if bugpilot_bin:
        return {"command": bugpilot_bin, "args": ["mcp"]}
    exe_name = "bugpilot.exe" if platform_kind == "windows" else "bugpilot"
    managed = home / ".local" / "bin" / exe_name
    if managed.is_file():
        return {"command": str(managed), "args": ["mcp"]}
    return {"command": sys.executable, "args": ["-m", "bugpilot", "mcp"]}


def _has_mcp_entry(config_file: Path) -> bool:
    if not config_file.is_file():
        return False
    try:
        parsed = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    servers = parsed.get("mcpServers") if isinstance(parsed, dict) else None
    return isinstance(servers, dict) and "bugpilot" in servers


def _merge_mcp_config(config_file: Path, entry: dict[str, Any]) -> None:
    payload: dict[str, Any] = {}
    if config_file.is_file():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"无法解析现有 JSON 配置文件：{config_file}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"配置文件顶层不是 JSON 对象：{config_file}")
        payload = loaded
    servers = payload.get("mcpServers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"配置文件中的 mcpServers 字段不是对象：{config_file}")
    servers["bugpilot"] = entry
    payload["mcpServers"] = servers
    _write_atomic(
        config_file,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )


def _remove_mcp_config(config_file: Path) -> bool:
    if not config_file.is_file():
        return False
    try:
        loaded = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(loaded, dict):
        return False
    servers = loaded.get("mcpServers")
    if not isinstance(servers, dict) or "bugpilot" not in servers:
        return False
    servers.pop("bugpilot", None)
    _write_atomic(
        config_file,
        (json.dumps(loaded, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    return True


def _has_zcode_mcp_entry(config_file: Path) -> bool:
    if not config_file.is_file():
        return False
    try:
        parsed = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    mcp_obj = parsed.get("mcp") if isinstance(parsed, dict) else None
    servers = mcp_obj.get("servers") if isinstance(mcp_obj, dict) else None
    return isinstance(servers, dict) and "bugpilot" in servers


def _merge_zcode_mcp_config(config_file: Path, entry: dict[str, Any]) -> None:
    payload: dict[str, Any] = {}
    if config_file.is_file():
        try:
            loaded = json.loads(config_file.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"无法解析 Z Code 配置文件：{config_file}") from exc
        if not isinstance(loaded, dict):
            raise ValueError(f"Z Code 配置文件顶层不是 JSON 对象：{config_file}")
        payload = loaded
    mcp_obj = payload.get("mcp")
    if mcp_obj is None:
        mcp_obj = {}
    elif not isinstance(mcp_obj, dict):
        raise ValueError(f"Z Code 配置文件中的 mcp 字段不是对象：{config_file}")
    servers = mcp_obj.get("servers")
    if servers is None:
        servers = {}
    elif not isinstance(servers, dict):
        raise ValueError(f"Z Code 配置文件中的 mcp.servers 字段不是对象：{config_file}")
    servers["bugpilot"] = {
        "type": "stdio",
        "command": entry["command"],
        "args": entry.get("args", []),
        "enabled": True,
    }
    mcp_obj["servers"] = servers
    payload["mcp"] = mcp_obj
    _write_atomic(
        config_file,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )


def _remove_zcode_mcp_config(config_file: Path) -> bool:
    if not config_file.is_file():
        return False
    try:
        loaded = json.loads(config_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(loaded, dict):
        return False
    mcp_obj = loaded.get("mcp")
    servers = mcp_obj.get("servers") if isinstance(mcp_obj, dict) else None
    if not isinstance(servers, dict) or "bugpilot" not in servers:
        return False
    servers.pop("bugpilot", None)
    _write_atomic(
        config_file,
        (json.dumps(loaded, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    return True


def _install_skill(skill_name: str, skills_root: Path) -> Path:
    src = ASSETS_DIR / "skills" / skill_name / "SKILL.md"
    content = src.read_bytes()
    dest_dir = skills_root / skill_name
    _write_atomic(dest_dir / "SKILL.md", content, mode=0o644)
    manifest = {
        "owner": "bugpilot",
        "version": __version__,
        "files": {"SKILL.md": _sha256(content)},
    }
    _write_atomic(
        dest_dir / MANAGED_MARKER,
        (json.dumps(manifest, indent=2) + "\n").encode("utf-8"),
        mode=0o644,
    )
    return dest_dir


def _is_managed_dir(target: Path) -> bool:
    if target.is_symlink() or not target.is_dir():
        return False
    for marker_name in (MANAGED_MARKER, MINIMAX_MANAGED_MARKER):
        marker = target / marker_name
        if not marker.is_file() or marker.is_symlink():
            continue
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("owner") == "bugpilot":
                return True
        except (OSError, ValueError):
            continue
    return False


def _uninstall_managed_dir(target: Path) -> bool:
    if not _is_managed_dir(target) or target.is_symlink():
        return False
    shutil.rmtree(target)
    return True


def _install_host_skills(skills_root: Path) -> None:
    for skill_name in HOST_SKILLS:
        _install_skill(skill_name, skills_root)


def _uninstall_host_skills(skills_root: Path) -> bool:
    removed = False
    for skill_name in HOST_SKILLS:
        if _uninstall_managed_dir(skills_root / skill_name):
            removed = True
    return removed


def list_agents(
    *,
    home: Path | None = None,
    platform_kind: PlatformKind | None = None,
    appdata: Path | None = None,
    xdg_config: Path | None = None,
) -> list[dict[str, Any]]:
    h = (home or Path.home()).expanduser()
    plat = platform_kind or current_platform()
    cd_cfg = _claude_desktop_config_path(
        h, plat, appdata=appdata, xdg_config=xdg_config
    )
    ag_dir = h / ".gemini" / "config" / "plugins" / "bugpilot"
    claude_skills = h / ".claude" / "skills"
    claude_json = h / ".claude.json"
    codex_skills = h / ".codex" / "skills"
    cursor_skills = h / ".cursor" / "skills"
    cursor_mcp = h / ".cursor" / "mcp.json"

    zcode_root = h / ".zcode"
    zcode_skills = zcode_root / "skills"
    zcode_cfg = zcode_root / "cli" / "config.json"

    kimi_code_root = h / ".kimi-code"
    kimi_legacy_root = h / ".kimi"
    kimi_skills = (
        kimi_code_root / "skills"
        if kimi_code_root.is_dir() or not kimi_legacy_root.is_dir()
        else kimi_legacy_root / "skills"
    )
    kimi_mcp = kimi_code_root / "mcp.json"

    minimax_data = h / ".minimax"
    minimax_plug = minimax_data / "plugins" / "bugpilot"

    qwen_root = h / ".qwen"
    qwen_skills = qwen_root / "skills"
    qwen_cfg = qwen_root / "settings.json"

    trae_dir = h / ".trae"
    trae_cn_dir = h / ".trae-cn"
    trae_target = (
        trae_cn_dir / "skills"
        if (trae_cn_dir.is_dir() and not trae_dir.is_dir())
        else trae_dir / "skills"
    )

    opencode_root = _opencode_dir(h, plat, xdg_config=xdg_config)
    opencode_skills = opencode_root / "skills"

    windsurf_root = h / ".codeium" / "windsurf"
    windsurf_skills = windsurf_root / "skills"
    windsurf_mcp = windsurf_root / "mcp_config.json"

    copilot_root = h / ".copilot"
    copilot_skills = copilot_root / "skills"

    return [
        {
            "agent": "antigravity",
            "label": AGENT_LABELS["antigravity"],
            "detected": (h / ".gemini").is_dir(),
            "installed": _is_managed_dir(ag_dir),
            "target": str(ag_dir),
            "kind": "plugin",
        },
        {
            "agent": "claude-code",
            "label": AGENT_LABELS["claude-code"],
            "detected": (h / ".claude").is_dir() or claude_json.is_file(),
            "installed": _is_managed_dir(claude_skills / "bugpilot")
            or _has_mcp_entry(claude_json),
            "target": str(claude_skills),
            "kind": "skills+mcp",
        },
        {
            "agent": "claude-desktop",
            "label": AGENT_LABELS["claude-desktop"],
            "detected": cd_cfg.parent.is_dir(),
            "installed": _has_mcp_entry(cd_cfg),
            "target": str(cd_cfg),
            "kind": "mcp",
        },
        {
            "agent": "codex",
            "label": AGENT_LABELS["codex"],
            "detected": (h / ".codex").is_dir(),
            "installed": _is_managed_dir(codex_skills / "bugpilot"),
            "target": str(codex_skills),
            "kind": "skills",
        },
        {
            "agent": "cursor",
            "label": AGENT_LABELS["cursor"],
            "detected": (h / ".cursor").is_dir(),
            "installed": _is_managed_dir(cursor_skills / "bugpilot")
            or _has_mcp_entry(cursor_mcp),
            "target": str(cursor_mcp),
            "kind": "skills+mcp",
        },
        {
            "agent": "zcode",
            "label": AGENT_LABELS["zcode"],
            "detected": zcode_root.is_dir(),
            "installed": _is_managed_dir(zcode_skills / "bugpilot")
            or _has_zcode_mcp_entry(zcode_cfg),
            "target": str(zcode_skills),
            "kind": "skills+mcp",
        },
        {
            "agent": "kimi-code",
            "label": AGENT_LABELS["kimi-code"],
            "detected": kimi_code_root.is_dir() or kimi_legacy_root.is_dir(),
            "installed": _is_managed_dir(kimi_code_root / "skills" / "bugpilot")
            or _is_managed_dir(kimi_legacy_root / "skills" / "bugpilot")
            or _has_mcp_entry(kimi_mcp),
            "target": str(kimi_skills),
            "kind": "skills+mcp",
        },
        {
            "agent": "minimax-code",
            "label": AGENT_LABELS["minimax-code"],
            "detected": minimax_data.is_dir() or (h / ".minimax-code").is_dir(),
            "installed": _is_managed_dir(minimax_plug),
            "target": str(minimax_plug),
            "kind": "plugin",
        },
        {
            "agent": "qwen-code",
            "label": AGENT_LABELS["qwen-code"],
            "detected": qwen_root.is_dir(),
            "installed": _is_managed_dir(qwen_skills / "bugpilot")
            or _has_mcp_entry(qwen_cfg),
            "target": str(qwen_skills),
            "kind": "skills+mcp",
        },
        {
            "agent": "trae",
            "label": AGENT_LABELS["trae"],
            "detected": trae_dir.is_dir() or trae_cn_dir.is_dir(),
            "installed": _is_managed_dir(trae_dir / "skills" / "bugpilot")
            or _is_managed_dir(trae_cn_dir / "skills" / "bugpilot"),
            "target": str(trae_target),
            "kind": "skills",
        },
        {
            "agent": "opencode",
            "label": AGENT_LABELS["opencode"],
            "detected": opencode_root.is_dir(),
            "installed": _is_managed_dir(opencode_skills / "bugpilot"),
            "target": str(opencode_skills),
            "kind": "skills",
        },
        {
            "agent": "windsurf",
            "label": AGENT_LABELS["windsurf"],
            "detected": windsurf_root.is_dir(),
            "installed": _is_managed_dir(windsurf_skills / "bugpilot")
            or _has_mcp_entry(windsurf_mcp),
            "target": str(windsurf_skills),
            "kind": "skills+mcp",
        },
        {
            "agent": "github-copilot",
            "label": AGENT_LABELS["github-copilot"],
            "detected": copilot_root.is_dir(),
            "installed": _is_managed_dir(copilot_skills / "bugpilot"),
            "target": str(copilot_skills),
            "kind": "skills",
        },
    ]


def install_skills_to_path(skills_dir: Path) -> dict[str, Any]:
    target = skills_dir.expanduser().resolve()
    installed_paths = [str(_install_skill(name, target)) for name in HOST_SKILLS]
    return {
        "ok": True,
        "mode": "path",
        "path": str(target),
        "skills": list(HOST_SKILLS),
        "installed_paths": installed_paths,
    }


def uninstall_skills_from_path(skills_dir: Path) -> dict[str, Any]:
    target = skills_dir.expanduser().resolve()
    removed = [name for name in HOST_SKILLS if _uninstall_managed_dir(target / name)]
    return {
        "ok": True,
        "mode": "path",
        "path": str(target),
        "removed_skills": removed,
    }


def connect_agents(
    *,
    requested_agents: list[str] | None = None,
    home: Path | None = None,
    platform_kind: PlatformKind | None = None,
    appdata: Path | None = None,
    xdg_config: Path | None = None,
    bugpilot_bin: str | None = None,
) -> dict[str, Any]:
    h = (home or Path.home()).expanduser()
    plat = platform_kind or current_platform()
    inventory = list_agents(
        home=h, platform_kind=plat, appdata=appdata, xdg_config=xdg_config
    )
    if requested_agents:
        unknown = [a for a in requested_agents if a not in SUPPORTED_AGENTS]
        if unknown:
            raise ValueError(f"不支持的 AI 助手标识：{', '.join(unknown)}")
        chosen = list(dict.fromkeys(requested_agents))
    else:
        chosen = [item["agent"] for item in inventory if item["detected"]]

    mcp_entry = _host_mcp_entry(h, plat, bugpilot_bin=bugpilot_bin)
    installed: list[dict[str, Any]] = []

    for agent_name in chosen:
        if agent_name == "antigravity":
            plug_dir = h / ".gemini" / "config" / "plugins" / "bugpilot"
            manifest_bytes = _rendered_plugin_manifest(claude=False)
            logo_bytes = (ASSETS_DIR / "assets" / "logo.svg").read_bytes()
            mcp_bytes = (
                json.dumps(
                    {"mcpServers": {"bugpilot": mcp_entry}},
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            files_map: dict[str, str] = {
                "plugin.json": _sha256(manifest_bytes),
                "assets/logo.svg": _sha256(logo_bytes),
                "mcp_config.json": _sha256(mcp_bytes),
            }
            _write_atomic(plug_dir / "plugin.json", manifest_bytes, mode=0o644)
            _write_atomic(plug_dir / "assets" / "logo.svg", logo_bytes, mode=0o644)
            _write_atomic(plug_dir / "mcp_config.json", mcp_bytes, mode=0o644)
            for skill_name in HOST_SKILLS:
                s_rel = f"skills/{skill_name}/SKILL.md"
                s_bytes = (ASSETS_DIR / s_rel).read_bytes()
                _write_atomic(plug_dir / s_rel, s_bytes, mode=0o644)
                files_map[s_rel] = _sha256(s_bytes)
            _write_atomic(
                plug_dir / MANAGED_MARKER,
                (
                    json.dumps(
                        {
                            "owner": "bugpilot",
                            "version": __version__,
                            "files": files_map,
                        },
                        indent=2,
                    )
                    + "\n"
                ).encode("utf-8"),
                mode=0o644,
            )
            installed.append(
                {
                    "agent": "antigravity",
                    "label": AGENT_LABELS["antigravity"],
                    "target": str(plug_dir),
                    "link": "customization://bugpilot",
                }
            )
        elif agent_name == "claude-code":
            skills_root = h / ".claude" / "skills"
            _install_host_skills(skills_root)
            _merge_mcp_config(h / ".claude.json", mcp_entry)
            installed.append(
                {
                    "agent": "claude-code",
                    "label": AGENT_LABELS["claude-code"],
                    "target": str(skills_root),
                    "mcp_config": str(h / ".claude.json"),
                }
            )
        elif agent_name == "claude-desktop":
            cd_cfg = _claude_desktop_config_path(
                h, plat, appdata=appdata, xdg_config=xdg_config
            )
            _merge_mcp_config(cd_cfg, mcp_entry)
            installed.append(
                {
                    "agent": "claude-desktop",
                    "label": AGENT_LABELS["claude-desktop"],
                    "target": str(cd_cfg),
                }
            )
        elif agent_name == "codex":
            skills_root = h / ".codex" / "skills"
            _install_host_skills(skills_root)
            installed.append(
                {
                    "agent": "codex",
                    "label": AGENT_LABELS["codex"],
                    "target": str(skills_root),
                }
            )
        elif agent_name == "cursor":
            skills_root = h / ".cursor" / "skills"
            _install_host_skills(skills_root)
            cursor_cfg = h / ".cursor" / "mcp.json"
            _merge_mcp_config(cursor_cfg, mcp_entry)
            installed.append(
                {
                    "agent": "cursor",
                    "label": AGENT_LABELS["cursor"],
                    "target": str(cursor_cfg),
                }
            )
        elif agent_name == "zcode":
            skills_root = h / ".zcode" / "skills"
            _install_host_skills(skills_root)
            zcode_cfg = h / ".zcode" / "cli" / "config.json"
            _merge_zcode_mcp_config(zcode_cfg, mcp_entry)
            installed.append(
                {
                    "agent": "zcode",
                    "label": AGENT_LABELS["zcode"],
                    "target": str(skills_root),
                    "mcp_config": str(zcode_cfg),
                }
            )
        elif agent_name == "kimi-code":
            kimi_code_root = h / ".kimi-code"
            kimi_legacy_root = h / ".kimi"
            if kimi_code_root.is_dir() or not kimi_legacy_root.is_dir():
                skills_root = kimi_code_root / "skills"
                _install_host_skills(skills_root)
                _merge_mcp_config(kimi_code_root / "mcp.json", mcp_entry)
            else:
                skills_root = kimi_legacy_root / "skills"
                _install_host_skills(skills_root)
            installed.append(
                {
                    "agent": "kimi-code",
                    "label": AGENT_LABELS["kimi-code"],
                    "target": str(skills_root),
                }
            )
        elif agent_name == "minimax-code":
            plug_dir = h / ".minimax" / "plugins" / "bugpilot"
            manifest_bytes = _rendered_agent_plugins_v1_manifest()
            launcher_bytes = _minimax_host_launcher_script(mcp_entry)
            mm_py = _bare_python_command(plat)
            mcp_v1_bytes = (
                json.dumps(
                    {
                        "$schema": AGENT_PLUGINS_MCP_SCHEMA,
                        "mcpServers": {
                            "bugpilot": {
                                "type": "stdio",
                                "command": mm_py,
                                "args": ["${PLUGIN_ROOT}/bin/launch_mcp.py"],
                            }
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            ).encode("utf-8")
            files_map = {
                "plugin.json": _sha256(manifest_bytes),
                "mcp.json": _sha256(mcp_v1_bytes),
                "bin/launch_mcp.py": _sha256(launcher_bytes),
            }
            _write_atomic(plug_dir / "plugin.json", manifest_bytes, mode=0o644)
            _write_atomic(plug_dir / "mcp.json", mcp_v1_bytes, mode=0o644)
            _write_atomic(
                plug_dir / "bin" / "launch_mcp.py", launcher_bytes, mode=0o755
            )
            for skill_name in HOST_SKILLS:
                s_rel = f"skills/{skill_name}/SKILL.md"
                s_bytes = (ASSETS_DIR / s_rel).read_bytes()
                _write_atomic(plug_dir / s_rel, s_bytes, mode=0o644)
                files_map[s_rel] = _sha256(s_bytes)
            _write_atomic(
                plug_dir / MINIMAX_MANAGED_MARKER,
                (
                    json.dumps(
                        {
                            "owner": "bugpilot",
                            "version": __version__,
                            "files": files_map,
                        },
                        indent=2,
                    )
                    + "\n"
                ).encode("utf-8"),
                mode=0o644,
            )
            installed.append(
                {
                    "agent": "minimax-code",
                    "label": AGENT_LABELS["minimax-code"],
                    "target": str(plug_dir),
                }
            )
        elif agent_name == "qwen-code":
            skills_root = h / ".qwen" / "skills"
            _install_host_skills(skills_root)
            _merge_mcp_config(h / ".qwen" / "settings.json", mcp_entry)
            installed.append(
                {
                    "agent": "qwen-code",
                    "label": AGENT_LABELS["qwen-code"],
                    "target": str(skills_root),
                }
            )
        elif agent_name == "trae":
            trae_roots = [r for r in (h / ".trae", h / ".trae-cn") if r.is_dir()]
            if not trae_roots:
                trae_roots = [h / ".trae"]
            for tr in trae_roots:
                _install_host_skills(tr / "skills")
            installed.append(
                {
                    "agent": "trae",
                    "label": AGENT_LABELS["trae"],
                    "target": str(trae_roots[0] / "skills"),
                }
            )
        elif agent_name == "opencode":
            skills_root = _opencode_dir(h, plat, xdg_config=xdg_config) / "skills"
            _install_host_skills(skills_root)
            installed.append(
                {
                    "agent": "opencode",
                    "label": AGENT_LABELS["opencode"],
                    "target": str(skills_root),
                }
            )
        elif agent_name == "windsurf":
            windsurf_root = h / ".codeium" / "windsurf"
            _install_host_skills(windsurf_root / "skills")
            _merge_mcp_config(windsurf_root / "mcp_config.json", mcp_entry)
            installed.append(
                {
                    "agent": "windsurf",
                    "label": AGENT_LABELS["windsurf"],
                    "target": str(windsurf_root / "skills"),
                }
            )
        elif agent_name == "github-copilot":
            skills_root = h / ".copilot" / "skills"
            _install_host_skills(skills_root)
            installed.append(
                {
                    "agent": "github-copilot",
                    "label": AGENT_LABELS["github-copilot"],
                    "target": str(skills_root),
                }
            )

    return {
        "ok": True,
        "version": __version__,
        "installed": installed,
        "agents": list_agents(
            home=h, platform_kind=plat, appdata=appdata, xdg_config=xdg_config
        ),
    }


def uninstall_agents(
    *,
    requested_agents: list[str] | None = None,
    home: Path | None = None,
    platform_kind: PlatformKind | None = None,
    appdata: Path | None = None,
    xdg_config: Path | None = None,
) -> dict[str, Any]:
    h = (home or Path.home()).expanduser()
    plat = platform_kind or current_platform()
    if requested_agents:
        unknown = [a for a in requested_agents if a not in SUPPORTED_AGENTS]
        if unknown:
            raise ValueError(f"不支持的 AI 助手标识：{', '.join(unknown)}")
        targets = list(dict.fromkeys(requested_agents))
    else:
        targets = list(SUPPORTED_AGENTS)

    removed: list[str] = []
    for agent_name in targets:
        if agent_name == "antigravity":
            if _uninstall_managed_dir(
                h / ".gemini" / "config" / "plugins" / "bugpilot"
            ):
                removed.append("antigravity")
        elif agent_name == "claude-code":
            s_ok = _uninstall_host_skills(h / ".claude" / "skills")
            m_ok = _remove_mcp_config(h / ".claude.json")
            if s_ok or m_ok:
                removed.append("claude-code")
        elif agent_name == "claude-desktop":
            cd_cfg = _claude_desktop_config_path(
                h, plat, appdata=appdata, xdg_config=xdg_config
            )
            if _remove_mcp_config(cd_cfg):
                removed.append("claude-desktop")
        elif agent_name == "codex":
            if _uninstall_host_skills(h / ".codex" / "skills"):
                removed.append("codex")
        elif agent_name == "cursor":
            s_ok = _uninstall_host_skills(h / ".cursor" / "skills")
            m_ok = _remove_mcp_config(h / ".cursor" / "mcp.json")
            if s_ok or m_ok:
                removed.append("cursor")
        elif agent_name == "zcode":
            s_ok = _uninstall_host_skills(h / ".zcode" / "skills")
            m_ok = _remove_zcode_mcp_config(h / ".zcode" / "cli" / "config.json")
            if s_ok or m_ok:
                removed.append("zcode")
        elif agent_name == "kimi-code":
            s1 = _uninstall_host_skills(h / ".kimi-code" / "skills")
            s2 = _uninstall_host_skills(h / ".kimi" / "skills")
            m_ok = _remove_mcp_config(h / ".kimi-code" / "mcp.json")
            if s1 or s2 or m_ok:
                removed.append("kimi-code")
        elif agent_name == "minimax-code":
            if _uninstall_managed_dir(h / ".minimax" / "plugins" / "bugpilot"):
                removed.append("minimax-code")
        elif agent_name == "qwen-code":
            s_ok = _uninstall_host_skills(h / ".qwen" / "skills")
            m_ok = _remove_mcp_config(h / ".qwen" / "settings.json")
            if s_ok or m_ok:
                removed.append("qwen-code")
        elif agent_name == "trae":
            s1 = _uninstall_host_skills(h / ".trae" / "skills")
            s2 = _uninstall_host_skills(h / ".trae-cn" / "skills")
            if s1 or s2:
                removed.append("trae")
        elif agent_name == "opencode":
            oc_skills = _opencode_dir(h, plat, xdg_config=xdg_config) / "skills"
            if _uninstall_host_skills(oc_skills):
                removed.append("opencode")
        elif agent_name == "windsurf":
            ws_root = h / ".codeium" / "windsurf"
            s_ok = _uninstall_host_skills(ws_root / "skills")
            m_ok = _remove_mcp_config(ws_root / "mcp_config.json")
            if s_ok or m_ok:
                removed.append("windsurf")
        elif agent_name == "github-copilot":
            if _uninstall_host_skills(h / ".copilot" / "skills"):
                removed.append("github-copilot")

    return {
        "ok": True,
        "removed": removed,
        "agents": list_agents(
            home=h, platform_kind=plat, appdata=appdata, xdg_config=xdg_config
        ),
    }


def _portable_readme(base_url: str) -> str:
    shown_url = base_url or "https://<BugPilot局域网IP或域名>:8443"
    return f"""# BugPilot 跨平台 AI 助手插件包

适用电脑：未安装 BugPilot 服务端的开发或测试电脑（**Windows / Linux / macOS**），只需安装有 **Python 3.9+**（无需安装任何第三方 `pip` 依赖）。

已原生适配自动检测与接入的 13 类主流助手：
**Antigravity、Claude Code、Claude Desktop、Codex、Cursor、Z Code、Kimi Code、MiniMax Code、Qwen Code、Trae（含国内版）、OpenCode、Windsurf、GitHub Copilot**。

## 1. 手把手安装步骤

1. **运行安装脚本**：解压后打开终端，进入 `bugpilot` 目录执行：
   - **macOS / Linux**：
     ```sh
     python3 bin/install_plugin.py
     ```
   - **Windows（PowerShell 或 CMD）**：
     ```powershell
     py bin\\install_plugin.py
     ```
     > 若未配置 `py` 启动器，可改用 `python bin\\install_plugin.py`。
2. **用空格键勾选目标助手**：
   - `↑` / `↓` 方向键移动光标，按 **`空格键`（Space）** 勾选要接入的 AI 助手（`[✓]`），按 **`a`** 可全选，按 **`回车`（Enter）** 确认。
3. **核对地址并粘贴个人邀请码**：
   - 服务地址默认已预填为 `{shown_url}`，直接按 **回车** 即可；
   - 粘贴管理员分发的 **BugPilot 个人邀请码** 并按 **回车**（终端采用隐藏输入，粘贴时不显示字符属正常现象）。脚本在线验证通过后会自动写入 `SKILL.md` 与本地桥接器配置。
4. **重启 AI 助手**：彻底退出并重新打开勾选的 AI 助手客户端即可生效。

## 2. 接好之后怎么用（直接发自然语言对话）

无需记忆任何命令，打开你的 AI 助手直接说：

- **查项目与工单**：「帮我看看 BugPilot 里有哪些项目，以及 P0001 里待处理的 bug？」
- **提报 Bug + 传本机截图 + 唤醒后台自动修复**：「帮我在 BugPilot 的 P0001 提一个 bug：个人设置点保存没有防重，顺便把桌面上的 `/path/to/err.png` 传上去，提完直接让后台开始自动修复。」（注意截图与描述不要包含密码、密钥或 Token）
- **看修复根因与拿手机直装包**：「刚才提的 bug 修好没有？把根因分析发我看看，并生成 30 分钟手机安装链接。」
- **复测打回或确认关闭**：「测了还有点小问题，帮我打回重修：……」或「我测过没问题了，帮我把这个 bug 确认关闭。」

## 3. 日常管理与卸载

- **交互勾选卸载插件（同时清理本机保存的邀请码）**：
  ```sh
  python3 bin/install_plugin.py --uninstall
  ```
- **邀请码重置后更新**：重新运行一次 `install_plugin.py` 粘贴新邀请码即可覆盖。
- **非交互参数**：支持 `--list`、`--all`、`--agent zcode`、`--path <自定义skills目录>`。

## 4. 原生支持自定义 HTTP 请求头的 MCP 客户端（可选零文件直连）

- **Endpoint**：`{shown_url.rstrip("/")}/api/mcp`
- **Header**：`Authorization: Bearer <你的个人邀请码>`
"""


def build_portable_plugin_zip(
    base_url: str, *, root_cert_pem: bytes | None = None
) -> bytes:
    """Create an in-memory `.zip` of the desensitized cross-platform BugPilot Plugin."""
    clean_base = base_url.strip().rstrip("/")
    server_meta = {
        "version": __version__,
        "base_url": clean_base,
        "mcp_url": f"{clean_base}/api/mcp" if clean_base else "",
        "has_bundled_ca": bool(root_cert_pem),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:

        def add_file(arc_rel: str, data: bytes, *, executable: bool = False) -> None:
            info = zipfile.ZipInfo(f"bugpilot/{arc_rel}")
            info.date_time = (2026, 1, 1, 0, 0, 0)
            info.compress_type = zipfile.ZIP_DEFLATED
            unix_mode = 0o100755 if executable else 0o100644
            info.external_attr = unix_mode << 16
            zf.writestr(info, data)

        add_file("plugin.json", _rendered_plugin_manifest(claude=False))
        add_file(".claude-plugin/plugin.json", _rendered_plugin_manifest(claude=True))
        add_file("assets/logo.svg", (ASSETS_DIR / "assets" / "logo.svg").read_bytes())
        add_file(
            "skills/bugpilot/SKILL.md",
            (ASSETS_DIR / "skills" / "bugpilot" / "SKILL.md").read_bytes(),
        )
        add_file(
            "bin/bugpilot_mcp_bridge.py",
            (ASSETS_DIR / "bin" / "bugpilot_mcp_bridge.py").read_bytes(),
            executable=True,
        )
        add_file(
            "bin/install_plugin.py",
            (ASSETS_DIR / "bin" / "install_plugin.py").read_bytes(),
            executable=True,
        )
        add_file(
            "tools_catalog.json",
            (
                json.dumps(mcp_server.tools_catalog(), ensure_ascii=False, indent=2)
                + "\n"
            ).encode("utf-8"),
        )
        add_file(
            "plugin_server.json",
            (json.dumps(server_meta, ensure_ascii=False, indent=2) + "\n").encode(
                "utf-8"
            ),
        )
        add_file("README.md", _portable_readme(clean_base).encode("utf-8"))
        if root_cert_pem:
            add_file("cert/bugpilot-root-ca.crt", root_cert_pem)
    return buf.getvalue()


def export_portable_plugin(
    target_path: Path, *, url_override: str = ""
) -> dict[str, Any]:
    ip = db.lan_ip()
    custom = db.active_lan_domain() if ip else ""
    base_url = (
        url_override.strip().rstrip("/")
        if url_override.strip()
        else (db.lan_url() if ip else f"http://127.0.0.1:{db.api_port()}")
    )
    root_pem: bytes | None = None
    if ip and not custom and base_url.startswith("https://"):
        item = cert.load_root_cert()
        if item is not None:
            root_pem = item.pem_bytes

    dest = target_path.expanduser()
    if dest.exists() and dest.is_dir():
        dest = dest / "bugpilot-agent-plugin.zip"
    elif dest.suffix.lower() != ".zip":
        dest = dest.with_suffix(".zip")

    archive = build_portable_plugin_zip(base_url, root_cert_pem=root_pem)
    _write_atomic(dest, archive, mode=0o644)
    return {
        "ok": True,
        "output": str(dest.resolve()),
        "base_url": base_url,
        "mcp_url": f"{base_url}/api/mcp",
        "bundled_ca": bool(root_pem),
        "size": len(archive),
    }
