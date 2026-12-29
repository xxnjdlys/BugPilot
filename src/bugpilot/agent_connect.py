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

import io
import json
import os
from pathlib import Path
import sys
from typing import Any, Literal
from urllib.parse import urlparse
import zipfile

from . import __version__, cert, db, mcp_server
from .plugin_assets.bin import install_plugin as plugin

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
SUPPORTED_AGENTS: tuple[AgentId, ...] = plugin.ALL_AGENTS
AGENT_LABELS = plugin.AGENT_LABELS
MANAGED_MARKER = plugin.MANAGED_FILE
MINIMAX_MANAGED_MARKER = plugin.MINIMAX_MANAGED_FILE
AGENT_PLUGINS_PLUGIN_SCHEMA = plugin.AGENT_PLUGINS_PLUGIN_SCHEMA
AGENT_PLUGINS_MCP_SCHEMA = plugin.AGENT_PLUGINS_MCP_SCHEMA
ASSETS_DIR = Path(__file__).with_name("plugin_assets")


def current_platform() -> PlatformKind:
    if os.name == "nt":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def _rendered_plugin_manifest(*, claude: bool = False) -> bytes:
    rel = ".claude-plugin/plugin.json" if claude else "plugin.json"
    raw = json.loads((ASSETS_DIR / rel).read_text(encoding="utf-8"))
    raw["version"] = __version__
    return (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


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


def _agent_paths(
    home: Path,
    platform_kind: PlatformKind,
    appdata: Path | None,
    xdg_config: Path | None,
) -> dict[str, plugin.AgentPaths]:
    return plugin.agent_paths(
        home,
        desktop=_claude_desktop_config_path(
            home, platform_kind, appdata=appdata, xdg_config=xdg_config
        ),
        opencode=_opencode_dir(home, platform_kind, xdg_config=xdg_config),
    )


def list_agents(
    *,
    home: Path | None = None,
    platform_kind: PlatformKind | None = None,
    appdata: Path | None = None,
    xdg_config: Path | None = None,
) -> list[dict[str, Any]]:
    h = (home or Path.home()).expanduser()
    paths = _agent_paths(h, platform_kind or current_platform(), appdata, xdg_config)
    items = []
    for name, target in paths.items():
        if target.plugin is not None:
            kind = "plugin"
        elif not target.skills:
            kind = "mcp"
        else:
            kind = "skills+mcp" if target.config else "skills"
        items.append(
            {
                "agent": name,
                "label": AGENT_LABELS[name],
                "detected": target.detected,
                "installed": plugin.installed(name, target, version=__version__),
                "target": str(target.config if name == "cursor" else target.target),
                "kind": kind,
            }
        )
    return items


def install_skills_to_path(skills_dir: Path) -> dict[str, Any]:
    target = skills_dir.expanduser().absolute()
    plan = plugin.Changes()
    names = plugin.change_skills(plan, target, version=__version__)
    plan.apply()
    return {
        "ok": True,
        "mode": "path",
        "path": str(target),
        "skills": names,
        "installed_paths": [str(target / name) for name in names],
    }


def uninstall_skills_from_path(skills_dir: Path) -> dict[str, Any]:
    target = skills_dir.expanduser().absolute()
    plan = plugin.Changes()
    removed = plugin.change_skills(plan, target, version=__version__, uninstall=True)
    plan.apply()
    return {
        "ok": True,
        "mode": "path",
        "path": str(target),
        "removed_skills": removed,
    }


def _selected(requested: list[str]) -> list[str]:
    unknown = [name for name in requested if name not in SUPPORTED_AGENTS]
    if unknown:
        raise ValueError(f"不支持的 AI 助手标识：{', '.join(unknown)}")
    return list(dict.fromkeys(requested))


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
    paths = _agent_paths(h, plat, appdata, xdg_config)
    chosen = (
        _selected(requested_agents)
        if requested_agents is not None
        else [name for name, target in paths.items() if target.detected]
    )
    entry = _host_mcp_entry(h, plat, bugpilot_bin=bugpilot_bin)
    plan = plugin.Changes()
    installed = []
    for name in chosen:
        target = paths[name]
        plugin.change_agent(
            plan,
            name,
            target,
            entry,
            version=__version__,
            launcher=_minimax_host_launcher_script(entry)
            if name == "minimax-code"
            else None,
            windows=plat == "windows",
        )
        item = {
            "agent": name,
            "label": AGENT_LABELS[name],
            "target": str(target.config if name == "cursor" else target.target),
        }
        if name in ("claude-code", "zcode"):
            item["mcp_config"] = str(target.config)
        if name == "antigravity":
            item["link"] = "customization://bugpilot"
        installed.append(item)
    plan.apply()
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
    paths = _agent_paths(h, plat, appdata, xdg_config)
    names = (
        _selected(requested_agents)
        if requested_agents is not None
        else [
            name
            for name, target in paths.items()
            if plugin.installed(name, target, version=__version__)
        ]
    )
    plan = plugin.Changes()
    removed = [
        name
        for name in names
        if plugin.change_agent(plan, name, paths[name], None, version=__version__)
    ]
    plan.apply()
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
   - 服务地址预填为 `{shown_url}`。请和管理员核对地址与证书，再确认。
   - 粘贴管理员分发的 **BugPilot 个人邀请码** 并按 **回车**（终端采用隐藏输入，粘贴时不显示字符属正常现象）。脚本在线验证通过后会自动写入 `SKILL.md` 与本地桥接器配置。
4. **重启 AI 助手**：彻底退出并重新打开勾选的 AI 助手客户端即可生效。

## 2. 接好之后怎么用（直接发自然语言对话）

无需记忆任何命令，打开你的 AI 助手直接说：

- **查项目与工单**：「帮我看看 BugPilot 里有哪些项目，以及 P0001 里待处理的 bug？」
- **提报 Bug + 传本机截图 + 请求后台修复**：「帮我在 BugPilot 的 P0001 提一个 bug：个人设置点保存没有防重，顺便把桌面上的 `/path/to/err.png` 传上去，提完后如果有管理员权限，请求后台修复。」（注意截图与描述不要包含密码、密钥或 Token）
- **看修复根因与拿手机直装包**：「刚才提的 bug 修好没有？把根因分析发我看看，并生成 30 分钟手机安装链接。」
- **复测打回或确认关闭**：「测了还有点小问题，帮我打回重修：……」或「我测过没问题了，帮我把这个 bug 确认关闭。」

## 3. 日常管理与卸载

- **选择要移除的助手**。只清理 BugPilot 管理的内容，默认保留共享邀请码和桥接器。
  ```sh
  python3 bin/install_plugin.py --uninstall
  ```
- **清理共享凭据和桥接器**时，在移除最后一个助手的命令中加 `--remove-credentials`，或全部卸载后执行 `python3 bin/install_plugin.py --uninstall --all --remove-credentials`。其他助手仍在使用时会停止操作。
- **邀请码重置后**运行 `python3 bin/install_plugin.py --update-credentials`，勾选所有已接入的助手并输入新邀请码。
- **非交互安装和卸载**必须指定 `--agent zcode`（可重复）、`--all` 或 `--path <自定义技能目录>`。`--list` 只查看检测结果。
- **同名冲突**时请先核对并备份原有文件。脚本只更新或移除指纹匹配的受管文件和 MCP 条目，保留额外文件。旧版缺少受管记录、文件被手改或路径含符号链接时，不会接管这些内容。

核对管理员提供的 HTTPS 地址与证书。HTTP 仅限回环。更换服务地址后请重新提供对应的邀请码。请勿将邀请码粘贴到对话、日志或命令行参数中。

## 4. 原生支持自定义 HTTP 请求头的 MCP 客户端（可选零文件直连）

- **Endpoint**：`{shown_url.rstrip("/")}/api/mcp`
- **Header**：`Authorization: Bearer <你的个人邀请码>`
"""


def _distribution_origin(raw: str) -> str:
    if not raw.strip():
        return ""
    endpoint = plugin.normalize_mcp_url(raw)
    if not endpoint or urlparse(endpoint).path != "/api/mcp":
        raise ValueError("只可导出 BugPilot 服务地址，不能包含账号、邀请码或其他路径")
    return endpoint.removesuffix("/api/mcp")


def build_portable_plugin_zip(
    base_url: str, *, root_cert_pem: bytes | None = None
) -> bytes:
    """Create an in-memory `.zip` of the desensitized cross-platform BugPilot Plugin."""
    clean_base = _distribution_origin(base_url)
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

        add_file("LICENSE", (db.RELEASE / "LICENSE").read_bytes())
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
        _distribution_origin(url_override)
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
    plan = plugin.Changes()
    plan.set(dest, archive)
    plan.apply()
    return {
        "ok": True,
        "output": str(dest.resolve()),
        "base_url": base_url,
        "mcp_url": f"{base_url}/api/mcp",
        "bundled_ca": bool(root_pem),
        "size": len(archive),
    }
