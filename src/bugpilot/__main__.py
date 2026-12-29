import argparse
import getpass
import io
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import webbrowser
from pathlib import Path

from pydantic import ValidationError

from . import __version__, agents, cert, db, domain, projects
from .cli_ui import (
    Option,
    RUN_RESULT_META,
    UI,
    display_width,
    pad,
    shorten_path,
)
from .models import Cloudflare, Project

_LOOPBACK_HINT = "当前仅本机访问。若要开放局域网，请核对私有 IPv4 并确认后运行安装器 upgrade --lan-ip <本机私有 IPv4>，普通升级会保留仅本机设置。"

# README 5.5: the tunnel job is scoped to the current login session.
TUNNEL_START = 'launchctl submit -l local.bugpilot.tunnel -- "$HOME/.local/bin/bugpilot" site --connect'

_HELP_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "项目与状态",
        (
            ("init", "登记当前 Git 仓库，重复运行保留历史和暂停状态"),
            ("inspect", "只读检查项目技术栈、开发规范、版本管理器与 SDK 就绪状态"),
            ("guide", "管理项目托管开发规范、工具链兜底与隔离沙箱测试验证"),
            ("projects", "列出本机项目"),
            ("status", "显示项目与 Agent 状态"),
            ("open", "在浏览器打开项目页面（--entry lan | external）"),
            ("clean", "清理已关闭问题的历史隔离工作树（可选清理已合入修复分支）"),
            ("remove", "从 BugPilot 移除已登记项目（不触碰原 Git 仓库）"),
        ),
    ),
    (
        "自动修复与日志",
        (
            ("run", "立即执行当前项目队列（--all 轮询全部）"),
            ("log", "查看运行日志（-f 实时跟随，-i 选择历史运行）"),
            ("pause", "暂停后续自动领取"),
            ("resume", "重新检测后恢复自动领取"),
            ("access", "更改项目访问模式（lan | both）"),
        ),
    ),
    (
        "身份与邀请码",
        (
            ("admin", "显示管理员的名字与邀请码"),
            ("code", "显示各项目成员的名字与邀请码"),
            ("admin-code", "创建或轮换管理员码，同时撤销旧管理员会话"),
        ),
    ),
    (
        "服务与诊断",
        (
            ("doctor", "检查服务、Agent、证书与运行时（-v 显示完整 PATH）"),
            (
                "domain",
                "局域网自有域名真证书（阿里云 / Cloudflare DNS-01 自动签发与续期）",
            ),
            ("cert", "局域网根证书：展示指纹与扫码安装码、导出公开证书或信任本机 Mac"),
            ("agents", "管理 Pi 模型目录缓存（agents refresh 立即刷新）"),
            (
                "connect",
                "将 BugPilot 插件（Skill + MCP）安装到本机 AI 助手或导出跨电脑插件包",
            ),
            ("mcp", "启动本机 BugPilot MCP（stdio）服务"),
            ("start", "启动 BugPilot 后台服务并检查外网隧道"),
            ("restart", "重启 BugPilot 网页服务并检查外网隧道"),
            ("stop", "停止全部 BugPilot 后台服务，数据保留"),
        ),
    ),
    (
        "外网与预览",
        (
            ("site", "检查或配置免自购域名的 workers.dev 入口"),
            ("cloudflare", "登记 Access 身份参数（不自动开启公网）"),
            ("wechat", "微信小程序隔离预览登记与工具管理"),
            ("android", "Android 安装包预览登记与构建配方管理"),
            ("ios", "iOS 安装包预览登记与构建配方管理"),
            (
                "static-preview",
                "网页静态预览：登记、查看、启停或删除纯静态 / Vue / React / Vite 预览",
            ),
            ("notify", "企业微信通知配置、成员绑定、群聊查询与测试"),
            ("serve", "启动仅监听回环地址的服务"),
        ),
    ),
)

_GLOBAL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("-h, --help", "显示帮助信息"),
    ("-V, --version", "显示版本号"),
    ("--plain", "强制纯文本输出，禁用色彩与交互菜单"),
    ("--no-input", "跳过交互提示与命令后可选操作"),
)


def format_root_help(ui: UI | None = None) -> str:
    ui = ui or UI()
    lines: list[str] = []
    if ui.styled:
        lines.append(
            f"{ui.dim('┌')}  {ui.brand_tag('BugPilot')}  {ui.dim(f'v{__version__} · 提报 · Agent 修复 · 复测')}"
        )
        lines.append(
            f"{ui.dim('│')}  {ui.dim('用法：')} {ui.bold('bugpilot')} {ui.cyan('[命令]')} {ui.dim('[选项]')}"
        )
        lines.append(
            f"{ui.dim('│')}  {ui.dim('提示：')} 直接运行 {ui.cyan('bugpilot')} 可进入交互式命令菜单"
        )
    else:
        lines.append(f"BugPilot {__version__} · 提报 · Agent 修复 · 复测")
        lines.append("用法：bugpilot [命令] [选项]")

    col_w = max(display_width(name) for _, items in _HELP_GROUPS for name, _ in items)
    col_w = max(col_w, max(display_width(opt) for opt, _ in _GLOBAL_OPTIONS)) + 2

    for group, items in _HELP_GROUPS:
        if ui.styled:
            lines.append(ui.dim("│"))
            lines.append(f"{ui.cyan('◇')}  {ui.bold(group)}")
        else:
            lines.append("")
            lines.append(f"{group}：")
        for name, desc in items:
            if ui.styled:
                lines.append(f"{ui.dim('│')}  {ui.cyan(pad(name, col_w))} {desc}")
            else:
                lines.append(f"  {pad(name, col_w)} {desc}")

    if ui.styled:
        lines.append(ui.dim("│"))
        lines.append(f"{ui.cyan('◇')}  {ui.bold('全局选项')}")
    else:
        lines.append("")
        lines.append("全局选项：")
    for flag, desc in _GLOBAL_OPTIONS:
        if ui.styled:
            lines.append(f"{ui.dim('│')}  {ui.yellow(pad(flag, col_w))} {desc}")
        else:
            lines.append(f"  {pad(flag, col_w)} {desc}")

    if ui.styled:
        lines.append(ui.dim("│"))
        lines.append(
            f"{ui.dim('└')}  {ui.dim('查看子命令参数：')} {ui.cyan('bugpilot <命令> --help')}"
        )
    else:
        lines.append("")
        lines.append("查看子命令参数：bugpilot <命令> --help")
    return "\n".join(lines) + "\n"


class _BugPilotParser(argparse.ArgumentParser):
    def error(self, message):
        if getattr(self, "json_errors", False):
            print(
                json.dumps(
                    {"ok": False, "error": "命令参数错误，请检查子命令和选项。"},
                    ensure_ascii=False,
                )
            )
            self.exit(2)
        super().error(message)

    def format_help(self) -> str:
        if self.prog == "bugpilot":
            return format_root_help(UI(plain="--plain" in sys.argv))
        return super().format_help()


def _enable_json_errors(target: argparse.ArgumentParser) -> None:
    target.json_errors = True
    for action in target._actions:
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                _enable_json_errors(sub)


def _add_global_flags(target: argparse.ArgumentParser) -> None:
    target.add_argument(
        "--plain",
        action="store_true",
        default=argparse.SUPPRESS,
        help="强制纯文本输出，禁用色彩与交互菜单",
    )
    target.add_argument(
        "--no-input",
        action="store_true",
        default=argparse.SUPPRESS,
        help="跳过交互提示与命令后可选操作",
    )


def parser(*, json_errors=False) -> argparse.ArgumentParser:
    cli = _BugPilotParser(prog="bugpilot", description="BugPilot 本机多项目 Bug 管理")
    cli.add_argument(
        "-V", "--version", action="version", version=f"BugPilot {__version__}"
    )
    _add_global_flags(cli)
    cmds = cli.add_subparsers(dest="cmd", required=False)

    init = cmds.add_parser(
        "init", allow_abbrev=False, help="登记当前 Git 仓库，重复运行保留历史和暂停状态"
    )
    _add_global_flags(init)
    init.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=None,
        help="目标 Git 仓库目录，默认当前工作目录",
    )
    init.add_argument(
        "--repo", type=Path, action="append", default=[], help="关联仓库，可重复"
    )
    init.add_argument("--name")
    init.add_argument(
        "--expect-registration",
        action="append",
        help="按主仓及 --repo 顺序传入各目录 inspect 的 registration_snapshot，状态改变时停止",
    )
    init.add_argument(
        "--allow-model-data",
        action="store_true",
        help="已获准将新增仓库的源码片段、规范、问题、评论和截图发送给模型服务商",
    )
    init.add_argument(
        "--allow-shared-repo",
        action="store_true",
        help="已确认让多个局域网项目独立使用同一仓库，各自控制修复和暂停",
    )
    init.add_argument(
        "--access",
        choices=("lan", "both"),
        help="直接选择访问范围，仍需确认模型数据授权",
    )
    init.add_argument(
        "--branch",
        metavar="BRANCH",
        default=None,
        help="指定项目主分支（修复起点与合入目标）",
    )
    merge_group = init.add_mutually_exclusive_group()
    merge_group.add_argument(
        "--auto-merge",
        dest="auto_merge",
        action="store_true",
        default=None,
        help="开启复测确认后自动合入本地主分支（仅限单仓库项目）",
    )
    merge_group.add_argument(
        "--no-auto-merge",
        dest="auto_merge",
        action="store_false",
        help="关闭复测确认后自动合入本地主分支",
    )
    init.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="非交互登记并输出 JSON（不含邀请码）。首次或新增仓库需 --allow-model-data",
    )

    inspect_cmd = cmds.add_parser(
        "inspect", help="只读检查项目技术栈、开发规范、版本管理器与 SDK 就绪状态"
    )
    _add_global_flags(inspect_cmd)
    inspect_cmd.add_argument(
        "path",
        nargs="?",
        type=Path,
        default=None,
        help="目标项目目录，默认当前工作目录",
    )
    inspect_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以原始 JSON 输出环境与技术栈诊断结果",
    )

    guide_cmd = cmds.add_parser(
        "guide", help="管理项目托管开发规范、工具链兜底与隔离沙箱测试验证"
    )
    _add_global_flags(guide_cmd)
    guide_sub = guide_cmd.add_subparsers(dest="guide_action", required=True)

    guide_show = guide_sub.add_parser(
        "show", help="查看项目各仓库的主分支规范、托管规范与工具链兜底状态"
    )
    _add_global_flags(guide_show)
    guide_show.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    guide_show.add_argument("--repo", metavar="REPO", help="按关联仓库目录名或路径筛选")
    guide_show.add_argument(
        "--json", action="store_true", dest="as_json", help="以原始 JSON 输出结果"
    )

    guide_set = guide_sub.add_parser(
        "set", help="保存或更新托管开发规范与仓库级沙箱工具链兜底版本"
    )
    _add_global_flags(guide_set)
    guide_set.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    guide_set.add_argument(
        "--repo", metavar="REPO", help="多仓库项目指定目标仓库名或路径"
    )
    guide_src = guide_set.add_mutually_exclusive_group()
    guide_src.add_argument(
        "--stdin", action="store_true", help="从标准输入读取 UTF-8 Markdown 规范正文"
    )
    guide_src.add_argument(
        "--file",
        type=Path,
        metavar="PATH",
        help="从指定文件读取 UTF-8 Markdown 规范正文",
    )
    guide_set.add_argument(
        "--toolchain",
        action="append",
        default=[],
        metavar="TOOL=VERSION",
        help="登记缺少版本文件时的沙箱兜底版本（如 node=18.20.8，传 node= 移除该项）",
    )
    guide_set.add_argument(
        "--clear-toolchains",
        action="store_true",
        help="清空该仓库已登记的所有沙箱工具链兜底版本",
    )
    guide_set.add_argument(
        "--json", action="store_true", dest="as_json", help="以原始 JSON 输出结果"
    )

    guide_export = guide_sub.add_parser(
        "export", help="导出内部托管开发规范内容（默认输出到标准输出，不自动改动仓库）"
    )
    _add_global_flags(guide_export)
    guide_export.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    guide_export.add_argument(
        "--repo", metavar="REPO", help="多仓库项目指定目标仓库名或路径"
    )
    guide_export.add_argument(
        "--output", type=Path, metavar="PATH", help="可选导出目标文件路径"
    )
    guide_export.add_argument(
        "--force", action="store_true", help="允许覆盖已存在的 --output 目标文件"
    )

    guide_remove = guide_sub.add_parser(
        "remove", help="删除内部托管开发规范（默认一并清除沙箱工具链兜底）"
    )
    _add_global_flags(guide_remove)
    guide_remove.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    guide_remove.add_argument(
        "--repo", metavar="REPO", help="多仓库项目指定目标仓库名或路径"
    )
    guide_remove.add_argument(
        "--keep-toolchains",
        action="store_true",
        help="仅删除托管规范，保留工具链兜底版本",
    )
    guide_remove.add_argument(
        "--json", action="store_true", dest="as_json", help="以原始 JSON 输出结果"
    )

    guide_verify = guide_sub.add_parser(
        "verify",
        help="在主分支快照与同款 Seatbelt 沙箱中实测运行测试/构建命令并预热依赖缓存",
    )
    _add_global_flags(guide_verify)
    guide_verify.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    guide_verify.add_argument(
        "--repo", metavar="REPO", help="多仓库项目指定目标仓库名或路径"
    )
    guide_verify.add_argument(
        "--command",
        "-c",
        metavar="CMD",
        help="要在隔离沙箱内执行的 shell 验证命令（如 'npm ci && npm test'）",
    )
    guide_verify.add_argument(
        "--timeout",
        type=int,
        default=300,
        metavar="SECONDS",
        help="单次验证超时秒数（1–900，默认 300）",
    )
    guide_verify.add_argument(
        "--json", action="store_true", dest="as_json", help="以原始 JSON 输出验证结果"
    )
    guide_verify.add_argument(
        "verify_argv",
        nargs=argparse.REMAINDER,
        help="也可用 `-- <命令...>` 传入要执行的验证命令",
    )

    remove_cmd = cmds.add_parser(
        "remove",
        help="从 BugPilot 移除已登记项目（不删除或修改原 Git 仓库）",
    )
    _add_global_flags(remove_cmd)
    remove_cmd.add_argument(
        "project_id",
        nargs="?",
        metavar="ID",
        help="要移除的项目编号（如 P0001）；省略时按当前目录识别或在交互终端选择",
    )
    remove_cmd.add_argument(
        "--project",
        metavar="ID",
        help="指定要移除的项目编号（与位置参数等效）",
    )
    remove_cmd.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="跳过交互二次确认直接移除（非交互或 --json 模式必填）",
    )
    remove_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以原始 JSON 输出结果（须配合 --yes）",
    )

    clean_cmd = cmds.add_parser(
        "clean",
        help="清理已关闭问题（或已移除项目）的历史隔离工作树，可选清理已合入主分支的修复分支",
    )
    _add_global_flags(clean_cmd)
    clean_cmd.add_argument(
        "--project",
        metavar="ID",
        help="仅检查或清理指定项目编号（如 P0001）；省略时扫描全部项目",
    )
    clean_cmd.add_argument(
        "--branches",
        action="store_true",
        help="同时删除已关闭且修复提交已合入登记主分支的本地 bugpilot/bug-* 分支",
    )
    clean_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="仅列出可安全清理的工作树与预计释放空间，不执行删除",
    )
    clean_cmd.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="跳过交互二次确认直接清理（非交互或非 --dry-run 的 --json 模式必填）",
    )
    clean_cmd.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="以原始 JSON 输出扫描或清理结果",
    )

    for name, help_text in (
        ("projects", "列出本机项目"),
        ("doctor", "检查服务、证书与运行时"),
        ("admin", "显示管理员的名字与邀请码"),
        ("code", "显示各项目成员的名字与邀请码"),
        ("admin-code", "创建或轮换管理员码，同时撤销旧管理员会话"),
        ("start", "启动 BugPilot 后台服务并检查外网隧道"),
        ("restart", "重启 BugPilot 网页服务并检查外网隧道"),
        ("stop", "停止全部 BugPilot 后台服务，数据保留"),
    ):
        sub = cmds.add_parser(name, help=help_text)
        _add_global_flags(sub)
        if name in {"start", "restart"}:
            sub.add_argument(
                "--alias",
                default="",
                help="可选将当前路由器（按网关 MAC 指纹）绑定为自有域名别名（如 office、home）后再同步重启",
            )
        if name == "doctor":
            sub.add_argument(
                "-v", "--verbose", action="store_true", help="显示完整 PATH 等详细信息"
            )
            sub.add_argument(
                "--json",
                action="store_true",
                dest="as_json",
                help="以原始 JSON 输出系统体检结果（不含凭据）",
            )

    for name, help_text in (
        ("status", "显示项目与 Agent 状态"),
        ("open", "访问项目页面，可选局域网或外网"),
        ("pause", "暂停后续自动领取"),
        ("resume", "重新检测后恢复自动领取"),
        ("run", "立即执行当前项目队列"),
        ("access", "更改项目访问模式"),
    ):
        sub = cmds.add_parser(name, help=help_text)
        _add_global_flags(sub)
        sub.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
        if name == "open":
            sub.add_argument(
                "--entry",
                choices=("lan", "external"),
                help="打开的入口：lan 局域网、external 外网；不带时交互终端先选择",
            )
        if name == "access":
            sub.add_argument("mode", choices=("lan", "both"))
        if name == "run":
            sub.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)
            sub.add_argument("--all", action="store_true", help="轮询所有项目")
            sub.add_argument(
                "--drain-requests", action="store_true", help=argparse.SUPPRESS
            )
            sub.add_argument(
                "--drain-merges", action="store_true", help=argparse.SUPPRESS
            )

    log_cmd = cmds.add_parser("log", help="查看一次运行的 Agent 修复日志")
    _add_global_flags(log_cmd)
    log_cmd.add_argument("run", nargs="?", type=int, help="运行编号，默认最近一次")
    log_cmd.add_argument(
        "-f", "--follow", action="store_true", help="持续显示新增事件，Ctrl+C 退出"
    )
    log_cmd.add_argument(
        "-i", "--pick", action="store_true", help="从最近运行记录中交互选择"
    )

    serve = cmds.add_parser("serve", help="启动仅监听回环地址的服务")
    serve.add_argument("--entry", choices=("lan", "external"), required=True)
    serve.add_argument("--port", type=int, help=argparse.SUPPRESS)

    preview_worker = cmds.add_parser("preview-worker", help=argparse.SUPPRESS)
    preview_worker.add_argument("run_id", type=int)
    cmds.add_parser("wechat-worker", help=argparse.SUPPRESS)
    cmds.add_parser("android-worker", help=argparse.SUPPRESS)
    cmds.add_parser("ios-worker", help=argparse.SUPPRESS)
    # 安装器重绑局域网地址或停止服务后调用：刷新二维码、同步/停止活跃网页预览。
    cmds.add_parser("refresh-qr", help=argparse.SUPPRESS)
    cmds.add_parser("preview-stop", help=argparse.SUPPRESS)
    preview_rebind = cmds.add_parser("preview-rebind", help=argparse.SUPPRESS)
    preview_rebind.add_argument("--ip", default="", help=argparse.SUPPRESS)

    from .previews import android as android_preview
    from .previews import ios as ios_preview
    from .previews import wechat as wechat_preview

    android_preview.parser(cmds)
    ios_preview.parser(cmds)
    wechat_preview.parser(cmds)
    for name in ("android", "ios", "wechat"):
        sub = cmds.choices[name]
        _add_global_flags(sub)
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                for leaf in action.choices.values():
                    _add_global_flags(leaf)

    static_preview = cmds.add_parser(
        "static-preview",
        help="网页静态预览：登记、查看、启停或删除纯静态 / Vue / React / Vite 预览",
    )
    static_commands = static_preview.add_subparsers(dest="static_action", required=True)
    for name, help_text in (
        ("set", "登记当前项目的网页静态预览（交互向导或参数模式）"),
        ("show", "显示静态预览登记与状态"),
        ("enable", "启用静态预览"),
        ("disable", "停用静态预览"),
        ("remove", "删除静态预览登记"),
    ):
        command = static_commands.add_parser(name, help=help_text)
        _add_global_flags(command)
        command.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
        command.add_argument(
            "--json",
            action="store_true",
            dest="as_json",
            help="以原始 JSON 输出结果",
        )
        if name == "set":
            command.add_argument(
                "--mode",
                choices=("direct", "script", "node"),
                default=None,
                help="构建模式：direct（免构建直出）、script（本地脚本）、node（npm 构建）",
            )
            command.add_argument(
                "--dir",
                dest="project_dir",
                default=None,
                help="前端工程相对子目录（默认 .）",
            )
            command.add_argument(
                "--script",
                default=None,
                help="构建脚本（script 模式填相对路径如 build.sh；node 模式填 npm script 名如 build）",
            )
            command.add_argument(
                "--dist",
                default=None,
                help="相对工程目录的产物路径（如 .、dist、dist/sites、build、out）",
            )
            command.add_argument(
                "--install-network",
                choices=("none", "https"),
                default=None,
                help="node 模式依赖安装网络策略：https（默认受控 443+DNS）或 none（仅离线缓存）",
            )
            command.add_argument(
                "--build-network",
                choices=("none", "https"),
                default=None,
                help="编译期网络策略：none（默认断网）或 https",
            )
            command.add_argument(
                "--access",
                choices=("loopback", "lan"),
                default=None,
                help="访问范围：lan（局域网 HTTPS，支持手机扫码）或 loopback（仅本机 127.0.0.1）",
            )
            command.add_argument(
                "--spa",
                action=argparse.BooleanOptionalAction,
                default=None,
                help="是否启用 SPA 路由回退（--no-spa 适用于多页纯静态站点）",
            )
            command.add_argument(
                "--csp",
                dest="csp_mode",
                choices=("standard", "strict"),
                default=None,
                help="响应安全策略：standard（允许远程 HTTPS 图片/字体）或 strict（严格离线）",
            )
            command.add_argument(
                "--node",
                default=None,
                help="可选兜底 Node.js 版本（如 24.20.0）",
            )
            command.add_argument(
                "--restore",
                action="append",
                default=None,
                help="可重复：编译期只读挂回的未入库配置文件路径",
            )
            command.add_argument(
                "--watch",
                action="append",
                default=None,
                help="可重复：仅修复改动命中这些相对路径前缀时才自动触发静态预览",
            )
            command.add_argument(
                "--enable",
                action="store_true",
                default=None,
                help="登记后立即启用静态预览",
            )
            command.add_argument(
                "--auto-preview",
                action="store_true",
                default=None,
                help="修复完成后自动构建并启动静态预览（同时启用静态预览）",
            )

    agents_cmd = cmds.add_parser(
        "agents", help="管理 Pi 模型目录缓存（agents refresh 立即刷新）"
    )
    _add_global_flags(agents_cmd)
    agents_sub = agents_cmd.add_subparsers(dest="agents_action", required=True)
    agents_refresh = agents_sub.add_parser(
        "refresh", help="立即刷新 Pi 模型目录与服务商就绪状态并写入共享快照"
    )
    _add_global_flags(agents_refresh)

    notify_cmd = cmds.add_parser(
        "notify", help="企业微信通知配置、成员绑定、群聊查询与测试"
    )
    _add_global_flags(notify_cmd)
    notify_cmd.add_argument(
        "--drain",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    notify_sub = notify_cmd.add_subparsers(dest="notify_action")
    for name, help_text in (
        ("status", "查看 wecom-cli 状态、全局开关与发送统计"),
        ("enable", "开启全局企业微信通知"),
        ("disable", "关闭全局企业微信通知"),
        ("bind", "交互式绑定管理员或成员的企业微信账号"),
        ("sessions", "列出机器人最近活跃的企业微信单聊/群聊"),
    ):
        sub_p = notify_sub.add_parser(name, help=help_text)
        _add_global_flags(sub_p)
    search_p = notify_sub.add_parser("search", help="按姓名或别名搜索企业微信成员")
    _add_global_flags(search_p)
    search_p.add_argument("keyword", help="成员姓名、别名或关键词")
    bind_grp = notify_sub.add_parser("bind-group", help="为项目绑定企业微信群抄送")
    _add_global_flags(bind_grp)
    bind_grp.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    bind_grp.add_argument("--clear", action="store_true", help="取消项目的群聊绑定")
    test_p = notify_sub.add_parser("test", help="发送一条企业微信测试消息")
    _add_global_flags(test_p)
    test_p.add_argument("chat_id", help="目标成员 userid 或群 chat_id")

    site = cmds.add_parser("site", help="检查或配置免自购域名的 workers.dev 入口")
    _add_global_flags(site)
    action = site.add_mutually_exclusive_group()
    action.add_argument(
        "--init-config",
        action="store_true",
        help="创建私有 site.toml 空白模板，不覆盖已有文件",
    )
    action.add_argument(
        "--apply",
        action="store_true",
        help="从 site.toml 或命令行参数开通 Cloudflare 资源",
    )
    action.add_argument(
        "--update",
        action="store_true",
        help="将最新外网网关脚本更新部署至本机已开通的 workers.dev 站点",
    )
    action.add_argument("--connect", action="store_true", help="前台运行已配置的隧道")
    site.add_argument("--account-id", help="Cloudflare 账号 ID")
    site.add_argument("--admin-email", help="Access 管理员登录邮箱")
    site.add_argument(
        "--allow-email", action="append", default=[], help="额外允许的邮箱，可重复"
    )

    cf = cmds.add_parser("cloudflare", help="登记 Access 身份参数（不自动开启公网）")
    _add_global_flags(cf)
    for key in ("team", "aud", "hostname", "admin-email"):
        cf.add_argument("--" + key, required=True)

    cert_cmd = cmds.add_parser(
        "cert", help="查看局域网根证书、打印扫码引导二维码、导出公开证书或信任本机 Mac"
    )
    _add_global_flags(cert_cmd)
    cert_cmd.add_argument("--json", dest="as_json", action="store_true")
    cert_cmd.add_argument("--no-qr", action="store_true", help="不打印终端二维码")
    cert_sub = cert_cmd.add_subparsers(dest="cert_action")
    cert_show = cert_sub.add_parser(
        "show", help="显示根证书指纹、引导页地址与扫码二维码"
    )
    _add_global_flags(cert_show)
    cert_show.add_argument("--json", dest="as_json", action="store_true")
    cert_show.add_argument("--no-qr", action="store_true", help="不打印终端二维码")
    cert_export = cert_sub.add_parser(
        "export",
        help="仅导出公开证书文件（.crt/.cer/.mobileconfig 与指纹说明，不含私钥）",
    )
    _add_global_flags(cert_export)
    cert_export.add_argument(
        "target",
        nargs="?",
        default="bugpilot-cert",
        help="导出目录（默认当前目录下的 bugpilot-cert）",
    )
    cert_export.add_argument("--json", dest="as_json", action="store_true")
    cert_trust = cert_sub.add_parser(
        "trust-mac",
        help="核对指纹并确认后，将公开根证书加入当前用户的 macOS 登录钥匙串 SSL 信任",
    )
    _add_global_flags(cert_trust)

    domain_cmd = cmds.add_parser(
        "domain",
        help="配置局域网自有域名真 HTTPS 证书（阿里云 DNS / Cloudflare DNS + Let's Encrypt）",
    )
    _add_global_flags(domain_cmd)
    domain_cmd.add_argument("--json", dest="as_json", action="store_true")
    domain_sub = domain_cmd.add_subparsers(dest="domain_action")
    domain_show = domain_sub.add_parser("show", help="查看当前局域网自有域名与证书状态")
    _add_global_flags(domain_show)
    domain_show.add_argument("--json", dest="as_json", action="store_true")

    domain_set = domain_sub.add_parser(
        "set", help="向导或传参绑定自有局域网域名并自动签发 Let's Encrypt 证书"
    )
    _add_global_flags(domain_set)
    domain_set.add_argument("--provider", choices=("aliyun", "cloudflare"))
    domain_set.add_argument(
        "--hostname", help="局域网基准域名（如 bugpilot.example.com）"
    )
    domain_set.add_argument(
        "--wildcard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="签发通配符真证书（*.<域名> + <域名>，默认开启，用于网段别名与零缓存递增代号）",
    )
    domain_set.add_argument(
        "--alias",
        default="",
        help="可选为当前网段（或 --cidr）绑定子域别名（例如 office、home）",
    )
    domain_set.add_argument(
        "--cidr",
        default="",
        help="配合 --alias 指定私有网段或 IP（默认当前局域网 /24）",
    )
    domain_set.add_argument(
        "--fallback-prefix",
        default=domain.DEFAULT_FALLBACK_PREFIX,
        help="零缓存递增代号前缀（默认 lan，产出 lan1、lan2…）",
    )
    domain_set.add_argument("--email", default="", help="可选 Let's Encrypt 通知邮箱")
    domain_set.add_argument("--ip", default="", help="可选指定本机私有 IPv4")
    domain_set.add_argument("--json", dest="as_json", action="store_true")

    domain_alias = domain_sub.add_parser(
        "alias",
        help="管理按局域网网段绑定的子域别名（如公司 office、家里 home），切网互不覆盖",
    )
    _add_global_flags(domain_alias)
    domain_alias.add_argument("--json", dest="as_json", action="store_true")
    domain_alias_sub = domain_alias.add_subparsers(dest="alias_action")
    domain_alias_list = domain_alias_sub.add_parser(
        "list", help="列出已绑定的网段别名映射"
    )
    _add_global_flags(domain_alias_list)
    domain_alias_list.add_argument("--json", dest="as_json", action="store_true")
    domain_alias_set = domain_alias_sub.add_parser(
        "set",
        help="将当前路由器（默认按网关 MAC 精确识别，或 --cidr 指定网段）绑定到子域别名",
    )
    _add_global_flags(domain_alias_set)
    domain_alias_set.add_argument("alias", help="子域别名（如 office、home）")
    domain_alias_set.add_argument(
        "--cidr",
        default="",
        help="可选按私有网段或路由器网关 MAC（gw:xx:...）绑定；省略则自动绑定当前路由器网关 MAC",
    )
    domain_alias_set.add_argument("--json", dest="as_json", action="store_true")
    domain_alias_remove = domain_alias_sub.add_parser(
        "remove", help="移除指定别名或网段映射"
    )
    _add_global_flags(domain_alias_remove)
    domain_alias_remove.add_argument(
        "target", help="要移除的别名（如 home）、完整子域名或网段"
    )
    domain_alias_remove.add_argument("--json", dest="as_json", action="store_true")

    domain_renew = domain_sub.add_parser(
        "renew", help="立即续期局域网自有域名证书并重载 Caddy"
    )
    _add_global_flags(domain_renew)
    domain_renew.add_argument("--json", dest="as_json", action="store_true")

    domain_sync = domain_sub.add_parser(
        "sync-dns", help="将自有域名 A 记录同步为当前本机私有 IPv4"
    )
    _add_global_flags(domain_sync)
    domain_sync.add_argument(
        "--ip", default="", help="指定要同步的私有 IPv4（默认自动探测）"
    )
    domain_sync.add_argument(
        "--quiet", action="store_true", help="静默模式（供自动重绑调用）"
    )
    domain_sync.add_argument("--json", dest="as_json", action="store_true")

    domain_remove = domain_sub.add_parser(
        "remove", help="移除本机自有域名配置与证书，切回 Caddy 自签根证书"
    )
    _add_global_flags(domain_remove)
    domain_remove.add_argument("--yes", action="store_true", help="跳过交互确认")
    domain_remove.add_argument("--json", dest="as_json", action="store_true")

    mcp_cmd = cmds.add_parser(
        "mcp", help="启动 BugPilot MCP（stdio JSON-RPC 2.0）服务供外部 AI 助手调用"
    )
    _add_global_flags(mcp_cmd)
    mcp_cmd.add_argument(
        "--url",
        default="",
        help="可选指定 BugPilot 服务地址（默认连接本机运行中的回环 API 服务）",
    )
    mcp_cmd.add_argument(
        "--code",
        default="",
        help="可选指定个人邀请码（本机回环默认读取受管管理员身份，无需落盘明文配置）",
    )
    mcp_cmd.add_argument(
        "--ca-cert",
        default="",
        help="可选指定局域网公开根证书路径（root.crt）",
    )

    from .agent_connect import SUPPORTED_AGENTS

    connect_cmd = cmds.add_parser(
        "connect",
        help="将 BugPilot 插件（Skill + MCP）同步到本机 AI 助手，或导出供其他电脑使用的跨平台插件包",
    )
    _add_global_flags(connect_cmd)
    connect_cmd.add_argument(
        "--agent",
        action="append",
        choices=SUPPORTED_AGENTS,
        default=[],
        help="指定要操作的 AI 助手（可重复；省略时在交互终端使用空格键勾选）",
    )
    connect_cmd.add_argument(
        "-a",
        "--all",
        dest="all_detected",
        action="store_true",
        help="直接对本机已检测到的全部 AI 助手执行同步，跳过交互勾选",
    )
    connect_cmd.add_argument(
        "--path",
        type=Path,
        default=None,
        metavar="SKILLS_DIR",
        help="仅将内置 Skills 安装到指定的本地 skills 目录，不扫描或修改全局 AI 助手配置",
    )
    connect_cmd.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以原始 JSON 输出结果",
    )
    connect_sub = connect_cmd.add_subparsers(dest="connect_action")

    connect_list = connect_sub.add_parser(
        "list", help="只读列出本机检测到的 AI 助手及 BugPilot 插件安装状态"
    )
    _add_global_flags(connect_list)
    connect_list.add_argument("--json", dest="as_json", action="store_true")

    connect_export = connect_sub.add_parser(
        "export",
        help="导出脱敏的跨平台 AI 助手插件包（.zip，供 Windows / Linux / 其他 Mac 电脑使用）",
    )
    _add_global_flags(connect_export)
    connect_export.add_argument(
        "target",
        nargs="?",
        type=Path,
        default=Path("bugpilot-agent-plugin.zip"),
        help="导出 .zip 路径或目录（默认当前目录下的 bugpilot-agent-plugin.zip）",
    )
    connect_export.add_argument(
        "--url",
        default="",
        help="预填进插件包的服务访问地址（默认自动采用当前局域网 HTTPS 地址）",
    )
    connect_export.add_argument("--json", dest="as_json", action="store_true")

    connect_uninstall = connect_sub.add_parser(
        "uninstall", help="从本机 AI 助手移除由 BugPilot 托管的插件、Skills 与 MCP 条目"
    )
    _add_global_flags(connect_uninstall)
    connect_uninstall.add_argument(
        "--agent",
        action="append",
        choices=SUPPORTED_AGENTS,
        default=[],
        help="仅卸载指定的 AI 助手（省略时在交互终端使用空格键勾选）",
    )
    connect_uninstall.add_argument(
        "-a",
        "--all",
        dest="all_detected",
        action="store_true",
        help="直接移除本机全部已安装的受管 BugPilot 插件条目，跳过交互勾选",
    )
    connect_uninstall.add_argument(
        "--path",
        type=Path,
        default=None,
        metavar="SKILLS_DIR",
        help="仅从指定的本地 skills 目录移除受管的 BugPilot Skills",
    )
    connect_uninstall.add_argument("--json", dest="as_json", action="store_true")

    if json_errors:
        _enable_json_errors(cli)
    return cli


def write_qr(info: Project):
    """Save the project's QR code for its current link; returns the path and matrix."""
    import qrcode

    directory = db.home() / "qr"
    directory.mkdir(mode=0o700, exist_ok=True)
    link = directory / f"{info.id}.png"
    matrix = qrcode.QRCode(border=3, box_size=9)
    matrix.add_data(info.url)
    matrix.make_image().save(link)
    return link, matrix


def refresh_qr_codes() -> None:
    with db.connect() as conn:
        for row in conn.execute("SELECT * FROM projects ORDER BY id"):
            write_qr(db.project(conn, row))


def binding_stale() -> bool:
    """安装器绑定的私有 IPv4 已离开本机时，Caddy 无法监听，需要重绑。"""
    ip = os.getenv("BUGPILOT_LAN_IP", "")
    if not ip:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((ip, 0))
        except OSError:
            return True
    return False


def _preview_status_summary(info: Project) -> str:
    """Concise summary of configured build preview platforms for `status` / `show`."""
    parts: list[str] = []
    if info.wechat and info.wechat.configured:
        flags = ["已启用" if info.wechat.enabled else "未启用"]
        if info.wechat.enabled and info.wechat.auto_preview:
            flags.append("自动出码")
        if info.wechat.watch:
            flags.append(f"监听 {len(info.wechat.watch)} 项")
        parts.append(f"微信小程序（{'·'.join(flags)}）")
    if info.android and info.android.configured:
        flags = ["已启用" if info.android.enabled else "未启用"]
        if (
            info.android.enabled
            and info.android.auto_build
            and info.android.build_ready
        ):
            flags.append("自动构建")
        elif not info.android.build_ready:
            flags.append("仅上传")
        if info.android.watch:
            flags.append(f"监听 {len(info.android.watch)} 项")
        parts.append(f"Android（{'·'.join(flags)}）")
    if info.ios and info.ios.configured:
        flags = ["已启用" if info.ios.enabled else "未启用"]
        if info.ios.enabled and info.ios.auto_build and info.ios.build_ready:
            flags.append("自动构建")
        elif not info.ios.build_ready:
            flags.append("仅上传")
        if info.ios.watch:
            flags.append(f"监听 {len(info.ios.watch)} 项")
        parts.append(f"iOS（{'·'.join(flags)}）")
    return " · ".join(parts)


def _strip_shell_path(raw: str) -> Path:
    """Parse a terminal path (supporting drag-and-drop quotes/escapes and `~`)."""
    text = raw.strip()
    if not text:
        return Path("")
    try:
        parts = shlex.split(text)
        if len(parts) == 1:
            text = parts[0]
    except ValueError:
        text = text.strip("'\"")
    return Path(text).expanduser()


def _repo_workspace_dirs(repo_path: Path) -> list[str]:
    """Safe workspace subpackage relative dirs from root package.json (if any)."""
    pkg_file = repo_path / "package.json"
    if not pkg_file.is_file() or pkg_file.is_symlink():
        return []
    try:
        pkg = json.loads(pkg_file.read_bytes())
    except (OSError, ValueError):
        return []
    raw = pkg.get("workspaces") if isinstance(pkg, dict) else None
    patterns = (
        raw
        if isinstance(raw, list)
        else raw.get("packages")
        if isinstance(raw, dict) and isinstance(raw.get("packages"), list)
        else []
    )
    found: list[str] = []
    root_resolved = repo_path.resolve()
    for pattern in patterns:
        if (
            not isinstance(pattern, str)
            or not pattern.strip()
            or pattern.startswith(("!", "/"))
            or "\\" in pattern
            or ".." in Path(pattern).parts
        ):
            continue
        cleaned = pattern.strip().rstrip("/")
        if not cleaned:
            continue
        for candidate in sorted(repo_path.glob(cleaned)):
            if (
                candidate.is_symlink()
                or not candidate.is_dir()
                or not candidate.resolve().is_relative_to(root_resolved)
            ):
                continue
            rel = candidate.relative_to(repo_path).as_posix()
            if rel not in found:
                found.append(rel)
    return found


def _wechat_project_dirs(repo_path: Path) -> list[str]:
    """Candidate npm project dirs (root + standalone subdirs with package-lock.json)."""
    found: list[str] = []
    if (repo_path / "package.json").is_file():
        found.append("")
    skip = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        ".cache",
        "docs",
        "tests",
    }
    root_resolved = repo_path.resolve()
    for depth1 in sorted(repo_path.iterdir()):
        if depth1.name in skip or depth1.is_symlink() or not depth1.is_dir():
            continue
        if (depth1 / "package.json").is_file() and (
            depth1 / "package-lock.json"
        ).is_file():
            if depth1.resolve().is_relative_to(root_resolved):
                found.append(depth1.relative_to(repo_path).as_posix())
        for depth2 in sorted(depth1.iterdir()):
            if depth2.name in skip or depth2.is_symlink() or not depth2.is_dir():
                continue
            if (depth2 / "package.json").is_file() and (
                depth2 / "package-lock.json"
            ).is_file():
                if depth2.resolve().is_relative_to(root_resolved):
                    found.append(depth2.relative_to(repo_path).as_posix())
    return found


def _sort_wechat_scripts(scripts: dict, existing: str) -> list[tuple[str, str]]:
    """Order package.json scripts so mp-weixin/build scripts appear first."""

    def rank(name: str) -> tuple[int, str]:
        low = name.lower()
        if existing and name == existing:
            return (0, low)
        if "mp-weixin" in low and "build" in low:
            return (1, low)
        if "mp-weixin" in low or "weixin" in low:
            return (2, low)
        if "mini" in low and "build" in low:
            return (3, low)
        if low.startswith("build"):
            return (4, low)
        return (5, low)

    items = [
        (name, str(cmd).strip())
        for name, cmd in scripts.items()
        if isinstance(name, str) and isinstance(cmd, str) and cmd.strip()
    ]
    items.sort(key=lambda pair: rank(pair[0]))
    return items


def _detect_wechat_dist_candidates(
    repo_path: Path, project_dir: str, existing: str
) -> list[tuple[str, str]]:
    """Collect safe relative mp-weixin output directory candidates (existing builds first)."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(rel: str, hint: str) -> None:
        clean = rel.strip().rstrip("/")
        if clean and clean not in seen:
            seen.add(clean)
            candidates.append((clean, hint))

    if existing:
        add(existing, "当前已登记")
    skip = {".git", "node_modules", ".cache", "unpackage", "docs"}
    root_resolved = repo_path.resolve()
    for root_dir, dirs, files in os.walk(repo_path):
        rel_dir = Path(root_dir).relative_to(repo_path)
        if len(rel_dir.parts) >= 5:
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d for d in dirs if d not in skip and not (Path(root_dir) / d).is_symlink()
        )
        if (
            rel_dir.parts
            and rel_dir.name == "mp-weixin"
            and ("project.config.json" in files or "app.json" in files)
            and Path(root_dir).resolve().is_relative_to(root_resolved)
        ):
            add(rel_dir.as_posix(), "本机已检测到构建产物")
    for ws in _repo_workspace_dirs(repo_path):
        add(f"{ws}/dist/build/mp-weixin", "workspace 默认产物路径")
    default_dist = (
        f"{project_dir}/dist/build/mp-weixin" if project_dir else "dist/build/mp-weixin"
    )
    add(default_dist, "uni-app 默认产物路径")
    return candidates


def _detect_wechat_appid(repo_path: Path, dist: str, existing: str) -> str:
    """Read AppID from existing registration or an already-built project.config.json."""
    from .previews import wechat

    if existing and wechat.APPID.fullmatch(existing):
        return existing
    cfg_file = repo_path / dist / "project.config.json"
    try:
        if cfg_file.is_file() and not cfg_file.is_symlink():
            data = json.loads(cfg_file.read_bytes())
            appid = data.get("appid", "") if isinstance(data, dict) else ""
            if isinstance(appid, str) and wechat.APPID.fullmatch(appid):
                return appid
    except (OSError, ValueError):
        pass
    return ""


def _recent_download_keys(appid: str) -> list[Path]:
    """List up to 5 recent *.key filenames in ~/Downloads (metadata only, never reads contents)."""
    downloads = Path.home() / "Downloads"
    if not downloads.is_dir():
        return []
    found: list[tuple[int, float, Path]] = []
    try:
        for entry in downloads.iterdir():
            if not entry.name.endswith(".key") or entry.is_symlink():
                continue
            try:
                info = entry.lstat()
            except OSError:
                continue
            if (
                not os.path.isfile(entry)
                or info.st_size <= 0
                or info.st_size > 64 * 1024
            ):
                continue
            exact = 0 if appid and appid in entry.name else 1
            found.append((exact, -info.st_mtime, entry))
    except OSError:
        return []
    found.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in found[:5]]


def _detect_ignored_candidates(repo_path: Path, existing: list[str]) -> list[str]:
    """List safe, likely config/cache Git-ignored paths in `repo_path` for multiselect."""
    from . import repair

    found: list[str] = list(existing)
    skip_top = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        "coverage",
        ".DS_Store",
        ".idea",
        ".hbuilderx",
        ".vscode",
        ".zcode",
        ".playwright-mcp",
    }
    try:
        with tempfile.TemporaryDirectory(prefix="bugpilot-wizard-git-") as tmp:
            env = repair._git_env(Path(tmp))
            del env["GIT_LITERAL_PATHSPECS"]
            proc = subprocess.run(
                [
                    repair._GIT,
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(repo_path),
                    "status",
                    "--ignored",
                    "--porcelain=v1",
                    "-z",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=5,
                check=False,
            )
        if proc.returncode == 0:
            for item in proc.stdout.decode("utf-8", "replace").split("\0"):
                if not item.startswith("!! "):
                    continue
                rel = item[3:].rstrip("/")
                if not rel:
                    continue
                parts = Path(rel).parts
                if any(part in skip_top for part in parts) or rel.endswith(
                    (".log", ".tsbuildinfo", ".DS_Store")
                ):
                    continue
                if rel in (".cache", ".secrets"):
                    sub_dir = repo_path / rel
                    if sub_dir.is_dir() and not sub_dir.is_symlink():
                        for child in sorted(sub_dir.iterdir()):
                            if child.name == ".DS_Store" or child.is_symlink():
                                continue
                            child_rel = f"{rel}/{child.name}"
                            if child_rel not in found:
                                found.append(child_rel)
                    continue
                if rel not in found:
                    found.append(rel)
    except (OSError, subprocess.SubprocessError):
        pass
    return found[:16]


def _is_unsafe_auto_restore(rel: str) -> bool:
    """Paths that should never be auto-preselected for --restore (secrets or prod configs)."""
    parts = [part.lower() for part in Path(rel).parts]
    if any(part.startswith(".secret") for part in parts):
        return True
    name = parts[-1] if parts else ""
    if name.endswith((".key", ".pem", ".p12", ".keystore", ".jks")):
        return True
    if any(tok in name for tok in ("_prod.", ".prod.", ".production", "-prod.")):
        return True
    return False


def _scan_build_hints(
    repo_path: Path, ignored_candidates: list[str], test_script: str = ""
) -> tuple[list[str], list[str], bool]:
    """Static read-only scan of the selected build script chain and Vite config files.

    Returns (referenced_ignored_paths, likely_needs_https_during_build) so the
    interactive wizard can suggest smart defaults for any open-source repository.
    """
    skip_dirs = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        ".cache",
        ".secrets",
        "docs",
        "tests",
        "coverage",
    }
    non_mini_tokens = (
        "android",
        "ios",
        "gradle",
        "xcode",
        "notification",
        "server",
        "release",
        "doctor",
        "verify",
        "check",
        "debug",
        "deploy",
        "docker",
        "mysql",
        "smoke",
        "e2e",
        "test",
        "spec",
    )
    code_exts = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")
    root_resolved = repo_path.resolve()
    files_to_read: list[Path] = []
    seen_files: set[Path] = set()

    def collect(path: Path) -> bool:
        if len(files_to_read) >= 60:
            return False
        if path.is_symlink() or not path.is_file():
            return False
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root_resolved):
                return False
            if resolved in seen_files:
                return False
            if path.lstat().st_size > 256 * 1024:
                return False
        except OSError:
            return False
        seen_files.add(resolved)
        files_to_read.append(path)
        return True

    def load_scripts(base: Path) -> dict[str, str]:
        pkg = base / "package.json"
        if not pkg.is_file() or pkg.is_symlink():
            return {}
        try:
            data = json.loads(pkg.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return {}
        raw = data.get("scripts")
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): str(v)
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, str)
        }

    # 1. Always collect Vite config and config/ plugin files in root + workspace dirs.
    ws_dirs = _repo_workspace_dirs(repo_path)
    bases = [repo_path, *(repo_path / ws for ws in ws_dirs)]
    for base in bases:
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.name in skip_dirs or entry.is_symlink():
                continue
            if entry.is_file() and entry.name.startswith("vite.config."):
                collect(entry)
            elif entry.is_dir() and entry.name == "config":
                for root_dir, dirs, fnames in os.walk(entry):
                    dirs[:] = sorted(
                        d
                        for d in dirs
                        if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
                    )
                    for fname in sorted(fnames):
                        if fname.endswith(code_exts) and not any(
                            tok in fname.lower() for tok in ("test", "spec")
                        ):
                            collect(Path(root_dir) / fname)

    # 2. Trace the selected npm test_script chain per package (root + workspaces),
    # including standard npm pre<script> hooks and --workspace/-w forwarding.
    scripts_by_base = {base: load_scripts(base) for base in bases}
    traced_scripts: set[tuple[Path, str]] = set()
    script_queue: list[tuple[Path, str]] = []

    def enqueue_script(base: Path, name: str) -> None:
        base_scripts = scripts_by_base.get(base, {})
        if f"pre{name}" in base_scripts and (base, f"pre{name}") not in traced_scripts:
            script_queue.append((base, f"pre{name}"))
        if name in base_scripts and (base, name) not in traced_scripts:
            script_queue.append((base, name))

    if test_script:
        enqueue_script(repo_path, test_script)

    found_script_files = False
    path_re = re.compile(r"((?:\.\.?/)*[A-Za-z0-9_./-]+\.(?:mjs|cjs|js|mts|cts|ts))\b")
    npm_run_re = re.compile(r"\bnpm\s+(?:run|run-script)\s+([A-Za-z0-9:._-]+)")
    ws_flag_re = re.compile(r"(?:--workspace(?:=|\s+)|-w\s+)")
    while script_queue and len(traced_scripts) < 32:
        base, name = script_queue.pop(0)
        if (base, name) in traced_scripts:
            continue
        traced_scripts.add((base, name))
        cmd = scripts_by_base.get(base, {}).get(name, "")
        if not cmd:
            continue
        targets = bases if ws_flag_re.search(cmd) else [base]
        for match in npm_run_re.finditer(cmd):
            sub = match.group(1)
            for target_base in targets:
                enqueue_script(target_base, sub)
        for match in path_re.finditer(cmd):
            rel_file = match.group(1)
            if collect(base / rel_file):
                found_script_files = True

    # 3. Fallback: if the build command did not reference explicit script files,
    # scan only neutral/mini-related JS/TS files in scripts/.
    if not found_script_files:
        for base in bases:
            scripts_dir = base / "scripts"
            if not scripts_dir.is_dir() or scripts_dir.is_symlink():
                continue
            for root_dir, dirs, fnames in os.walk(scripts_dir):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
                )
                for fname in sorted(fnames):
                    low = fname.lower()
                    if fname.endswith(code_exts) and not any(
                        tok in low for tok in non_mini_tokens
                    ):
                        collect(Path(root_dir) / fname)

    # 4. Follow up to 2 levels of local relative imports from collected scripts/configs.
    import_re = re.compile(r"""(?:from|import\(?|require\()\s*['"](\.\.?/[^'"]+)['"]""")
    frontier = list(files_to_read)
    for _ in range(2):
        next_frontier: list[Path] = []
        for path in frontier:
            try:
                text = path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            for match in import_re.finditer(text):
                raw_ref = match.group(1)
                target = path.parent / raw_ref
                if target.is_file():
                    if collect(target):
                        next_frontier.append(target)
                else:
                    for ext in code_exts:
                        cand_file = path.parent / f"{raw_ref}{ext}"
                        if cand_file.is_file():
                            if collect(cand_file):
                                next_frontier.append(cand_file)
                            break
        if not next_frontier:
            break
        frontier = next_frontier

    write_tokens = ("mkdir", "writeFile", "createWriteStream", "reportDir")

    def is_write_only_dir(text: str, cand: str) -> bool:
        if not (repo_path / cand).is_dir():
            return False
        lines = text.splitlines()
        hits = [i for i, line in enumerate(lines) if cand in line]
        if not hits:
            return False
        return all(
            any(tok in "\n".join(lines[idx : idx + 2]) for tok in write_tokens)
            for idx in hits
        )

    referenced: set[str] = set()
    write_only: set[str] = set()
    needs_https = False
    net_markers = ("fetch(", "https.get(", "https.request(", "axios.")
    safe_candidates = [c for c in ignored_candidates if not _is_unsafe_auto_restore(c)]
    for path in files_to_read:
        try:
            text = path.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        if not needs_https and any(marker in text for marker in net_markers):
            needs_https = True
        for cand in safe_candidates:
            if cand in referenced:
                continue
            base_name = Path(cand).name
            if cand in text:
                if is_write_only_dir(text, cand):
                    write_only.add(cand)
                else:
                    referenced.add(cand)
                    write_only.discard(cand)
            elif "/" not in cand and len(base_name) >= 5 and base_name in text:
                if is_write_only_dir(text, base_name):
                    write_only.add(cand)
                else:
                    referenced.add(cand)
                    write_only.discard(cand)
            elif cand.startswith("client_config_") and "client_config_" in text:
                if cand.endswith("_test.json"):
                    referenced.add(cand)
    ordered = [cand for cand in safe_candidates if cand in referenced]
    write_only_list = [cand for cand in safe_candidates if cand in write_only]
    return ordered, write_only_list, needs_https


def _detect_watch_candidates(repo_path: Path, existing: list[str]) -> list[str]:
    """List workspace subpackages and top-level source directories for --watch multiselect."""
    found: list[str] = list(existing)
    for ws in _repo_workspace_dirs(repo_path):
        if ws not in found:
            found.append(ws)
    skip = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        ".cache",
        ".secrets",
        ".github",
        ".vscode",
        ".idea",
        "coverage",
    }
    try:
        for entry in sorted(repo_path.iterdir()):
            if entry.name in skip or entry.name.startswith(".") or entry.is_symlink():
                continue
            if entry.is_dir() and entry.name not in found:
                found.append(entry.name)
    except OSError:
        pass
    return found[:16]


def _pick_wechat_key(
    pid: str, appid: str, existing_key: Path | None, ui: UI
) -> Path | None:
    """Interactive selector/prompt for the WeChat code upload private key file."""
    from .previews import wechat

    if existing_key is not None:
        return existing_key
    if wechat.placeholder():
        choice = ui.select(
            "代码上传私钥（当前为占位出码模式，可省略）",
            [
                Option("skip", "跳过私钥（占位模式不需要）", "不出码、不联网"),
                Option("provide", "现在提供私钥路径", "提前托管真实私钥"),
            ],
            default=0,
            allow_cancel=True,
        )
        if choice is None:
            raise KeyboardInterrupt
        if choice == "skip":
            return None

    options: list[Option] = []
    if wechat.key_ok(wechat.key_path(pid, appid)):
        options.append(
            Option("__keep__", "沿用已托管的私钥", "已保存在 BugPilot 受管目录")
        )
    for path in _recent_download_keys(appid):
        hint = (
            "文件名匹配当前 AppID" if appid in path.name else shorten_path(path.parent)
        )
        options.append(Option(str(path), path.name, hint))
    options.append(
        Option(
            "__manual__",
            "手动输入私钥文件路径",
            "可从访达直接拖入终端，支持 ~/Downloads/...",
        )
    )

    if len(options) > 1:
        picked = ui.select(
            "选择代码上传私钥文件（.key）", options, default=0, allow_cancel=True
        )
        if picked is None:
            raise KeyboardInterrupt
        if picked == "__keep__":
            return None
        if picked != "__manual__":
            candidate = Path(picked)
            try:
                data = candidate.read_bytes()
                if wechat._KEY_BEGIN.search(data):
                    return candidate
            except OSError:
                pass
            ui.warn(f"文件不是有效的 PEM 私钥，请重新指定：{shorten_path(candidate)}")

    ui.note(
        "私钥从微信公众平台「开发管理 → 开发设置 → 小程序代码上传」下载，托管后请删除原件。"
    )
    while True:
        raw = ui.text_input("请输入私钥文件路径（.key，输入 q 取消）：")
        if raw.lower() in ("q", "quit", "exit"):
            raise KeyboardInterrupt
        candidate = _strip_shell_path(raw)
        if not candidate.is_file() or candidate.is_symlink():
            ui.warn(f"找不到普通文件：{raw}")
            continue
        try:
            data = candidate.read_bytes()
        except OSError:
            ui.warn(f"无法读取文件：{raw}")
            continue
        if not wechat._KEY_BEGIN.search(data):
            ui.warn("文件不是有效的 PEM 私钥（缺少 PRIVATE KEY 头部），请重新选择。")
            continue
        return candidate


def _choose_wizard_project(
    conn: sqlite3.Connection,
    requested: str | None,
    ui: UI,
    *,
    label: str = "微信预览",
) -> str:
    """Resolve target project for interactive wizard: if --project is omitted and CWD is a
    registered project, prompt to confirm using the current project or switch to another."""
    if requested:
        return projects.find(conn, requested)["id"]
    all_items = _list_all_projects(conn)
    if not all_items:
        raise ValueError("尚未登记任何项目，请先在 Git 仓库目录运行 bugpilot init")
    current = _try_current_project(conn)
    if current is not None:
        ordered = [current, *(item for item in all_items if item.id != current.id)]
        options = [
            Option(
                item.id,
                f"{item.id}  {item.name}（当前目录）"
                if item.id == current.id
                else f"{item.id}  {item.name}",
                f"以当前项目路径作为基准 · {shorten_path(item.repos[0].path)}"
                if item.id == current.id and item.repos
                else (shorten_path(item.repos[0].path) if item.repos else ""),
            )
            for item in ordered
        ]
        picked = ui.select(
            f"选择要登记{label}的项目（回车使用当前目录项目）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None:
            raise KeyboardInterrupt
        return picked
    picked_item = _pick_project(conn, ui, f"选择要登记{label}的项目")
    if picked_item is None:
        raise KeyboardInterrupt
    return picked_item.id


def _wechat_set_wizard(args: argparse.Namespace, ui: UI) -> argparse.Namespace:
    """Interactive arrow-key wizard for `bugpilot wechat set` when required flags are omitted."""
    from .previews import shared, wechat

    with db.connect() as conn:
        pid = _choose_wizard_project(conn, args.project, ui)
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        if len(repos) != 1:
            raise RuntimeError("微信预览仅支持单仓库项目，多仓库项目不能登记")
        existing = wechat.config(conn, pid)
        active = wechat.active_runs(conn, pid)

    repo_path = Path(repos[0]["path"])
    branch = repos[0]["branch"]
    if ui.styled:
        ui.banner("微信小程序预览登记向导", f"{pid} · {row['name']}")
        ui.kv("仓库", f"{shorten_path(repo_path)}  @ {branch}", label_width=10)
        if active:
            ids = "、".join(str(item["id"]) for item in active)
            ui.warn(f"当前存在未结束的微信预览（运行 {ids}），保存时可选择自动停止。")
        ui.bar()

    # 1. 工程目录（--dir）
    project_dir = args.dir or (existing["project_dir"] if existing else "")
    if not args.dir:
        dir_candidates = _wechat_project_dirs(repo_path)
        if len(dir_candidates) > 1 or (dir_candidates and dir_candidates[0] != ""):
            dir_opts = [
                Option(
                    item,
                    "仓库根目录 (.)" if item == "" else item,
                    "含 package-lock.json",
                )
                for item in dir_candidates
            ]
            dir_opts.append(Option("__manual__", "手动输入相对子目录", ""))
            default_idx = (
                dir_candidates.index(project_dir)
                if project_dir in dir_candidates
                else 0
            )
            picked = ui.select(
                "选择小程序 npm 工程目录（--dir）",
                dir_opts,
                default=default_idx,
                allow_cancel=True,
            )
            if picked is None:
                raise KeyboardInterrupt
            if picked == "__manual__":
                raw_dir = ui.text_input(
                    "请输入相对仓库根的工程子目录（留空为根目录）："
                )
                project_dir = (
                    shared.relative_paths([raw_dir], "工程目录")[0] if raw_dir else ""
                )
            else:
                project_dir = picked

    # 2. 测试构建脚本（--test-script）
    scripts = wechat._baseline_scripts(repo_path, branch, project_dir)
    sorted_scripts = _sort_wechat_scripts(
        scripts, args.test_script or (existing["test_script"] if existing else "")
    )
    if not sorted_scripts:
        raise RuntimeError("基线 package.json 中没有可用的 scripts")
    test_script = args.test_script
    if not test_script:
        script_opts = [Option(name, name, cmd) for name, cmd in sorted_scripts[:20]]
        picked_script = ui.select(
            "选择测试构建脚本（--test-script）",
            script_opts,
            default=0,
            allow_cancel=True,
        )
        if picked_script is None:
            raise KeyboardInterrupt
        test_script = picked_script

    # 3. 测试构建产物目录（--test-dist）
    existing_dist = existing["test_dist"] if existing else ""
    dist_explicit = args.test_dist != "dist/build/mp-weixin"
    test_dist = args.test_dist
    if not dist_explicit:
        dist_candidates = _detect_wechat_dist_candidates(
            repo_path, project_dir, existing_dist
        )
        dist_opts = [Option(path, path, hint) for path, hint in dist_candidates]
        dist_opts.append(Option("__manual__", "手动输入产物目录", "相对仓库根路径"))
        picked_dist = ui.select(
            "选择测试构建产物目录（--test-dist）",
            dist_opts,
            default=0,
            allow_cancel=True,
        )
        if picked_dist is None:
            raise KeyboardInterrupt
        if picked_dist == "__manual__":
            while True:
                raw_dist = ui.text_input(
                    "请输入产物目录相对路径（如 dist/build/mp-weixin）："
                )
                try:
                    test_dist = shared.relative_paths([raw_dist], "产物路径")[0]
                    break
                except shared.PreviewError as exc:
                    ui.warn(str(exc))
        else:
            test_dist = picked_dist

    # 4. 小程序 AppID（--test-appid）
    test_appid = args.test_appid
    if not test_appid:
        detected_appid = _detect_wechat_appid(
            repo_path, test_dist, existing["test_appid"] if existing else ""
        )
        if detected_appid:
            picked_id = ui.select(
                "确认微信小程序 AppID（--test-appid）",
                [
                    Option(detected_appid, detected_appid, "自动检测 / 沿用已登记"),
                    Option(
                        "__manual__", "手动输入其他 AppID", "wx + 16 位小写十六进制"
                    ),
                ],
                default=0,
                allow_cancel=True,
            )
            if picked_id is None:
                raise KeyboardInterrupt
            test_appid = "" if picked_id == "__manual__" else picked_id
        if not test_appid:
            test_appid = ui.text_input(
                "请输入微信小程序 AppID（wx + 16 位小写十六进制）：",
                validator=lambda v: bool(wechat.APPID.fullmatch(v)),
                error_msg="AppID 格式无效：应为 wx 加 16 位小写十六进制，例如 wx0123456789abcdef。",
            )

    # 5. 代码上传私钥（--test-key）
    test_key = _pick_wechat_key(pid, test_appid, args.test_key, ui)

    # 6. 挂回被 Git 忽略的路径（--restore）与编译网络静态启发式检测（只读，不执行代码）
    existing_restore = shared.listed_json(existing["restore"]) if existing else []
    ignored_candidates = _detect_ignored_candidates(repo_path, existing_restore)
    suggested_restore, write_only_dirs, suggested_https = _scan_build_hints(
        repo_path, ignored_candidates, test_script=test_script
    )
    write_only_set = set(write_only_dirs)
    dropped_write_only = [p for p in existing_restore if p in write_only_set]
    cleaned_existing = [p for p in existing_restore if p not in write_only_set]
    selectable_candidates = [p for p in ignored_candidates if p not in write_only_set]

    restore = list(args.restore) if args.restore else cleaned_existing
    if not args.restore and not ui.raw_tty:
        if dropped_write_only:
            ui.warn(
                "已自动排除构建写入目录（只读挂回会导致写入失败）："
                + "、".join(dropped_write_only)
            )
        if selectable_candidates:
            restore_mode_opts: list[Option] = []
            if suggested_restore:
                restore_mode_opts.append(
                    Option(
                        "auto",
                        f"采用自动检测推荐（推荐）：{'、'.join(suggested_restore)}",
                        "直接回车即可，已自动排除构建写入目录与敏感目录",
                    )
                )
                if cleaned_existing and cleaned_existing != suggested_restore:
                    restore_mode_opts.append(
                        Option(
                            "keep",
                            f"沿用上次配置：{'、'.join(cleaned_existing)}",
                            "保留先前保存的挂回路径",
                        )
                    )
                restore_mode_opts.append(
                    Option(
                        "manual",
                        "手动调整勾选列表",
                        "从仓库被 Git 忽略的路径中自定义选择",
                    )
                )
                restore_mode_opts.append(
                    Option("none", "不挂回任何文件", "编译期完全不读取仓库被忽略文件")
                )
            elif cleaned_existing:
                restore_mode_opts.append(
                    Option(
                        "keep",
                        f"沿用上次配置：{'、'.join(cleaned_existing)}",
                        "保留先前保存的挂回路径",
                    )
                )
                restore_mode_opts.append(
                    Option("none", "不挂回任何文件", "编译期完全不读取仓库被忽略文件")
                )
                restore_mode_opts.append(
                    Option(
                        "manual",
                        "手动调整勾选列表",
                        "从仓库被 Git 忽略的路径中自定义选择",
                    )
                )
            else:
                restore_mode_opts.append(
                    Option(
                        "none",
                        "不需要挂回（推荐，未检测到构建脚本依赖被忽略文件）",
                        "直接回车即可",
                    )
                )
                restore_mode_opts.append(
                    Option(
                        "manual",
                        "手动选择要挂回的文件/目录",
                        "如构建脚本读取了本地配置或缓存可勾选",
                    )
                )

            restore_mode = ui.select(
                "编译前只读挂回被 Git 忽略的配置/缓存（--restore）",
                restore_mode_opts,
                default=0,
                allow_cancel=True,
            )
            if restore_mode is None:
                raise KeyboardInterrupt
            if restore_mode == "auto":
                restore = list(suggested_restore)
            elif restore_mode == "keep":
                restore = list(cleaned_existing)
            elif restore_mode == "none":
                restore = []
            else:
                suggested_set = set(suggested_restore)
                default_pick = suggested_restore or cleaned_existing
                restore_opts = [
                    Option(
                        p,
                        p,
                        "构建脚本引用（推荐）"
                        if p in suggested_set
                        else (
                            "本地缓存目录，如构建脚本依赖可勾选"
                            if p.startswith(".cache/")
                            else ""
                        ),
                    )
                    for p in selectable_candidates
                ]
                picked_restore = ui.multiselect(
                    "选择要挂回的被忽略路径（空格勾选，回车确认）",
                    restore_opts,
                    defaults=default_pick,
                    allow_cancel=True,
                )
                if picked_restore is None:
                    raise KeyboardInterrupt
                restore = picked_restore
        else:
            restore = []

    # 7. 编译网络策略（--build-network）
    existing_net = existing["build_network"] if existing else ""
    build_network = args.build_network
    if build_network == "none":
        default_https = suggested_https or existing_net == "https"
        if suggested_https:
            ui.note(
                "检测到构建脚本包含网络请求（如 fetch），若编译期需拉取公开远程配置建议选受控 HTTPS。"
            )
        none_tags: list[str] = []
        if not suggested_https:
            none_tags.append("推荐，默认" if existing_net != "https" else "推荐")
        if existing_net == "none":
            none_tags.append("当前配置")
        https_tags: list[str] = []
        if suggested_https:
            https_tags.append("检测到构建脚本有网络请求，推荐")
        if existing_net == "https":
            https_tags.append("当前配置")
        picked_net = ui.select(
            "选择编译阶段网络策略（--build-network）",
            [
                Option(
                    "none",
                    "断网编译" + (f"（{'；'.join(none_tags)}）" if none_tags else ""),
                    "最严格隔离，适合纯前端项目",
                ),
                Option(
                    "https",
                    "受控 HTTPS 联网编译"
                    + (f"（{'；'.join(https_tags)}）" if https_tags else ""),
                    "仅放行 443 与 DNS、禁回环（编译期需拉公开远程配置时选用）",
                ),
            ],
            default=1 if default_https else 0,
            allow_cancel=True,
        )
        if picked_net is None:
            raise KeyboardInterrupt
        build_network = picked_net

    # 8. 自动出码监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if existing else []
    watch = list(args.watch) if args.watch else existing_watch
    if not args.watch:
        ws_dirs = _repo_workspace_dirs(repo_path)
        watch_candidates = _detect_watch_candidates(repo_path, existing_watch)
        if len(watch_candidates) > 1:
            if ws_dirs and not existing_watch:
                ui.note(
                    "检测到多模块仓库：如需修改后端/文档时不重复触发小程序出码，可选按目录过滤。"
                )
            mode = ui.select(
                "设置自动出码触发范围（--watch）",
                [
                    Option(
                        "all",
                        "所有修复均触发自动出码（默认，最稳妥）",
                        "任何修复提交都会触发，不用担心漏构",
                    ),
                    Option(
                        "filter",
                        "仅改动指定目录时自动出码（适合前后端同仓 Monorepo）",
                        "手动生成仍随时可用",
                    ),
                ],
                default=1 if existing_watch else 0,
                allow_cancel=True,
            )
            if mode is None:
                raise KeyboardInterrupt
            if mode == "filter":
                ws_set = set(ws_dirs)
                default_watch = existing_watch or ws_dirs
                watch_opts = [
                    Option(
                        p,
                        p,
                        "workspace 子包（推荐）" if p in ws_set else "",
                    )
                    for p in watch_candidates
                ]
                picked_watch = ui.multiselect(
                    "选择监听路径前缀（空格勾选，回车确认）",
                    watch_opts,
                    defaults=default_watch,
                    allow_cancel=True,
                )
                if picked_watch is None:
                    raise KeyboardInterrupt
                watch = picked_watch
            else:
                watch = []

    # 9. Node.js 版本检查（仅仓库未声明时才询问兜底版本）
    node_fallback = args.node or (existing["node_fallback"] if existing else "")
    try:
        _, _, ver, origin = wechat.resolve_node(repo_path, node_fallback, project_dir)
        if ui.styled:
            ui.kv(
                "Node.js",
                f"{ver}（{'仓库声明' if origin == 'repo' else '已登记兜底'}）",
                status="ok",
                label_width=10,
            )
    except shared.PreviewError:
        installed = wechat._scoped_nodes()
        if not installed:
            raise RuntimeError("未在固定可信布局内找到已安装的 Node.js") from None
        ver_opts = []
        seen_ver: set[str] = set()
        for ver_tuple, node_bin, _ in installed:
            label = ".".join(map(str, ver_tuple))
            if label not in seen_ver:
                seen_ver.add(label)
                ver_opts.append(Option(label, label, shorten_path(node_bin)))
        picked_node = ui.select(
            "仓库未声明 Node.js 版本，请选择兜底版本（--node）",
            ver_opts,
            default=0,
            allow_cancel=True,
        )
        if picked_node is None:
            raise KeyboardInterrupt
        node_fallback = picked_node

    # 10. 可选正式构建与 robot 池
    prod_script = args.prod_script or (existing["prod_script"] if existing else "")
    prod_dist = (
        args.prod_dist
        if args.prod_script
        else (
            existing["prod_dist"] if existing and existing["prod_dist"] else test_dist
        )
    )
    prod_appid = args.prod_appid or (existing["prod_appid"] if existing else "")
    prod_key = args.prod_key
    robot = args.robot
    if robot == wechat.DEFAULT_ROBOTS and existing and existing["robots"]:
        robot = existing["robots"]
    if ui.confirm("是否同时配置正式构建或自定义 CI robot 池？", default=False):
        raw_robot = ui.text_input(
            f"CI robot 编号或区间（1–30，回车保持 {robot}）：",
            validator=lambda v: (not v) or bool(_valid_robot_spec(v)),
            error_msg="请输入 1–30 的单个编号或区间（如 1-30、21-30、30）。",
        )
        if raw_robot:
            robot = raw_robot
        if ui.confirm("是否登记正式构建（prod）？", default=bool(prod_script)):
            prod_opts = [Option(name, name, cmd) for name, cmd in sorted_scripts[:20]]
            picked_prod = ui.select(
                "选择正式构建脚本（--prod-script）",
                prod_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_prod is None:
                raise KeyboardInterrupt
            prod_script = picked_prod
            prod_dist_raw = ui.text_input(
                f"正式构建产物目录（回车同测试 {prod_dist}）："
            )
            if prod_dist_raw:
                prod_dist = shared.relative_paths([prod_dist_raw], "正式产物路径")[0]
            prod_appid = (
                ui.text_input(
                    f"正式构建 AppID（回车同测试 {test_appid}）：",
                    validator=lambda v: (not v) or bool(wechat.APPID.fullmatch(v)),
                    error_msg="AppID 格式无效：应为 wx 加 16 位小写十六进制。",
                )
                or test_appid
            )
            if prod_appid != test_appid:
                prod_key = _pick_wechat_key(pid, prod_appid, prod_key, ui)
        else:
            prod_script, prod_dist, prod_appid, prod_key = "", "", "", None

    # 11. 汇总确认
    if ui.styled:
        ui.section("登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        if project_dir:
            ui.kv("工程目录", project_dir, label_width=10)
        ui.kv("测试构建", f"{test_script} → {test_dist}", label_width=10)
        ui.kv("测试 AppID", test_appid, label_width=10)
        key_text = (
            shorten_path(test_key)
            if test_key
            else "占位模式（无私钥）"
            if wechat.placeholder()
            else "沿用已托管私钥"
        )
        ui.kv("上传私钥", key_text, label_width=10)
        if restore:
            ui.kv("挂回路径", "、".join(restore), label_width=10)
        elif ui.raw_tty:
            ui.kv("本地配置", "编译时自动只读关联未入库配置文件", label_width=10)
        ui.kv("编译网络", build_network, label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        ui.kv("CI robot", robot, label_width=10)
        if prod_script:
            ui.kv(
                "正式构建",
                f"{prod_script} → {prod_dist} · {prod_appid}",
                label_width=10,
            )
        ui.bar()
    with db.connect() as conn:
        active = wechat.active_runs(conn, pid)
    if active:
        ids = "、".join(str(item["id"]) for item in active)
        decision = ui.select(
            f"存在未结束的微信预览（运行 {ids}），如何继续？",
            [
                Option(
                    "stop_save",
                    f"停止当前微信预览（运行 {ids}）并保存配置",
                    "停止后原二维码不再提供，对应问题按其余端重算复测状态",
                ),
                Option("cancel", "取消，保留现有预览与配置", "不做任何修改"),
            ],
            default=0,
            allow_cancel=True,
        )
        if decision != "stop_save":
            raise KeyboardInterrupt
        stopped = wechat.stop_active(pid, "管理员修改微信预览配置前停止", "管理员")
        if ui.styled:
            ui.ok(f"已停止微信预览（运行 {'、'.join(map(str, stopped))}）")
        else:
            print(f"已停止微信预览（运行 {'、'.join(map(str, stopped))}）")
    elif not ui.confirm("确认保存以上微信小程序预览配置？", default=True):
        raise KeyboardInterrupt

    args.project = pid
    args.dir = project_dir
    args.test_script = test_script
    args.test_dist = test_dist
    args.test_appid = test_appid
    args.test_key = test_key
    args.prod_script = prod_script
    args.prod_dist = prod_dist
    args.prod_appid = prod_appid
    args.prod_key = prod_key
    args.robot = robot
    args.node = node_fallback
    args.restore = restore
    args.build_network = build_network
    args.watch = watch
    return args


def _valid_robot_spec(raw: str) -> bool:
    from .previews import shared, wechat

    try:
        wechat.parse_robots(raw)
        return True
    except shared.PreviewError:
        return False


class _WizardSkipped(Exception):
    """Raised when an optional embedded sub-wizard is skipped by the user."""


def _abort_or_skip(allow_skip: bool) -> None:
    if allow_skip:
        raise _WizardSkipped
    raise KeyboardInterrupt


def _detect_android_packages(repo_path: Path, existing: str) -> list[tuple[str, str]]:
    """Read-only scan for candidate Android applicationId / package names."""
    from .previews import android

    found: list[tuple[str, str]] = []
    examples: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(pkg: str, source: str) -> None:
        pkg = pkg.strip()
        if not pkg or pkg in seen or not android.PACKAGE_NAME.fullmatch(pkg):
            return
        seen.add(pkg)
        if pkg.lower().startswith(("com.example.", "org.example.")) and pkg != existing:
            examples.append((pkg, f"{source} · 默认示例包名"))
            return
        found.append((pkg, source))

    if existing:
        add(existing, "当前已登记")

    skip_dirs = {
        ".git",
        "node_modules",
        "build",
        "dist",
        ".gradle",
        ".cache",
        ".secrets",
        "unpackage",
    }
    app_id_re = re.compile(r"""applicationId\s*=?\s*['"]([A-Za-z][A-Za-z0-9_.]+)['"]""")
    ns_re = re.compile(r"""namespace\s*=?\s*['"]([A-Za-z][A-Za-z0-9_.]+)['"]""")
    manifest_re = re.compile(r"""package\s*=\s*['"]([A-Za-z][A-Za-z0-9_.]+)['"]""")
    root_resolved = repo_path.resolve()
    scanned = 0
    for root_dir, dirs, fnames in os.walk(repo_path):
        rel_parts = Path(root_dir).relative_to(repo_path).parts
        if len(rel_parts) > 5:
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
        )
        for fname in sorted(fnames):
            if fname not in ("build.gradle", "build.gradle.kts", "AndroidManifest.xml"):
                continue
            path = Path(root_dir) / fname
            if path.is_symlink():
                continue
            try:
                if (
                    not path.resolve().is_relative_to(root_resolved)
                    or path.lstat().st_size > 256 * 1024
                ):
                    continue
                text = path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            scanned += 1
            rel = path.relative_to(repo_path).as_posix()
            if fname.startswith("build.gradle"):
                for m in app_id_re.finditer(text):
                    add(m.group(1), rel)
                for m in ns_re.finditer(text):
                    add(m.group(1), rel)
            else:
                for m in manifest_re.finditer(text):
                    add(m.group(1), rel)
            if scanned >= 40 or len(found) >= 8:
                return (found + examples)[:8]
    return (found + examples)[:8]


def _recent_download_certs() -> list[Path]:
    """Recent .cer/.crt/.pem X.509 certificate files in ~/Downloads."""
    from .previews import android

    downloads = Path.home() / "Downloads"
    if not downloads.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    try:
        for entry in downloads.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            if entry.suffix.lower() not in (".cer", ".crt", ".pem"):
                continue
            try:
                st = entry.stat()
                if st.st_size > 64 * 1024:
                    continue
                android.fingerprint(entry)
            except (OSError, Exception):
                continue
            candidates.append((st.st_mtime, entry))
    except OSError:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in candidates[:5]]


def _prompt_keystore_password(
    ks_path: Path, alias: str, ui: UI, *, allow_skip: bool = False
) -> str:
    """Prompt for a keystore password once (hidden on real TTYs, never saved)."""
    from .previews import android, shared

    prompt_text = f"请输入密钥库 {ks_path.name} 的口令（仅提取公开 SHA-256 指纹，不保存；输入 q 取消）："
    while True:
        if ui.raw_tty:
            pw = getpass.getpass(f"{ui.yellow('◆')}  {ui.bold(prompt_text)} ")
        else:
            pw = ui.text_input(prompt_text)
        if pw.strip().lower() in ("q", "quit", "exit"):
            _abort_or_skip(allow_skip)
        if not pw:
            ui.warn("密钥库口令不能为空。")
            continue
        for try_alias in [alias, ""] if alias else [""]:
            try:
                digest, _ = android.keystore_fingerprint(ks_path, pw, try_alias)
                return digest
            except shared.PreviewError as exc:
                last_err = str(exc)
        ui.warn(last_err)


def _pick_android_cert(
    repo_path: Path,
    package_name: str,
    existing_digest: str,
    existing_cert: Path | None,
    existing_hex: str | None,
    ui: UI,
    *,
    allow_skip: bool = False,
) -> tuple[Path | None, str, str]:
    """Interactive selector for Android signing certificate/keystore/fingerprint.

    Returns `(cert_file, cert_sha256, source_kind)`.
    """
    from .previews import android, shared

    if existing_cert is not None:
        return existing_cert, "", "file"
    if existing_hex:
        return None, existing_hex.strip().lower().replace(":", ""), "hex"

    include_debug = bool(
        ui.raw_tty or os.getenv("BUGPILOT_ANDROID_DEBUG_KEYSTORE", "").strip()
    )
    discovered = android.discover_signing_candidates(
        repo_path, package_name, include_host_debug=include_debug
    )
    ks_prompts: dict[str, tuple[Path, str]] = {}
    options: list[Option] = []
    if existing_digest:
        options.append(
            Option(
                "__keep__",
                f"沿用已登记的签名证书指纹（{existing_digest[:16]}…）",
                "不重新读取证书",
            )
        )
    for idx, cand in enumerate(discovered):
        kind = str(cand.get("kind") or "")
        src = str(cand.get("source") or "keystore")
        if kind == "ready":
            digest = str(cand["cert_sha256"])
            options.append(
                Option(
                    f"ready:{src}:{digest}",
                    f"{cand['subject']}（{digest[:12]}…）",
                    str(cand.get("hint") or ""),
                )
            )
        elif kind == "debug_init":
            options.append(
                Option(
                    "debug_init",
                    str(cand["subject"]),
                    str(cand.get("hint") or ""),
                )
            )
        elif kind == "keystore_prompt":
            key = f"ks:{idx}"
            ks_prompts[key] = (
                Path(str(cand["keystore_path"])),
                str(cand.get("key_alias") or ""),
            )
            options.append(
                Option(key, str(cand["subject"]), str(cand.get("hint") or ""))
            )
    for path in _recent_download_certs():
        options.append(Option(f"file:{path}", path.name, shorten_path(path.parent)))
    options.append(
        Option(
            "__manual__",
            "手动输入证书/密钥库文件路径或 SHA-256 指纹",
            "支持 .cer / .crt / .pem / .jks / .keystore 文件，或 64 位 SHA-256 指纹",
        )
    )
    if allow_skip:
        options.append(
            Option(
                "__skip__",
                "暂跳过 Android 预览登记",
                "稍后可随时运行 bugpilot android set 补齐",
            )
        )

    if len(options) > 1:
        picked = ui.select(
            "选择 Android 签名身份（自动识别本机密钥库/APK/Debug 签名，仅保存 SHA-256 指纹）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None or picked == "__skip__":
            _abort_or_skip(allow_skip)
        if picked == "__keep__":
            return None, "", "keep"
        if picked.startswith("ready:"):
            _, src, digest = picked.split(":", 2)
            return None, digest, src
        if picked == "debug_init":
            ks_path, digest = android.ensure_debug_keystore()
            if ui.styled:
                ui.ok(
                    f"已初始化本机 Android Debug 签名（{shorten_path(ks_path)} · {digest[:12]}…）"
                )
            return None, digest, "debug"
        if picked in ks_prompts:
            ks_path, alias = ks_prompts[picked]
            digest = _prompt_keystore_password(
                ks_path, alias, ui, allow_skip=allow_skip
            )
            return None, digest, "keystore"
        if picked.startswith("file:"):
            candidate = Path(picked[5:])
            try:
                android.fingerprint(candidate)
                return candidate, "", "file"
            except shared.PreviewError as exc:
                ui.warn(str(exc))

    ui.note(
        "仅提取签名证书公开 SHA-256 指纹用于校验 APK，BugPilot 不保存证书、密钥库或口令。"
    )
    while True:
        raw = ui.text_input(
            "请输入签名证书/密钥库文件路径（.cer/.pem/.jks/.keystore）或 SHA-256 指纹（输入 q 取消）："
        )
        if raw.lower() in ("q", "quit", "exit"):
            _abort_or_skip(allow_skip)
        cleaned_hex = raw.strip().lower().replace(":", "")
        if re.fullmatch(r"[0-9a-f]{64}", cleaned_hex):
            return None, cleaned_hex, "hex"
        candidate = _strip_shell_path(raw)
        if candidate.is_file() and candidate.suffix.lower() in (
            ".jks",
            ".keystore",
            ".p12",
        ):
            digest = _prompt_keystore_password(candidate, "", ui, allow_skip=allow_skip)
            return None, digest, "keystore"
        try:
            android.fingerprint(candidate)
            return candidate, "", "file"
        except shared.PreviewError as exc:
            ui.warn(str(exc))


def _gradle_signing_mode(repo_path: Path) -> tuple[bool, bool]:
    """Return `(has_custom_release_signing, release_falls_back_to_debug)`."""
    from .previews import android

    has_key_props = android.parse_key_properties(repo_path) is not None
    texts: list[str] = []
    for rel in (
        "android/app/build.gradle",
        "android/app/build.gradle.kts",
        "app/build.gradle",
        "app/build.gradle.kts",
    ):
        path = repo_path / rel
        if path.is_file() and not path.is_symlink():
            try:
                texts.append(path.read_bytes()[: 256 * 1024].decode("utf-8", "ignore"))
            except OSError:
                pass
    combined = "\n".join(texts)
    release_uses_debug = bool(
        re.search(
            r"release\s*\{[^}]*signingConfigs(?:\.getByName\(\s*[\"']debug[\"']\s*\)|\.debug)",
            combined,
            re.S,
        )
    )
    has_custom = has_key_props or bool(
        re.search(
            r"signingConfigs(?:\.getByName\(\s*[\"']release[\"']\s*\)|\.release)|keystoreProperties",
            combined,
        )
        and has_key_props
    )
    return has_custom, release_uses_debug


def _detect_android_build_commands(
    repo_path: Path, existing_cmd: str, *, cert_source: str = ""
) -> list[tuple[str, str]]:
    """Read-only candidate Android build commands from Flutter, package.json & Gradle wrapper."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(cmd: str, hint: str) -> None:
        cmd = cmd.strip()
        if cmd and cmd not in seen:
            seen.add(cmd)
            found.append((cmd, hint))

    if existing_cmd:
        add(existing_cmd, "当前已登记")

    has_custom_release, release_uses_debug = _gradle_signing_mode(repo_path)
    prefer_debug_build = (
        cert_source == "debug" and not has_custom_release and not release_uses_debug
    )

    if (repo_path / "pubspec.yaml").is_file():
        from . import inspect_env

        has_fvm = (
            (repo_path / ".fvmrc").is_file()
            or (repo_path / ".fvm" / "fvm_config.json").is_file()
        ) and inspect_env._manager_installed("fvm", Path.home().resolve())
        prefix = "fvm flutter" if has_fvm else "flutter"
        if prefer_debug_build:
            add(
                f"{prefix} build apk --debug --no-pub",
                "Flutter Android Debug 构建（匹配所选本机 Debug 签名，推荐）",
            )
        add(
            f"{prefix} build apk --release --no-pub",
            "Flutter Android Release 构建（推荐，依赖已于前置阶段校验）",
        )
        if not prefer_debug_build:
            add(
                f"{prefix} build apk --debug --no-pub",
                "Flutter Android Debug 构建（使用本机 Debug 签名）",
            )
        if has_fvm:
            add(
                "flutter build apk --release --no-pub",
                "Flutter Android Release 构建（直接调用沙箱匹配 Flutter）",
            )

    pkg_file = repo_path / "package.json"
    if pkg_file.is_file() and not pkg_file.is_symlink():
        try:
            data = json.loads(pkg_file.read_bytes().decode("utf-8"))
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict):
                skip_toks = ("verify", "test", "check", "lint", "doctor", "debug")
                for name, script_cmd in sorted(scripts.items()):
                    low = str(name).lower()
                    if any(tok in low for tok in ("android", "apk")) and not any(
                        tok in low for tok in skip_toks
                    ):
                        add(f"npm run {name}", str(script_cmd)[:72])
        except (OSError, ValueError):
            pass

    if (repo_path / "gradlew").is_file():
        if prefer_debug_build:
            add(
                "./gradlew assembleDebug",
                "根目录 Gradle Debug 构建（匹配本机 Debug 签名，推荐）",
            )
            add("./gradlew assembleRelease", "根目录 Gradle Release 构建")
        else:
            add("./gradlew assembleRelease", "根目录 Gradle Release 构建")
            add("./gradlew assembleDebug", "根目录 Gradle Debug 构建")
    if (repo_path / "android" / "gradlew").is_file():
        add("cd android && ./gradlew assembleRelease", "android/ 目录 Gradle 构建")
    return found[:12]


def _detect_android_apk_globs(
    repo_path: Path,
    existing_globs: list[str],
    *,
    build_command: str = "",
    cert_source: str = "",
) -> list[tuple[str, str]]:
    """Candidate APK output glob patterns relative to repo root."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(glob_pat: str, hint: str) -> None:
        if glob_pat and glob_pat not in seen:
            seen.add(glob_pat)
            found.append((glob_pat, hint))

    if existing_globs:
        add(existing_globs[0], "当前已登记")
    cmd_low = build_command.lower()
    is_debug_cmd = "--debug" in cmd_low or "assembledebug" in cmd_low
    if (repo_path / "pubspec.yaml").is_file():
        if is_debug_cmd:
            add(
                "build/app/outputs/flutter-apk/app-debug.apk",
                "Flutter Debug APK 默认产物（推荐）",
            )
        add(
            "build/app/outputs/flutter-apk/app-release.apk",
            "Flutter Release APK 默认产物" + ("（推荐）" if not is_debug_cmd else ""),
        )
        if not is_debug_cmd:
            add(
                "build/app/outputs/flutter-apk/app-debug.apk",
                "Flutter Debug APK 默认产物",
            )
        add("build/app/outputs/flutter-apk/*.apk", "Flutter APK 产物目录")
    if (repo_path / "app").is_dir():
        if is_debug_cmd:
            add(
                "app/build/outputs/apk/debug/*.apk",
                "标准 Android Gradle Debug 产物（推荐）",
            )
        add("app/build/outputs/apk/release/*.apk", "标准 Android Gradle Release 产物")
        if not is_debug_cmd and cert_source == "debug":
            add("app/build/outputs/apk/debug/*.apk", "标准 Android Gradle Debug 产物")
        add("app/build/outputs/apk/**/*.apk", "标准 Android Gradle 产物")
    if (repo_path / "android" / "app").is_dir():
        add(
            "android/app/build/outputs/apk/release/*.apk", "android/ 子目录 Gradle 产物"
        )
    add("dist/**/*.apk", "通用 dist 目录 APK 产物")
    add("output/**/*.apk", "通用 output 目录 APK 产物")
    return found


def _ask_build_preview_enable_choice(
    *,
    platform_label: str,
    has_build_cmd: bool,
    single_repo: bool,
    already_enabled: bool,
    already_auto_build: bool,
    already_auto_merge: bool,
    ui: UI,
) -> tuple[bool, bool, bool]:
    """Prompt on real TTYs to enable preview + auto-build (+ auto-merge) right after saving."""
    if not ui.raw_tty:
        return False, False, False
    if already_enabled and (not has_build_cmd or already_auto_build):
        return False, False, False

    options: list[Option] = []
    if has_build_cmd:
        if single_repo and not already_auto_merge:
            options.append(
                Option(
                    "all_with_merge",
                    f"启用 {platform_label} 预览 + 修复后自动构建 + 复测确认后自动合入（推荐）",
                    "形成提 Bug → 自动修复 → 自动出包 → 复测确认自动合入主分支闭环（不推送）",
                )
            )
        options.append(
            Option(
                "enable_and_auto",
                f"启用 {platform_label} 预览 + 修复后自动构建"
                + ("（推荐）" if already_auto_merge or not single_repo else ""),
                "Agent 修复完成后自动在隔离沙箱打包并进入待复测",
            )
        )
        options.append(
            Option(
                "enable_only",
                f"仅启用 {platform_label} 预览（手动点击构建）",
                "不自动触发后台构建，需要时由管理员在详情页手动点击",
            )
        )
    else:
        options.append(
            Option(
                "enable_only",
                f"立即启用 {platform_label} 预览（推荐）",
                "可在发布复测时上传已签名安装包供成员扫码复测",
            )
        )
    options.append(
        Option(
            "later",
            "暂不开启开关",
            "稍后可在网页「项目设置」里随时开启",
        )
    )
    picked = ui.select(
        f"是否立即启用 {platform_label} 自动化预览开关？",
        options,
        default=0,
        allow_cancel=True,
    )
    if picked == "all_with_merge":
        return True, True, True
    if picked == "enable_and_auto":
        return True, True, False
    if picked == "enable_only":
        return True, False, False
    return False, False, False


def _android_set_wizard(
    args: argparse.Namespace,
    ui: UI,
    *,
    embedded_in_init: bool = False,
) -> argparse.Namespace:
    """Interactive arrow-key wizard for `bugpilot android set`."""
    from .previews import android, shared

    with db.connect() as conn:
        pid = _choose_wizard_project(conn, args.project, ui, label="Android 预览")
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        if len(repos) != 1:
            raise RuntimeError("Android 预览仅支持单仓库项目，多仓库项目不能登记")
        existing = android.config(conn, pid)

    repo_path = Path(repos[0]["path"])
    if ui.styled:
        if embedded_in_init:
            ui.section("配置 Android 安装包预览", f"{pid} · {row['name']}")
        else:
            ui.banner("Android 安装包预览登记向导", f"{pid} · {row['name']}")
            ui.kv(
                "仓库",
                f"{shorten_path(repo_path)} @ {repos[0].get('branch') or '-'}",
                label_width=10,
            )
            ui.bar()

    # 1. 包名（--package）
    package = args.package or ""
    if not package:
        pkg_candidates = _detect_android_packages(
            repo_path, existing["package_name"] if existing else ""
        )
        if pkg_candidates:
            pkg_opts = [Option(name, name, hint) for name, hint in pkg_candidates] + [
                Option("__manual__", "手动输入其他包名", "例如 com.example.app")
            ]
            if embedded_in_init:
                pkg_opts.append(
                    Option("__skip__", "暂跳过 Android 预览登记", "稍后可再配置")
                )
            picked_pkg = ui.select(
                "确认 Android 应用包名（--package / applicationId）",
                pkg_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_pkg is None or picked_pkg == "__skip__":
                _abort_or_skip(embedded_in_init)
            package = "" if picked_pkg == "__manual__" else picked_pkg
        if not package:
            package = ui.text_input(
                "请输入 Android 应用包名（例如 com.example.app）：",
                validator=lambda v: bool(android.PACKAGE_NAME.fullmatch(v)),
                error_msg="包名格式无效：应为至少两段点分标识符，例如 com.example.app。",
            )

    # 2. 签名证书 / 密钥库 / Debug 默认签名
    cert, cert_sha256, cert_source = _pick_android_cert(
        repo_path,
        package,
        existing["cert_sha256"] if existing else "",
        args.cert,
        getattr(args, "cert_sha256", None),
        ui,
        allow_skip=embedded_in_init,
    )

    # 3. 构建配方（可选：自动打包 vs 仅手工上传）
    existing_cmd_list, existing_restore, existing_apk = (
        android.recipe(existing) if existing else ([], [], [])
    )
    existing_cmd = shlex.join(existing_cmd_list) if existing_cmd_list else ""
    build_command = args.build_command
    restore = list(args.restore) if args.restore is not None else None
    apk_globs = list(args.apk) if args.apk is not None else None
    clear_build = bool(args.clear_build)

    if not clear_build and build_command is None:
        cmd_candidates = _detect_android_build_commands(
            repo_path, existing_cmd, cert_source=cert_source
        )
        recipe_opts = [
            Option(
                "configure",
                "配置隔离构建命令（修复后自动打包 APK）",
                "自动推荐工程构建命令与 APK 产物路径",
            ),
            Option(
                "upload_only",
                "暂不配置构建命令（仅手工上传已签名 APK）",
                "后续随时可再运行 bugpilot android set 补齐",
            ),
        ]
        if existing_cmd:
            recipe_opts.append(
                Option("clear", "清除现有构建配方", "改为仅手工上传已签名 APK")
            )
        default_recipe = 0 if (existing_cmd or cmd_candidates) else 1
        recipe_choice = ui.select(
            "是否配置 Android 自动构建配方？",
            recipe_opts,
            default=default_recipe,
            allow_cancel=True,
        )
        if recipe_choice is None:
            _abort_or_skip(embedded_in_init)
        if recipe_choice == "clear":
            clear_build = True
        elif recipe_choice == "configure":
            cmd_opts = [Option(c, c, h) for c, h in cmd_candidates] + [
                Option(
                    "__manual__", "手动输入构建命令", "例如 ./gradlew assembleRelease"
                )
            ]
            picked_cmd = ui.select(
                "选择 Android 构建命令（--build-command）",
                cmd_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_cmd is None:
                _abort_or_skip(embedded_in_init)
            if picked_cmd == "__manual__":
                build_command = ui.text_input(
                    "请输入在仓库根目录执行的构建命令：",
                    validator=lambda v: bool(v.strip()),
                    error_msg="构建命令不能为空。",
                )
            else:
                build_command = picked_cmd

            if apk_globs is None:
                apk_candidates = _detect_android_apk_globs(
                    repo_path,
                    existing_apk,
                    build_command=build_command or "",
                    cert_source=cert_source,
                )
                apk_opts = [Option(g, g, h) for g, h in apk_candidates] + [
                    Option(
                        "__manual__",
                        "手动输入 APK 产物匹配规则",
                        "支持通配符，须恰好匹配一个文件",
                    )
                ]
                picked_apk = ui.select(
                    "选择 APK 产物路径规则（--apk）",
                    apk_opts,
                    default=0,
                    allow_cancel=True,
                )
                if picked_apk is None:
                    _abort_or_skip(embedded_in_init)
                if picked_apk == "__manual__":
                    while True:
                        raw_apk = ui.text_input(
                            "请输入 APK 产物相对路径规则（如 app/build/outputs/apk/release/*.apk）："
                        )
                        try:
                            apk_globs = shared.relative_paths([raw_apk], "产物规则")
                            break
                        except shared.PreviewError as exc:
                            ui.warn(str(exc))
                else:
                    apk_globs = [picked_apk]

            if restore is None:
                if ui.raw_tty:
                    restore = list(existing_restore) if existing_restore else None
                else:
                    ignored_candidates = _detect_ignored_candidates(
                        repo_path, existing_restore
                    )
                    if ignored_candidates:
                        ui.note(
                            "如果构建命令依赖被 Git 忽略的本地配置或签名目录（如 key.properties、.secrets/android），可在下一步勾选只读挂回。"
                        )
                        need_restore = ui.confirm(
                            "构建前是否需要只读挂回仓库内被 Git 忽略的文件/目录（--restore）？",
                            default=bool(existing_restore),
                        )
                        if need_restore:
                            picked_restore = ui.multiselect(
                                "选择要挂回的被忽略路径（空格勾选，回车确认）",
                                [Option(p, p, "") for p in ignored_candidates],
                                defaults=existing_restore,
                                allow_cancel=True,
                            )
                            if picked_restore is None:
                                _abort_or_skip(embedded_in_init)
                            restore = picked_restore
                        else:
                            restore = []

    # 4. 自动构建监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if existing else []
    watch = list(args.watch) if args.watch is not None else None
    clear_watch = bool(args.clear_watch)
    if (
        not clear_watch
        and watch is None
        and not (
            embedded_in_init
            and not _repo_workspace_dirs(repo_path)
            and not existing_watch
        )
    ):
        ws_dirs = _repo_workspace_dirs(repo_path)
        watch_candidates = _detect_watch_candidates(repo_path, existing_watch)
        if len(watch_candidates) > 1:
            mode = ui.select(
                "设置自动构建触发范围（--watch）",
                [
                    Option(
                        "all",
                        "所有修复均触发自动构建（默认，最稳妥）",
                        "任何修复提交都会触发，不用担心漏构",
                    ),
                    Option(
                        "filter",
                        "仅改动指定目录时自动构建（适合前后端同仓 Monorepo）",
                        "手动构建仍随时可用",
                    ),
                ],
                default=1 if existing_watch else 0,
                allow_cancel=True,
            )
            if mode is None:
                _abort_or_skip(embedded_in_init)
            if mode == "filter":
                ws_set = set(ws_dirs)
                default_watch = existing_watch or ws_dirs
                picked_watch = ui.multiselect(
                    "选择监听路径前缀（空格勾选，回车确认）",
                    [
                        Option(
                            p,
                            p,
                            "workspace 子包（推荐）" if p in ws_set else "",
                        )
                        for p in watch_candidates
                    ],
                    defaults=default_watch,
                    allow_cancel=True,
                )
                if picked_watch is None:
                    _abort_or_skip(embedded_in_init)
                watch = picked_watch
                if not watch and existing_watch:
                    clear_watch = True
            elif existing_watch:
                clear_watch = True

    # 5. 汇总确认
    if ui.styled:
        ui.section("Android 预览登记摘要" if embedded_in_init else "登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        ui.kv("包名", package, label_width=10)
        cert_text = (
            shorten_path(cert)
            if cert
            else f"{cert_sha256[:16]}…（本机 Android Debug 签名）"
            if cert_sha256 and cert_source == "debug"
            else f"{cert_sha256[:16]}…"
            if cert_sha256
            else f"沿用已登记指纹（{existing['cert_sha256'][:16]}…）"
        )
        ui.kv("签名证书", cert_text, label_width=10)
        if clear_build:
            ui.kv("构建配方", "清除（仅手工上传 APK）", label_width=10)
        elif build_command:
            ui.kv("构建命令", build_command, label_width=10)
            if apk_globs:
                ui.kv("产物规则", "、".join(apk_globs), label_width=10)
            if restore:
                ui.kv("挂回路径", "、".join(restore), label_width=10)
            elif ui.raw_tty:
                ui.kv(
                    "本地配置",
                    "编译时自动只读关联未入库签名与配置文件",
                    label_width=10,
                )
        else:
            ui.kv("构建配方", "暂不配置（仅手工上传 APK）", label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        elif clear_watch:
            ui.kv("监听路径", "已清除（所有修复均触发）", label_width=10)
        ui.bar()
    if not ui.confirm("确认保存以上 Android 预览配置？", default=True):
        _abort_or_skip(embedded_in_init)

    has_final_cmd = bool(not clear_build and (build_command or existing_cmd))
    if (
        not embedded_in_init
        and not getattr(args, "enable", False)
        and not getattr(args, "auto_build", False)
    ):
        en, auto_b, auto_m = _ask_build_preview_enable_choice(
            platform_label="Android",
            has_build_cmd=has_final_cmd,
            single_repo=len(repos) == 1,
            already_enabled=bool(existing and existing["enabled"]),
            already_auto_build=bool(existing and existing["auto_build"]),
            already_auto_merge=bool(row["auto_merge"]),
            ui=ui,
        )
        if en:
            args.enable = True
        if auto_b:
            args.auto_build = True
        if auto_m:
            args.enable_auto_merge = True

    args.project = pid
    args.package = package
    args.cert = cert
    args.cert_sha256 = cert_sha256 or None
    args.build_command = build_command
    args.restore = restore
    args.apk = apk_globs
    args.clear_build = clear_build
    args.watch = watch
    args.clear_watch = clear_watch
    return args


def _detect_ios_bundle_ids(repo_path: Path, existing: str) -> list[tuple[str, str]]:
    """Read-only scan of Xcode project.pbxproj files for candidate iOS Bundle IDs."""
    from .previews import ios

    found: list[tuple[str, str]] = []
    examples: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(bid: str, source: str) -> None:
        bid = bid.strip()
        if not bid or bid in seen or not ios.BUNDLE_ID.fullmatch(bid):
            return
        low = bid.lower()
        if low.endswith((".runner.runnertests", ".runnertests", ".tests", ".uitests")):
            return
        seen.add(bid)
        if low.startswith(("com.example.", "org.example.")) and bid != existing:
            examples.append((bid, f"{source} · 默认示例 Bundle ID"))
            return
        found.append((bid, source))

    if existing:
        add(existing, "当前已登记")

    skip_dirs = {
        ".git",
        "node_modules",
        "build",
        "dist",
        "Pods",
        ".dart_tool",
        "DerivedData",
    }
    bid_re = re.compile(
        r"""PRODUCT_BUNDLE_IDENTIFIER\s*=\s*["']?([A-Za-z0-9][A-Za-z0-9.-]+)["']?\s*;"""
    )
    root_resolved = repo_path.resolve()
    scanned = 0
    for root_dir, dirs, fnames in os.walk(repo_path):
        rel_parts = Path(root_dir).relative_to(repo_path).parts
        if len(rel_parts) > 5 or (
            rel_parts and rel_parts[0] in ("macos", "windows", "linux")
        ):
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
        )
        for fname in sorted(fnames):
            if fname != "project.pbxproj":
                continue
            path = Path(root_dir) / fname
            if path.is_symlink():
                continue
            try:
                if (
                    not path.resolve().is_relative_to(root_resolved)
                    or path.lstat().st_size > 2 * 1024 * 1024
                ):
                    continue
                text = path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            scanned += 1
            rel = path.relative_to(repo_path).as_posix()
            for m in bid_re.finditer(text):
                add(m.group(1), rel)
            if scanned >= 12 or len(found) >= 8:
                return (found + examples)[:8]
    return (found + examples)[:8]


def _pick_ios_cert(
    bundle_id: str,
    existing_digest: str,
    existing_cert: Path | None,
    existing_hex: str | None,
    ui: UI,
    *,
    allow_skip: bool = False,
) -> tuple[Path | None, str]:
    """Interactive selector for iOS signing certificate (local Provisioning Profile or .cer)."""
    from .previews import android, ios, shared

    if existing_cert is not None:
        return existing_cert, ""
    if existing_hex:
        return None, existing_hex.strip().lower()

    options: list[Option] = []
    if existing_digest:
        options.append(
            Option(
                "__keep__",
                f"沿用已登记的签名证书指纹（{existing_digest[:16]}…）",
                "不重新读取证书",
            )
        )
    discovered_profiles = ios.discover_signing_candidates(bundle_id)
    for cand in discovered_profiles:
        digest = str(cand["cert_sha256"])
        method_lbl = ios.EXPORT_METHOD_LABELS.get(
            str(cand["export_method"]), str(cand["export_method"])
        )
        dev_txt = (
            f" · {cand['device_count']} 台设备" if cand.get("device_count") else ""
        )
        exp_txt = f" · 有效至 {cand['expires_at']}" if cand.get("expires_at") else ""
        options.append(
            Option(
                f"hex:{digest}",
                f"{cand['subject']}（{digest[:12]}…）",
                f"{cand['profile_name']} · {method_lbl}{dev_txt}{exp_txt}",
            )
        )
    for path in _recent_download_certs():
        options.append(Option(f"file:{path}", path.name, shorten_path(path.parent)))
    if allow_skip and not discovered_profiles and not existing_digest:
        options.append(
            Option(
                "__skip__",
                "暂跳过 iOS 预览登记（推荐：本机尚未检测到匹配的 Apple 真机描述文件）",
                "稍后在 Xcode 登录 Apple 开发者账号后运行 bugpilot ios set 即可补齐",
            )
        )
    options.append(
        Option(
            "__manual__",
            "手动输入签名证书文件路径或 64 位 SHA-256 指纹",
            "支持 .cer / .crt / .pem 文件，或 64 位十六进制指纹",
        )
    )
    if allow_skip and (discovered_profiles or existing_digest):
        options.append(
            Option(
                "__skip__",
                "暂跳过 iOS 预览登记",
                "稍后可随时运行 bugpilot ios set 补齐",
            )
        )
    if len(options) > 1:
        picked = ui.select(
            "选择 iOS 签名证书（自动从本机描述文件只读识别，仅保存 SHA-256 指纹）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None or picked == "__skip__":
            _abort_or_skip(allow_skip)
        if picked == "__keep__":
            return None, ""
        if picked.startswith("hex:"):
            return None, picked[4:]
        if picked.startswith("file:"):
            candidate = Path(picked[5:])
            try:
                android.fingerprint(candidate)
                return candidate, ""
            except shared.PreviewError as exc:
                ui.warn(str(exc))

    ui.note("仅记录签名证书 SHA-256 指纹用于校验 IPA，BugPilot 不拷贝私钥或描述文件。")
    while True:
        raw = ui.text_input(
            "请输入证书文件路径（.cer/.crt/.pem）或 64 位 SHA-256 指纹（输入 q 取消）："
        )
        if raw.lower() in ("q", "quit", "exit"):
            _abort_or_skip(allow_skip)
        cleaned_hex = raw.strip().lower().replace(":", "")
        if re.fullmatch(r"[0-9a-f]{64}", cleaned_hex):
            return None, cleaned_hex
        candidate = _strip_shell_path(raw)
        try:
            android.fingerprint(candidate)
            return candidate, ""
        except shared.PreviewError as exc:
            ui.warn(str(exc))


def _detect_ios_build_commands(
    repo_path: Path, existing_cmd: str
) -> list[tuple[str, str]]:
    """Read-only candidate iOS IPA build commands."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(cmd: str, hint: str) -> None:
        cmd = cmd.strip()
        if cmd and cmd not in seen:
            seen.add(cmd)
            found.append((cmd, hint))

    if existing_cmd:
        add(existing_cmd, "当前已登记")

    if (repo_path / "pubspec.yaml").is_file():
        from . import inspect_env

        has_fvm = (
            (repo_path / ".fvmrc").is_file()
            or (repo_path / ".fvm" / "fvm_config.json").is_file()
        ) and inspect_env._manager_installed("fvm", Path.home().resolve())
        prefix = "fvm flutter" if has_fvm else "flutter"
        add(
            f"{prefix} build ipa --release --no-pub --export-method development",
            "Flutter iOS Development 导出（推荐，适配本机开发描述文件与已登记真机）",
        )
        add(
            f"{prefix} build ipa --release --no-pub --export-method ad-hoc",
            "Flutter iOS Ad Hoc 导出（适配 Ad Hoc 分发描述文件）",
        )
    return found[:10]


def _detect_ios_ipa_globs(
    repo_path: Path, existing_globs: list[str]
) -> list[tuple[str, str]]:
    """Candidate IPA output glob patterns relative to repo root."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(glob_pat: str, hint: str) -> None:
        if glob_pat and glob_pat not in seen:
            seen.add(glob_pat)
            found.append((glob_pat, hint))

    if existing_globs:
        add(existing_globs[0], "当前已登记")
    if (repo_path / "pubspec.yaml").is_file():
        add("build/ios/ipa/*.ipa", "Flutter build ipa 默认产物（推荐）")
    add("build/**/*.ipa", "通用 build 目录 IPA 产物")
    add("dist/**/*.ipa", "通用 dist 目录 IPA 产物")
    return found


def _ios_set_wizard(
    args: argparse.Namespace,
    ui: UI,
    *,
    embedded_in_init: bool = False,
) -> argparse.Namespace:
    """Interactive arrow-key wizard for `bugpilot ios set`."""
    from .previews import ios, shared

    with db.connect() as conn:
        pid = _choose_wizard_project(conn, args.project, ui, label="iOS 预览")
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        if len(repos) != 1:
            raise RuntimeError("iOS 预览仅支持单仓库项目，多仓库项目不能登记")
        existing = ios.config(conn, pid)
        is_cfg = ios.is_configured(existing)

    repo_path = Path(repos[0]["path"])
    if ui.styled:
        if embedded_in_init:
            ui.section("配置 iOS 安装包预览", f"{pid} · {row['name']}")
        else:
            ui.banner("iOS 安装包预览登记向导", f"{pid} · {row['name']}")
            ui.kv(
                "仓库",
                f"{shorten_path(repo_path)} @ {repos[0].get('branch') or '-'}",
                label_width=10,
            )
            ui.bar()

    # 1. Bundle ID（--bundle-id）
    bundle_id = getattr(args, "bundle_id", None) or ""
    if not bundle_id:
        bid_candidates = _detect_ios_bundle_ids(
            repo_path, existing["package_name"] if is_cfg else ""
        )
        if bid_candidates:
            bid_opts = [Option(name, name, hint) for name, hint in bid_candidates] + [
                Option("__manual__", "手动输入其他 Bundle ID", "例如 com.example.app")
            ]
            if embedded_in_init:
                bid_opts.append(
                    Option("__skip__", "暂跳过 iOS 预览登记", "稍后可再配置")
                )
            picked_bid = ui.select(
                "确认 iOS 应用 Bundle ID（--bundle-id / CFBundleIdentifier）",
                bid_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_bid is None or picked_bid == "__skip__":
                _abort_or_skip(embedded_in_init)
            bundle_id = "" if picked_bid == "__manual__" else picked_bid
        if not bundle_id:
            bundle_id = ui.text_input(
                "请输入 iOS 应用 Bundle ID（例如 com.example.app）：",
                validator=lambda v: bool(ios.BUNDLE_ID.fullmatch(v)),
                error_msg="Bundle ID 格式无效：应为至少两段点分标识符，例如 com.example.app。",
            )

    # 2. 签名证书（本机描述文件自动识别 / .cer 文件 / 64 位 SHA-256）
    cert, cert_sha256 = _pick_ios_cert(
        bundle_id,
        existing["cert_sha256"] if is_cfg else "",
        args.cert,
        getattr(args, "cert_sha256", None),
        ui,
        allow_skip=embedded_in_init,
    )

    # 3. 构建配方（可选：自动打包 vs 仅手工上传）
    existing_cmd_list, existing_restore, existing_ipa = (
        ios.recipe(existing) if is_cfg else ([], [], [])
    )
    existing_cmd = shlex.join(existing_cmd_list) if existing_cmd_list else ""
    build_command = args.build_command
    restore = list(args.restore) if args.restore is not None else None
    ipa_globs = list(args.ipa) if args.ipa is not None else None
    clear_build = bool(args.clear_build)

    if not clear_build and build_command is None:
        cmd_candidates = _detect_ios_build_commands(repo_path, existing_cmd)
        recipe_opts = [
            Option(
                "configure",
                "配置隔离构建命令（修复后自动打包 IPA 并支持无线直装）",
                "需要提供构建命令与 IPA 产物规则",
            ),
            Option(
                "upload_only",
                "暂不配置构建命令（仅手工上传已签名 IPA）",
                "后续随时可再运行 bugpilot ios set 补齐",
            ),
        ]
        if existing_cmd:
            recipe_opts.append(
                Option("clear", "清除现有构建配方", "改为仅手工上传已签名 IPA")
            )
        default_recipe = 0 if (existing_cmd or cmd_candidates) else 1
        recipe_choice = ui.select(
            "是否配置 iOS 自动构建配方？",
            recipe_opts,
            default=default_recipe,
            allow_cancel=True,
        )
        if recipe_choice is None:
            _abort_or_skip(embedded_in_init)
        if recipe_choice == "clear":
            clear_build = True
        elif recipe_choice == "configure":
            cmd_opts = [Option(c, c, h) for c, h in cmd_candidates] + [
                Option(
                    "__manual__",
                    "手动输入构建命令",
                    "须导出 Development / Ad Hoc / Enterprise 签名的 .ipa",
                )
            ]
            picked_cmd = ui.select(
                "选择 iOS 构建命令（--build-command）",
                cmd_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_cmd is None:
                _abort_or_skip(embedded_in_init)
            if picked_cmd == "__manual__":
                build_command = ui.text_input(
                    "请输入在仓库根目录执行的构建命令：",
                    validator=lambda v: bool(v.strip()),
                    error_msg="构建命令不能为空。",
                )
            else:
                build_command = picked_cmd

            if ipa_globs is None:
                ipa_candidates = _detect_ios_ipa_globs(repo_path, existing_ipa)
                ipa_opts = [Option(g, g, h) for g, h in ipa_candidates] + [
                    Option(
                        "__manual__",
                        "手动输入 IPA 产物匹配规则",
                        "支持通配符，须恰好匹配一个文件",
                    )
                ]
                picked_ipa = ui.select(
                    "选择 IPA 产物路径规则（--ipa）",
                    ipa_opts,
                    default=0,
                    allow_cancel=True,
                )
                if picked_ipa is None:
                    _abort_or_skip(embedded_in_init)
                if picked_ipa == "__manual__":
                    while True:
                        raw_ipa = ui.text_input(
                            "请输入 IPA 产物相对路径规则（如 build/ios/ipa/*.ipa）："
                        )
                        try:
                            ipa_globs = shared.relative_paths([raw_ipa], "产物规则")
                            break
                        except shared.PreviewError as exc:
                            ui.warn(str(exc))
                else:
                    ipa_globs = [picked_ipa]

            if restore is None:
                if ui.raw_tty:
                    restore = list(existing_restore) if existing_restore else None
                else:
                    ignored_candidates = _detect_ignored_candidates(
                        repo_path, existing_restore
                    )
                    if ignored_candidates:
                        need_restore = ui.confirm(
                            "构建前是否需要只读挂回仓库内被 Git 忽略的配置文件（--restore）？",
                            default=bool(existing_restore),
                        )
                        if need_restore:
                            picked_restore = ui.multiselect(
                                "选择要挂回的被忽略路径（空格勾选，回车确认）",
                                [Option(p, p, "") for p in ignored_candidates],
                                defaults=existing_restore,
                                allow_cancel=True,
                            )
                            if picked_restore is None:
                                _abort_or_skip(embedded_in_init)
                            restore = picked_restore
                        else:
                            restore = []

    # 4. 自动构建监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if is_cfg else []
    watch = list(args.watch) if args.watch is not None else None
    clear_watch = bool(args.clear_watch)
    if (
        not clear_watch
        and watch is None
        and not (
            embedded_in_init
            and not _repo_workspace_dirs(repo_path)
            and not existing_watch
        )
    ):
        ws_dirs = _repo_workspace_dirs(repo_path)
        watch_candidates = _detect_watch_candidates(repo_path, existing_watch)
        if len(watch_candidates) > 1:
            mode = ui.select(
                "设置自动构建触发范围（--watch）",
                [
                    Option(
                        "all",
                        "所有修复均触发自动构建（默认，最稳妥）",
                        "任何修复提交都会触发，不用担心漏构",
                    ),
                    Option(
                        "filter",
                        "仅改动指定目录时自动构建（适合前后端同仓 Monorepo）",
                        "手动构建仍随时可用",
                    ),
                ],
                default=1 if existing_watch else 0,
                allow_cancel=True,
            )
            if mode is None:
                _abort_or_skip(embedded_in_init)
            if mode == "filter":
                ws_set = set(ws_dirs)
                default_watch = existing_watch or ws_dirs
                picked_watch = ui.multiselect(
                    "选择监听路径前缀（空格勾选，回车确认）",
                    [
                        Option(
                            p,
                            p,
                            "workspace 子包（推荐）" if p in ws_set else "",
                        )
                        for p in watch_candidates
                    ],
                    defaults=default_watch,
                    allow_cancel=True,
                )
                if picked_watch is None:
                    _abort_or_skip(embedded_in_init)
                watch = picked_watch
                if not watch and existing_watch:
                    clear_watch = True
            elif existing_watch:
                clear_watch = True

    # 5. 汇总确认
    if ui.styled:
        ui.section("iOS 预览登记摘要" if embedded_in_init else "登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        ui.kv("Bundle ID", bundle_id, label_width=10)
        cert_text = (
            shorten_path(cert)
            if cert
            else f"{cert_sha256[:16]}…"
            if cert_sha256
            else f"沿用已登记指纹（{existing['cert_sha256'][:16]}…）"
        )
        ui.kv("签名证书", cert_text, label_width=10)
        if clear_build:
            ui.kv("构建配方", "清除（仅手工上传 IPA）", label_width=10)
        elif build_command:
            ui.kv("构建命令", build_command, label_width=10)
            if ipa_globs:
                ui.kv("产物规则", "、".join(ipa_globs), label_width=10)
            if restore:
                ui.kv("挂回路径", "、".join(restore), label_width=10)
            elif ui.raw_tty:
                ui.kv("本地配置", "编译时自动只读关联未入库配置文件", label_width=10)
        else:
            ui.kv("构建配方", "暂不配置（仅手工上传 IPA）", label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        elif clear_watch:
            ui.kv("监听路径", "已清除（所有修复均触发）", label_width=10)
        ui.bar()
    if not ui.confirm("确认保存以上 iOS 预览配置？", default=True):
        _abort_or_skip(embedded_in_init)

    has_final_cmd = bool(not clear_build and (build_command or existing_cmd))
    if (
        not embedded_in_init
        and not getattr(args, "enable", False)
        and not getattr(args, "auto_build", False)
    ):
        en, auto_b, auto_m = _ask_build_preview_enable_choice(
            platform_label="iOS",
            has_build_cmd=has_final_cmd,
            single_repo=len(repos) == 1,
            already_enabled=bool(is_cfg and existing["enabled"]),
            already_auto_build=bool(is_cfg and existing["auto_build"]),
            already_auto_merge=bool(row["auto_merge"]),
            ui=ui,
        )
        if en:
            args.enable = True
        if auto_b:
            args.auto_build = True
        if auto_m:
            args.enable_auto_merge = True

    args.project = pid
    args.bundle_id = bundle_id
    args.cert = cert
    args.cert_sha256 = cert_sha256 or None
    args.build_command = build_command
    args.restore = restore
    args.ipa = ipa_globs
    args.clear_build = clear_build
    args.watch = watch
    args.clear_watch = clear_watch
    return args


def _launch_preview_menu(pid: str, ui: UI) -> int:
    """Interactive submenu to view or configure WeChat / Android / iOS / Static previews."""
    action = ui.select(
        "构建预览操作",
        [
            Option(
                "status",
                "查看项目的微信 / Android / iOS 预览状态",
                "只读查看登记与工具就绪状态",
            ),
            Option(
                "wechat_set",
                "交互式登记微信小程序预览 (wechat set)",
                "自动识别构建脚本、产物目录与 AppID",
            ),
            Option(
                "android_set",
                "交互式登记 Android 安装包预览 (android set)",
                "自动识别包名、证书与构建配方",
            ),
            Option(
                "ios_set",
                "交互式登记 iOS 安装包预览 (ios set)",
                "自动识别 Bundle ID、本机签名证书与 IPA 构建配方",
            ),
            Option(
                "static",
                "查看或启用本机静态网页预览 (static-preview)",
                "适用于单仓 Vue / Vite 前端项目",
            ),
        ],
        default=0,
        allow_cancel=True,
    )
    if action is None:
        return 0
    if action == "status":
        return _show_preview_status(pid, ui)
    from .previews.shared import PreviewError

    if action == "wechat_set":
        from .previews.wechat import DEFAULT_ROBOTS, run_cli

        wizard_args = argparse.Namespace(
            cmd="wechat",
            wechat="set",
            project=pid,
            test_script="",
            test_dist="dist/build/mp-weixin",
            test_appid="",
            test_key=None,
            prod_script="",
            prod_dist="dist/build/mp-weixin",
            prod_appid="",
            prod_key=None,
            robot=DEFAULT_ROBOTS,
            node="",
            dir="",
            restore=[],
            build_network="none",
            watch=[],
            no_input=False,
        )
        wizard_args = _wechat_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "android_set":
        from .previews.android import run_cli

        wizard_args = argparse.Namespace(
            cmd="android",
            android="set",
            project=pid,
            package=None,
            cert=None,
            cert_sha256=None,
            build_command=None,
            restore=None,
            apk=None,
            clear_build=False,
            watch=None,
            clear_watch=False,
            enable=False,
            auto_build=False,
            enable_auto_merge=False,
        )
        wizard_args = _android_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "ios_set":
        from .previews.ios import run_cli

        wizard_args = argparse.Namespace(
            cmd="ios",
            ios="set",
            project=pid,
            bundle_id=None,
            cert=None,
            cert_sha256=None,
            build_command=None,
            restore=None,
            ipa=None,
            clear_build=False,
            watch=None,
            clear_watch=False,
            enable=False,
            auto_build=False,
            enable_auto_merge=False,
        )
        wizard_args = _ios_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "static":
        from .previews.static import configure

        static_act = ui.select(
            "网页静态预览操作",
            [
                Option("show", "查看当前网页静态预览状态", ""),
                Option(
                    "set",
                    "配置或更新网页静态预览（交互向导）",
                    "支持纯静态 HTML、build.sh、Vue / React / Vite / Astro 等",
                ),
                Option("enable", "启用网页静态预览", ""),
                Option("disable", "停用网页静态预览", ""),
            ],
            default=0,
            allow_cancel=True,
        )
        if static_act is None:
            return 0
        try:
            if static_act == "set":
                with db.connect() as conn:
                    info = db.project(conn, projects.find(conn, pid))
                if len(info.repos) != 1:
                    raise PreviewError("静态预览仅支持单仓库项目")
                result = _static_preview_set_wizard(pid, Path(info.repos[0].path), ui)
            else:
                result = configure(static_act, pid)
        except _WizardSkipped:
            return 0
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
        _render_static_preview(result, ui, as_json=False)
        return 0
    return 0


def _show_preview_status(pid: str, ui: UI) -> int:
    """Read-only overview of a project's WeChat, Android & iOS preview registrations."""
    from .previews import android as android_preview
    from .previews import ios as ios_preview
    from .previews import wechat as wechat_preview

    with db.connect() as conn:
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        wx = wechat_preview.project_info(conn, row, repos)
        apk_head = android_preview._registered(conn, pid)
        apk_body = android_preview._recipe_text(conn, pid)
        ipa_head = ios_preview._registered(conn, pid)
        ipa_body = ios_preview._recipe_text(conn, pid)
    if ui.styled:
        ui.banner("构建预览状态", f"{pid} · {row['name']}")
        ui.section("微信小程序预览")
        buf = io.StringIO()
        from contextlib import redirect_stdout

        with redirect_stdout(buf):
            wechat_preview.show(wx, detail=True)
        for line in buf.getvalue().splitlines():
            ui.bar(line)
        ui.section("Android 安装包预览")
        ui.bar(apk_head)
        for line in apk_body.splitlines():
            ui.bar(line)
        ui.section("iOS 安装包预览")
        ui.bar(ipa_head)
        for line in ipa_body.splitlines():
            ui.bar(line)
        ui.end()
    else:
        print(f"{pid}  {row['name']}")
        wechat_preview.show(wx, detail=True)
        print(apk_head)
        if apk_body:
            print(apk_body)
        print(ipa_head)
        if ipa_body:
            print(ipa_body)
    return 0


def _repo_guide_summary(pid: str, repo) -> str:
    """Concise effective guide label for `status` / `show`."""
    from . import guides

    stored: dict[str, object] = {}
    try:
        with db.connect() as conn:
            stored = guides.load_for_project(conn, pid).get(repo.path, {})
    except sqlite3.Error:
        pass
    info = guides.inspect_repo_guides(
        Path(repo.path),
        repo.branch,
        guide_dir=repo.guide_dir or ".",
        managed_content=str(stored.get("content") or ""),
        managed_updated_at=str(stored.get("updated_at") or ""),
        toolchains=dict(stored.get("toolchains") or {}),  # type: ignore[arg-type]
    )
    parts: list[str] = []
    if info["effective_source"] == "repository":
        parts.append("、".join(info["baseline_files"]))
    elif info["effective_source"] == "managed":
        parts.append("BugPilot 内部规范")
    elif info["uncommitted_files"]:
        parts.append(f"未合入主分支（工作区有 {'、'.join(info['uncommitted_files'])}）")
    else:
        parts.append("未声明")
    if info["toolchains"]:
        tc_text = "、".join(f"{k}={v}" for k, v in sorted(info["toolchains"].items()))
        parts.append(f"兜底 {tc_text}")
    return " · ".join(parts)


def _show_plain(info: Project, *, qr: bool = False) -> None:
    active = "已启用" if info.enabled else "暂停"
    summary = f"{info.id}  {info.name}  [{info.access}]  Agent {active}"
    print(summary if qr else f"{summary}  {info.url}")
    if info.counts:
        print("Bug：", " · ".join(f"{k} {v}" for k, v in info.counts.items()))
    for repo in info.repos:
        print(f"  {repo.path}  {repo.stack}  @ {repo.branch or '无基线'}")
        print("  工具链：" + ("、".join(repo.managers) or "无"))
        print("  规范：" + _repo_guide_summary(info.id, repo))
        for check in repo.checks:
            print("  验证：" + check)
        if repo.verify == "agent":
            print("  验证：由 Agent 自行执行，BugPilot 不做独立验证")
            for reason in repo.unverified:
                print(f"  原因：{reason}")
    if preview_line := _preview_status_summary(info):
        print(f"  预览：{preview_line}")
    for blocker in info.blockers:
        print(f"  暂停原因：{blocker}")
    if qr or info.access == "both":
        local = info.url if info.access == "lan" else f"{db.lan_url()}/p/{info.id}"
        if local.startswith("https://127.0.0.1:"):
            print(f"仅本机访问：{local}")
            print(_LOOPBACK_HINT)
            if info.url == local:
                if qr:
                    print(_admin_hint())
                return
        else:
            print(f"局域网访问链接：{local}")
        if qr and info.url != local:
            print(f"外网访问链接：{info.url}")
    if qr:
        link, matrix = write_qr(info)
        print(f"项目二维码（不含邀请码）：{link}")
        if sys.stdout.isatty():
            matrix.print_ascii(invert=True)
        if info.access == "lan":
            print("新设备请先安装并信任 BugPilot 根证书。", end="")
        print(_admin_hint())


def show(
    info: Project,
    *,
    qr: bool = False,
    ui: UI | None = None,
    compact: bool = False,
) -> None:
    ui = ui or UI()
    if not ui.styled:
        _show_plain(info, qr=qr)
        return

    access_badge = (
        ui.tag("局域网+外网", "cyan")
        if info.access == "both"
        else ui.tag("仅局域网", "dim")
    )
    agent_lamp = (
        ui.lamp("Agent 已启用", "green")
        if info.enabled
        else ui.lamp("Agent 暂停", "magenta" if info.blockers else "dim")
    )
    head = (
        f"{ui.cyan('◇')}  {ui.bold(info.id)}  {ui.bold(info.name)}"
        f"  {access_badge}  {agent_lamp}"
    )
    ui.write(ui.dim("│"))
    ui.write(head)

    if info.counts:
        ui.kv("Bug", ui.format_counts(info.counts), label_width=8)

    for repo in info.repos:
        branch_text = (
            ui.green(f"@ {repo.branch}") if repo.branch else ui.red("@ 无基线")
        )
        stack_text = ui.dim(f"({repo.stack})") if repo.stack else ""
        repo_line = f"{shorten_path(repo.path)}  {stack_text}  {branch_text}"
        ui.kv("仓库", repo_line.strip(), label_width=8)
        if not compact:
            managers = "、".join(repo.managers) or "无"
            guides_label = _repo_guide_summary(info.id, repo)
            ui.kv(
                "工具链",
                f"{managers}  {ui.dim('·  规范')} {guides_label}",
                label_width=8,
            )
            for check in repo.checks:
                ui.kv("验证", check, label_width=8)
            if repo.verify == "agent":
                ui.kv(
                    "验证",
                    "由 Agent 自行执行（BugPilot 不做独立验证）",
                    label_width=8,
                )
                for reason in repo.unverified:
                    ui.kv("原因", ui.dim(reason), label_width=8)

    if not compact and (preview_line := _preview_status_summary(info)):
        ui.kv("预览", preview_line, label_width=8)

    for blocker in info.blockers:
        ui.warn(f"暂停原因：{blocker}")

    local = info.url if info.access == "lan" else f"{db.lan_url()}/p/{info.id}"
    loopback_only = local.startswith("https://127.0.0.1:")
    if qr or info.access == "both":
        if loopback_only:
            ui.kv("仅本机", ui.cyan(local), status="warn", label_width=8)
            ui.note(_LOOPBACK_HINT)
            if info.url == local:
                if qr:
                    ui.note(_admin_hint())
                return
        else:
            ui.kv("局域网", ui.cyan(local), label_width=8)
        if info.url != local:
            ui.kv("外网", ui.cyan(info.url), label_width=8)
    else:
        ui.kv("链接", ui.cyan(info.url), label_width=8)

    if qr:
        link, matrix = write_qr(info)
        ui.kv(
            "二维码", f"{shorten_path(link)} {ui.dim('（不含邀请码）')}", label_width=8
        )
        if sys.stdout.isatty():
            ui.bar()
            matrix.print_ascii(invert=True)
        tip = _admin_hint()
        if info.access == "lan":
            tip = "新设备请先安装并信任 BugPilot 根证书。" + tip
        ui.note(tip)


def confirm(question: str, *, default: bool = False, ui: UI | None = None) -> bool:
    return (ui or UI()).confirm(question, default=default)


def setup_external(ui: UI | None = None) -> bool:
    from . import site

    ui = ui or UI()
    if ui.styled and ui.raw_tty:
        ui.section("开通 Cloudflare 外网访问", "workers.dev + Zero Trust 邮箱验证")
        ui.note("需要 Cloudflare 账号、workers.dev 子域和 Zero Trust 邮箱验证码。")
    else:
        print(
            "本机尚未开通外网。需要 Cloudflare 账号、workers.dev 子域和 Zero Trust 邮箱验证码。"
        )
    if not confirm("现在按步骤开通？选 n 保留局域网访问。", ui=ui):
        return False

    ui.step(
        1,
        3,
        "确认本机已安装 cloudflared 2025.7.0+（未安装可运行 brew install cloudflared）。",
    )
    site.connector()
    site.check_origin()
    if ui.styled and ui.raw_tty:
        ui.note(
            "在 Workers & Pages 确认子域，在 Zero Trust → Integrations → Identity providers 启用 One-time PIN。"
        )
        ui.note("https://dash.cloudflare.com/  ·  子域和团队名称自动查询。")
    else:
        print(
            "     在 Workers & Pages 确认子域，在 Zero Trust → Integrations → Identity providers 启用 One-time PIN。"
        )
        print("     https://dash.cloudflare.com/  ·  子域和团队名称自动查询。")
    try:
        options = site.read_options()
        ui.step(2, 3, "已读取本机 site.toml，只补充空缺项，不改写文件。")
    except FileNotFoundError:
        options = site.SiteOptions()
        ui.step(2, 3, "填写登录信息，本次输入不写入 site.toml。")
    while not site.valid_account_id(options.account_id):
        options.account_id = ui.text_input(
            "Cloudflare Account ID（32 位十六进制，不是 Token）："
        )
    while not site.valid_email(options.admin_email):
        options.admin_email = ui.text_input("接收验证码的管理员邮箱：")
    if not options.allow_emails:
        while True:
            raw = ui.text_input("额外允许的成员邮箱（逗号分隔，回车仅管理员）：")
            options.allow_emails = [
                x.strip() for x in raw.replace("，", ",").split(",") if x.strip()
            ]
            if all(site.valid_email(email) for email in options.allow_emails):
                break
            if ui.styled and ui.raw_tty:
                ui.warn("请填写具体的邮箱地址，不支持通配符。")
            else:
                print("请填写具体的邮箱地址，不支持通配符。")
    site.validate_options(options)
    ui.step(3, 3, "将创建受 Access 保护的 Worker、邮箱白名单、VPC 和私有隧道。")
    summary = f"允许管理员和 {len(options.allow_emails)} 个额外邮箱通过验证；项目成员仍需邀请。"
    if ui.styled and ui.raw_tty:
        ui.note(summary)
    else:
        print(f"     {summary}")
    if not options.api_token.get_secret_value():
        token_lines = (
            "请准备账号级 API Token（确认后隐藏输入）：https://dash.cloudflare.com/profile/api-tokens",
            "Edit: Workers Scripts、Cloudflare Tunnel、Access: Apps and Policies",
            "Read: Access: Organizations, Identity Providers, and Groups；Admin: Connectivity Directory",
        )
        for line in token_lines:
            if ui.styled and ui.raw_tty:
                ui.note(line)
            else:
                print(f"     {line}")
    if not confirm("确认创建 Cloudflare 资源并为本项目启用外网？", ui=ui):
        return False
    site.apply_site(options)
    return True


def _open_project(info: Project, ui: UI, *, entry: str | None = None) -> None:
    lan = info.lan_url or info.url
    both = info.url != lan
    if entry is None and both and ui.interactive:
        # 交互终端先选入口；非交互环境沿用默认的外网链接。
        entry = ui.select(
            "打开哪个入口",
            [Option("external", "外网", info.url), Option("lan", "局域网", lan)],
            allow_cancel=False,
        )
    url = lan
    if entry == "external" and not both:
        ui.warn("该项目未开启外网，已改为打开局域网链接")
    elif entry != "lan" and both:
        url = info.url
        if not tunnel_available(recover=True):
            url = lan
            if ui.styled:
                ui.warn(f"外网隧道未连接，已改为打开局域网地址：{url}")
                for line in tunnel_start().splitlines():
                    ui.note(line)
            else:
                print(f"外网隧道未连接，已改为打开局域网地址：{url}")
                print(tunnel_start())
    webbrowser.open(url)
    if ui.styled:
        ui.ok(f"已在浏览器打开 {ui.cyan(url)}")


def _format_run_results(results: list[dict], ui: UI) -> None:
    if not ui.styled:
        for result in results:
            print(
                result["task"],
                f"#{result['number']}",
                result["result"],
                result["error"],
                " ".join(result["commits"]),
            )
        return
    for result in results:
        res_name = result.get("result") or ""
        res_cn, tone = RUN_RESULT_META.get(res_name, (res_name or "未知", "dim"))
        commits = " ".join(c[:8] for c in result.get("commits", []))
        detail = (
            f"{ui.bold(result['task'])}  #{result['number']}  {ui.lamp(res_cn, tone)}"
        )
        if commits:
            detail += f"  {ui.dim(commits)}"
        if result.get("error"):
            detail += f"  {ui.red(result['error'])}"
        ui.bar(detail)


def _run_project_queue(info: Project, ui: UI) -> int:
    from .worker import run

    if not info.enabled:
        show(info, ui=ui)
        if ui.styled:
            ui.end("项目已暂停，无法立即运行。", tone="yellow")
        return 1
    with ui.spinner(f"正在扫描并执行 {info.name}（{info.id}）的待处理队列…"):
        results = run(info.id, False)
    if not results:
        if ui.styled:
            ui.note("未领取任务：队列为空或已有运行中的任务。")
            ui.end()
        else:
            print("未领取任务：队列为空或已有运行中的任务")
        return 0
    _format_run_results(results, ui)
    if ui.styled:
        ui.end()
    return int(any(r["error"] for r in results))


def _project_followup(info: Project, ui: UI, *, after_init: bool = False) -> None:
    if not ui.raw_tty:
        return
    both = info.url != (info.lan_url or "")
    options = [
        Option(
            "open", "在浏览器打开项目页面", "选择局域网或外网" if both else info.url
        ),
        Option("copy", "复制访问链接到剪贴板", info.url),
    ]
    if len(info.repos) == 1:
        options.append(
            Option(
                "previews",
                "配置或查看构建预览（微信 / Android / iOS / 静态）",
                "通过交互向导快速登记或查看预览状态",
            )
        )
    if not db.active_lan_domain() and db.lan_ip():
        options.append(
            Option(
                "domain",
                "配置局域网自有域名真证书（阿里云 / Cloudflare）",
                "自动签发 Let's Encrypt 证书，手机与微信扫码免装根证书",
            )
        )
    options.append(
        Option(
            "guide",
            "查看开发规范与工具链状态 (guide show)",
            "查看主分支规范、内部托管规范与工具链兜底",
        )
    )
    from . import agent_connect

    agent_items = agent_connect.list_agents()
    if any(item["detected"] for item in agent_items):
        unconnected = [
            item["label"]
            for item in agent_items
            if item["detected"] and not item["installed"]
        ]
        conn_hint = (
            f"检测到 {'、'.join(unconnected[:3])} 可一键接入 Skill + MCP"
            if unconnected
            else "管理本机已同步的 AI 助手插件"
        )
        options.append(
            Option(
                "connect",
                "将 BugPilot 插件同步到本机 AI 助手 (connect)",
                conn_hint,
            )
        )
    if not after_init:
        if info.enabled:
            options.append(Option("run", "立即执行该项目队列", "扫描并领取待处理 Bug"))
            options.append(Option("pause", "暂停自动修复", "暂停后续自动领取"))
        else:
            options.append(Option("resume", "重新检测并恢复自动修复", "解除暂停状态"))
        options.append(Option("log", "查看最近运行日志", "打开日志流"))
        options.append(
            Option(
                "remove",
                f"从 BugPilot 移除项目 ({info.id})",
                "清理本机登记与受管产物，不改动原 Git 仓库",
            )
        )
    options.append(Option("exit", "完成退出", "返回终端"))

    action = ui.select("下一步操作", options, allow_cancel=True)
    if action == "open":
        _open_project(info, ui)
        ui.end()
    elif action == "copy":
        ui.copy_action("项目链接", info.url)
        ui.end()
    elif action == "previews":
        _launch_preview_menu(info.id, ui)
    elif action == "domain":
        try:
            _domain_set_wizard(ui)
        except (domain.DomainError, RuntimeError, ValueError, KeyboardInterrupt) as exc:
            if str(exc):
                ui.warn(f"自有域名配置未完成：{exc}")
    elif action == "guide":
        _run_guide_cli(
            argparse.Namespace(
                guide_action="show", project=info.id, repo=None, as_json=False
            ),
            ui,
        )
    elif action == "connect":
        _run_connect_cli(
            argparse.Namespace(
                connect_action=None,
                agent=[],
                all_detected=False,
                path=None,
                as_json=False,
            ),
            ui,
        )
    elif action == "run":
        _run_project_queue(info, ui)
    elif action in ("pause", "resume"):
        updated = change(info.id, argparse.Namespace(cmd=action))
        show(updated, ui=ui)
        ui.end()
    elif action == "log":
        from .runlog import run_log

        run_log(argparse.Namespace(run=None, follow=False, pick=False), ui=ui)
    elif action == "remove":
        _remove_project_command(
            argparse.Namespace(
                project_id=info.id, project=None, yes=False, as_json=False
            ),
            ui,
        )


def _preview_hints(info: Project) -> list[str]:
    """Concise CLI registration hints for single-repo projects (open-source generic)."""
    if len(info.repos) != 1:
        return []
    from .preview import is_bugpilot_source
    from .previews import static as static_preview

    stack = info.repos[0].stack
    repo_root = Path(info.repos[0].path)
    if is_bugpilot_source(repo_root):
        return []
    wx_ready = bool(info.wechat and info.wechat.configured)
    apk_ready = bool(info.android and info.android.configured)
    ipa_ready = bool(info.ios and info.ios.configured)
    static_ready = bool(info.static_preview and info.static_preview.configured)
    hints: list[str] = []
    if stack == "uni-app" and not wx_ready:
        hints.append(
            f"如需微信小程序预览，运行：bugpilot wechat set --project {info.id}（交互向导）"
        )
    if stack in {"uni-app", "android", "flutter"} and not apk_ready:
        hints.append(
            f"如需 Android 安装包预览，运行：bugpilot android set --project {info.id}（交互向导）"
        )
    has_ios_dir = (repo_root / "ios").is_dir()
    if (stack == "swift" or (stack == "flutter" and has_ios_dir)) and not ipa_ready:
        hints.append(
            f"如需 iOS 安装包预览，运行：bugpilot ios set --project {info.id}（交互向导）"
        )
    if not static_ready and static_preview.detect_recipe(repo_root) is not None:
        hints.append(
            f"如需网页静态预览，运行：bugpilot static-preview set --project {info.id}（交互向导）"
        )
    if not hints and not (wx_ready or apk_ready or ipa_ready or static_ready):
        hints.append(
            "如需配置构建预览，直接运行 bugpilot 在菜单中选择「构建预览」，或运行 bugpilot wechat set / bugpilot android set / bugpilot ios set / bugpilot static-preview set。"
        )
    return hints


def _emit_preview_hints(info: Project, ui: UI) -> None:
    for line in _preview_hints(info):
        if ui.styled and ui.raw_tty:
            ui.note(line)
        else:
            print(line)


def _admin_hint() -> str:
    if db.admin_initialized():
        return "请在本机终端运行 bugpilot admin 查看管理员邀请码。"
    if db.has_admin():
        return "旧版未保留管理员码。在本机运行 bugpilot admin-code 可重新生成，确认换码后已有管理员会话将退出。"
    return "首次使用，请在本机终端运行 bugpilot admin-code 创建管理员邀请码。"


def _registration_readiness(
    info: Project, *, cached_doctor: dict | None = None
) -> dict:
    from . import guides
    from .inspect_env import registration_sdks

    # A post-registration diagnostic must not turn a committed registration into a retry.
    services_ready = pi_ready = None
    try:
        report = cached_doctor if cached_doctor is not None else _doctor_report()
        services_ready = not report["lan"]["binding_stale"] and all(
            item["healthy"] for item in report["services"].values()
        )
        pi_ready = report["agent"]["pi_ready"]
    except (
        OSError,
        ValueError,
        sqlite3.Error,
        subprocess.SubprocessError,
        agents.Unavailable,
    ):
        pass
    repositories = registration_sdks(info.repos, pid=info.id)
    guides_ready = False
    guide_repos: list[dict] = []
    try:
        g_report = guides.project_guides_report(info.id)
        guide_repos = [
            {
                "name": item["name"],
                "ready": item["ready"],
                "effective_source": item["effective_source"],
                "baseline_files": item["baseline_files"],
                "uncommitted_files": item["uncommitted_files"],
            }
            for item in g_report["repositories"]
        ]
        guides_ready = bool(guide_repos) and all(item["ready"] for item in guide_repos)
    except (OSError, ValueError, sqlite3.Error):
        pass
    return {
        "services_ready": services_ready,
        "pi_ready": pi_ready,
        "all_sdks_ready": all(repo["sdks_ready"] for repo in repositories),
        "guides_ready": guides_ready,
        "guide_repositories": guide_repos,
        "repositories": repositories,
    }


def _show_registration(info: Project, ui: UI, readiness: dict) -> None:
    show(info, qr=True, ui=ui)
    ui.write("接入检查")
    for label, ready in (
        ("本机 API 与 HTTPS", readiness["services_ready"]),
        ("管理员码", db.admin_initialized()),
        ("Pi 当前模型授权", readiness["pi_ready"]),
    ):
        ui.write(f"  {label}：{'就绪' if ready else '待核对（运行 bugpilot doctor）'}")
    for repo in readiness["repositories"]:
        detail = "、".join(repo["pending_stacks"]) or "扫描不完整或未识别"
        if not repo["baseline_matches_head"]:
            detail += "，当前检出与登记基线未确认一致"
        state = (
            "就绪"
            if repo["sdks_ready"]
            else f"待核对（{detail}，在仓库运行 bugpilot inspect）"
        )
        ui.write(f"  {repo['name']} SDK：{state}")
    if readiness.get("guides_ready"):
        ui.write("  开发规范：就绪")
    else:
        ui.write(
            f"  开发规范：未配置（可选，运行 bugpilot guide show --project {info.id} 查看或由编程助手生成）"
        )
    ui.write(
        f"  修复：{'启用' if info.enabled else '暂停或受阻'} · 确认后本地合入：{'开启' if info.auto_merge else '关闭'}"
    )
    if not readiness["all_sdks_ready"]:
        ui.write("  SDK 尚未全部确认，修复时可能无法完成验证。")
    _emit_preview_hints(info, ui)


def _execute_sdk_install_action(
    manager: str, action: dict[str, object], ui: UI
) -> bool:
    """Execute one validated version-manager SDK install action after explicit user consent."""
    from . import detect, host

    tool = str(action.get("tool") or "")
    version = str(action.get("version") or "")
    raw_argv = action.get("argv")
    if not tool or not version or not isinstance(raw_argv, list) or not raw_argv:
        return False
    home = Path.home().resolve()
    vm_path = os.pathsep.join(
        [*host.version_manager_bins(home), os.environ.get("PATH", "")]
    )
    env = {
        **os.environ,
        "PATH": vm_path,
        "N_PREFIX": os.environ.get("N_PREFIX") or str(home / ".n"),
    }
    if manager == "sdkman":
        init_sh = detect._contained(
            home / ".sdkman/bin/sdkman-init.sh", home / ".sdkman"
        )
        if not init_sh or not init_sh.is_file():
            ui.warn("未找到可信的 ~/.sdkman/bin/sdkman-init.sh，跳过自动安装。")
            return False
        argv = [
            "/bin/bash",
            "-c",
            'source "$1" && sdk install "$2" "$3"',
            "_",
            str(init_sh),
            tool,
            version,
        ]
    elif manager == "gvm":
        init_sh = detect._contained(home / ".gvm/scripts/gvm", home / ".gvm")
        if not init_sh or not init_sh.is_file():
            ui.warn("未找到可信的 ~/.gvm/scripts/gvm，跳过自动安装。")
            return False
        argv = [
            "/bin/bash",
            "-c",
            'source "$1" && gvm install "$2" -B',
            "_",
            str(init_sh),
            f"go{version}",
        ]
    elif manager == "nvm":
        init_sh = detect._contained(home / ".nvm/nvm.sh", home / ".nvm")
        if not init_sh or not init_sh.is_file():
            ui.warn("未找到可信的 ~/.nvm/nvm.sh，跳过自动安装。")
            return False
        argv = [
            "/bin/bash",
            "-c",
            'source "$1" && nvm install "$2"',
            "_",
            str(init_sh),
            version,
        ]
    else:
        argv = [str(part) for part in raw_argv]

    with ui.spinner(f"正在通过 {manager} 安装 {tool} {version}…"):
        try:
            proc = subprocess.run(
                argv,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            ui.warn(f"安装 {tool} {version} 失败：{exc}")
            return False
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").strip().splitlines()[-6:])
        ui.warn(f"{manager} 安装 {tool} {version} 未成功（exit {proc.returncode}）")
        if tail:
            for line in tail.splitlines():
                ui.note(line)
        return False
    ui.ok(f"已安装 {tool} {version}")
    return True


def _run_sandbox_verify_loop(
    pid: str,
    initial_cmd: str,
    ui: UI,
    *,
    repo_selector: str | None = None,
) -> tuple[str, bool]:
    """Return the command to keep and whether it actually passed in the sandbox."""
    from . import guides

    cmd = initial_cmd.strip()
    while cmd:
        with ui.spinner(f"正在隔离沙箱中实测自动化验证并预热依赖缓存：{cmd}"):
            try:
                res = guides.verify_in_sandbox(
                    pid, cmd, repo_selector=repo_selector, timeout=300
                )
            except ValueError as exc:
                ui.warn(f"无法执行沙箱预演：{exc}")
                return cmd, False
        if res["ok"]:
            ui.ok(
                f"隔离沙箱自动化测试通过（{res['duration_seconds']}s），包缓存已预热就绪"
            )
            return cmd, True

        reason = (
            "执行超时"
            if res["timed_out"]
            else f"退出码 {res['exit_code']}（{res['duration_seconds']}s）"
        )
        ui.warn(f"沙箱验证未通过：{reason}")
        out_lines = str(res.get("output") or "").strip().splitlines()
        for line in out_lines[-10:]:
            ui.note(line)
        next_act = ui.select(
            "沙箱验证未通过，如何继续？",
            [
                Option(
                    "edit",
                    "修改自动化验证命令并重试",
                    "如存在历史 lint 警告可改为仅运行单元测试或编译检查",
                ),
                Option(
                    "continue",
                    "保留配置并继续下一步（不阻塞项目接入）",
                    "稍后可随时用 bugpilot guide verify 调整",
                ),
            ],
            default=1,
            allow_cancel=True,
        )
        if next_act != "edit":
            return cmd, False
        cmd = ui.text_input("请输入新的单次非交互验证命令", allow_cancel=True) or ""
    return initial_cmd, False


def _installed_versions_for_ecosystem(eco: str, repo_root: Path) -> list[str]:
    """Return deduplicated trusted installed version strings for an ecosystem."""
    from . import detect

    plan = detect._Plan(repo_root)
    if eco == "node":
        prefix = Path(os.environ.get("N_PREFIX") or plan.home / ".n")
        raw = [
            f"{v[0]}.{v[1]}.{v[2]}"
            for v, exe, scope in detect.installed_nodes(prefer=prefix)
            if not (scope.is_relative_to(repo_root) or repo_root.is_relative_to(scope))
            and plan.tool(exe, scope)
        ]
    elif eco == "python":
        raw = [
            f"{v[0]}.{v[1]}.{v[2]}"
            for v, _, _ in detect.installed_pythons(plan, [lambda v: v[0] == 3])
        ]
    elif eco == "go":
        raw = [f"{v[0]}.{v[1]}.{v[2]}" for v, _, _ in detect.installed_go(plan)]
    elif eco == "flutter":
        raw = [
            f"{v[0]}.{v[1]}.{v[2]}" for v, _, _ in detect.installed_flutter(plan, [])
        ]
    else:
        raw = []
    return list(dict.fromkeys(raw))


def _prompt_fallback_toolchains(
    repo_root: Path,
    candidates: dict[str, str],
    ui: UI,
) -> dict[str, str]:
    """Ask user to confirm, pick another installed version, or skip fallback locking."""
    chosen: dict[str, str] = {}
    for eco, matched_ver in candidates.items():
        installed = _installed_versions_for_ecosystem(eco, repo_root)
        if matched_ver and matched_ver not in installed:
            installed.insert(0, matched_ver)
        opts = [
            Option(
                "__none__",
                f"暂不锁定 {eco} 兜底版本（推荐，修复时自动匹配）",
                "避免误将老项目锁定到不兼容版本；随时可用 bugpilot guide set --toolchain 补设",
            )
        ]
        for ver in installed[:8]:
            hint = (
                "当前自动匹配版本" if ver == matched_ver else "本机已安装的受信任版本"
            )
            opts.append(Option(ver, f"锁定 {eco}={ver}", hint))
        picked = ui.select(
            f"仓库未声明 {eco} 版本文件，是否为沙箱锁定兜底版本？（不修改业务仓库）",
            opts,
            default=0,
            allow_cancel=True,
        )
        if picked and picked != "__none__":
            chosen[eco] = picked
    return chosen


def _init_step_preflight(
    cwd: Path, ui: UI, branch: str | None
) -> tuple[dict, dict[str, str], dict | None]:
    """Step 1/5 of guided `init`: validate Git repo, check services, admin code, Pi & SDKs."""
    from .inspect_env import inspect_project

    ui.step(1, 5, "环境与项目工具链体检")
    report = inspect_project(cwd, branch=branch)
    git_info = report.get("git") or {}
    git_blockers = list(git_info.get("blockers") or [])
    if git_blockers:
        for reason in git_blockers:
            ui.warn(reason)
        if not git_info.get("has_commits"):
            ui.note(
                "请先在仓库执行首次提交（git add . && git commit -m 'init'）后重试。"
            )
        elif git_info.get("reserved_branch_conflict"):
            ui.note("请先重命名与 bugpilot/ 冲突的本地分支后再运行 bugpilot init。")
        raise ValueError("；".join(git_blockers))

    if not db.admin_initialized() and not db.has_admin():
        if ui.confirm(
            "本机尚未创建管理员登录邀请码，是否现在一键生成并复制？", default=True
        ):
            new_code = db.admin_code(rotate=False)
            ui.ok(f"已创建管理员邀请码：{ui.bold(new_code)}")
            ui.copy_action("管理员邀请码", new_code)
            ui.note("请妥善保管；后续随时可在本机终端运行 bugpilot admin 查看。")

    doc: dict | None = None
    agent_err = ""
    try:
        doc = _doctor_report()
        svc_ok = not doc["lan"]["binding_stale"] and all(
            item["healthy"] for item in doc["services"].values()
        )
        pi_ok = bool(doc["agent"]["pi_ready"])
        active_model = str(doc["agent"]["active"] or "")
        agent_err = str(doc["agent"].get("error") or "")
    except Exception:
        svc_ok, pi_ok, active_model = None, None, ""

    if svc_ok is False and (db.home() / ".installed-by-bugpilot").is_file():
        ui.kv("后台服务", ui.yellow("未运行或待恢复"), status="warn", label_width=12)
        if ui.confirm("是否现在启动 BugPilot 本机后台服务？", default=True):
            if service_command("start") == 0:
                svc_ok = True
                doc = None
                ui.ok("BugPilot 后台服务已启动")
    elif svc_ok:
        ui.kv(
            "后台服务", ui.green("本机 API 与 HTTPS 正常"), status="ok", label_width=12
        )

    if pi_ok:
        ui.kv(
            "Pi 模型",
            ui.green(f"已就绪（{active_model}）"),
            status="ok",
            label_width=12,
        )
    elif pi_ok is False:
        if "未找到 Pi" in agent_err:
            pi_msg = (
                "未检测到 Pi（请先安装：npm install -g @earendil-works/pi-coding-agent，"
                "然后运行 pi auth login 与 bugpilot agents refresh）"
            )
        else:
            pi_msg = "待登录或待选模型（接入后运行 pi auth login 与 bugpilot agents refresh）"
        ui.kv(
            "Pi 模型",
            ui.yellow(pi_msg),
            status="warn",
            label_width=12,
        )

    stacks = report.get("stacks") or []
    if not stacks:
        ui.kv("识别技术栈", ui.dim("通用 Git 仓库"), label_width=12)
    for item in stacks:
        loc = "" if item["subdir"] == "." else f" ({item['subdir']})"
        if item["sdk_ready"]:
            ver_disp = item["matched_version"] or item["required_spec"]
            ui.kv(
                f"栈 {item['stack']}{loc}",
                ui.green(f"已就绪（{ver_disp}）"),
                status="ok",
                label_width=12,
            )
        else:
            mgr = item["recommended_manager"]
            mgr_hint = "已安装" if item["manager_installed"] else "未安装"
            ui.kv(
                f"栈 {item['stack']}{loc}",
                ui.yellow(
                    f"缺少匹配 SDK（声明 {item['required_spec']} · {mgr} {mgr_hint}）"
                ),
                status="warn",
                label_width=12,
            )
        for note in item.get("notes") or []:
            ui.note(note)

    installable = [
        (str(item["recommended_manager"]), act, str(item["install_sdk_cmd"]))
        for item in stacks
        if not item["sdk_ready"]
        and item["manager_installed"]
        and item.get("install_actions")
        for act in item["install_actions"]
    ]
    if installable:
        cmds_preview = " && ".join(
            dict.fromkeys(cmd for _, _, cmd in installable if cmd)
        )
        ui.note(f"可自动补齐命令：{cmds_preview}")
        if ui.confirm(
            "检测到缺少上述版本 SDK，是否现在调用本机版本管理器下载补齐？",
            default=True,
        ):
            installed_any = False
            for mgr, act, _ in installable:
                if _execute_sdk_install_action(mgr, act, ui):
                    installed_any = True
            if installed_any:
                report = inspect_project(cwd, branch=branch)
                stacks = report.get("stacks") or []

    existing_tc = dict((report.get("guides") or {}).get("toolchains") or {})
    pending_fallbacks: dict[str, str] = {}
    for item in stacks:
        eco = str(item.get("ecosystem") or "")
        matched_ver = str(item.get("matched_version") or "")
        if (
            eco in ("node", "python", "go", "flutter")
            and not item.get("version_sources")
            and matched_ver
            and eco not in existing_tc
            and eco not in pending_fallbacks
        ):
            pending_fallbacks[eco] = matched_ver

    return report, pending_fallbacks, doc


def _init_step_guides_and_verify(
    info: Project, root: Path, report: dict, ui: UI
) -> bool:
    """Step 3/5 of guided `init`: auto-detect validation command, verify in sandbox & save guide."""
    from . import guides, inspect_env

    ui.step(3, 5, "自动化测试配置与隔离沙箱验证")
    if not info.enabled or info.blockers:
        ui.warn("当前仓库存在阻塞项（如尚无初始提交），已跳过自动化测试预演。")
        return False

    g_items = guides.project_guides_report(info.id)["repositories"]
    g_by_name = {str(item.get("name") or ""): item for item in g_items}
    multi = len(info.repos) > 1
    any_verified = False

    for repo_entry in info.repos:
        repo_path = Path(repo_entry.path)
        repo_sel = repo_entry.name if multi else None
        repo_tag = f"（仓库 {repo_entry.name}）" if multi else ""
        if multi:
            ui.section(f"仓库 {repo_entry.name}", shorten_path(repo_path))
            try:
                repo_report = inspect_env.inspect_project(
                    repo_path, branch=repo_entry.branch
                )
                stacks = repo_report.get("stacks") or []
            except ValueError:
                stacks = []
        else:
            stacks = report.get("stacks") or []

        g_info = g_by_name.get(repo_entry.name) or (
            g_items[0] if g_items and not multi else {}
        )
        eff_src = str(g_info.get("effective_source") or "none")
        stack_names = {str(item.get("stack") or "") for item in stacks}
        cmd_candidates = guides.detect_validation_commands(repo_path, stacks)

        if eff_src == "repository":
            files_txt = "、".join(g_info.get("baseline_files") or [])
            ui.ok(
                f"主分支已自带开发规范{repo_tag}（{files_txt}），Agent 修复时将直接遵循"
            )
            if cmd_candidates:
                top_cmd = cmd_candidates[0][0]
                if ui.confirm(
                    f"是否在隔离沙箱中预演一次自动化测试{repo_tag}（{top_cmd}）并预热缓存？",
                    default=False,
                ):
                    _, ok_now = _run_sandbox_verify_loop(
                        info.id, top_cmd, ui, repo_selector=repo_sel
                    )
                    any_verified = any_verified or ok_now
            continue

        if eff_src == "managed":
            ui.ok(f"已配置 BugPilot 内部托管开发规范{repo_tag}")
            if cmd_candidates:
                top_cmd = cmd_candidates[0][0]
                if ui.confirm(
                    f"是否重新在隔离沙箱中实测一次自动化测试{repo_tag}（{top_cmd}）？",
                    default=False,
                ):
                    _, ok_now = _run_sandbox_verify_loop(
                        info.id, top_cmd, ui, repo_selector=repo_sel
                    )
                    any_verified = any_verified or ok_now
            continue

        chosen_cmd = ""
        if cmd_candidates:
            cmd_opts = [Option(c, c, h) for c, h in cmd_candidates] + [
                Option(
                    "__manual__",
                    "自定义输入单次自动化验证命令",
                    "例如 npm ci && npm test（须为非监听命令）",
                ),
                Option(
                    "__skip__",
                    "暂不指定固定测试命令",
                    "仅生成基础托管规范，由 Agent 自行探测命令",
                ),
            ]
            picked_cmd = ui.select(
                f"确认项目{repo_tag}的自动化测试/检查命令（Agent 每次修复后自动执行）",
                cmd_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_cmd == "__manual__":
                raw_cmd = ui.text_input("请输入单次非交互验证命令（留空跳过）：") or ""
                chosen_cmd = raw_cmd.strip()
            elif picked_cmd and picked_cmd != "__skip__":
                chosen_cmd = picked_cmd
        elif stack_names == {"static-html"}:
            ui.note(
                f"纯静态 HTML 项目{repo_tag}无需配置单元测试命令，将直接生成精简托管开发规范。"
            )
        else:
            if ui.confirm(
                f"未自动识别到{repo_tag}测试脚本，是否手动指定一条自动化验证命令？",
                default=False,
            ):
                chosen_cmd = (ui.text_input("请输入单次非交互验证命令：") or "").strip()

        final_cmd = chosen_cmd
        if chosen_cmd:
            if ui.confirm(
                f"现在在隔离沙箱中实测运行一次{repo_tag}验证命令并预热依赖缓存？（推荐）",
                default=True,
            ):
                final_cmd, ok_now = _run_sandbox_verify_loop(
                    info.id, chosen_cmd, ui, repo_selector=repo_sel
                )
                any_verified = any_verified or ok_now

        draft = guides.generate_default_guide(repo_path, stacks, final_cmd)
        guides.save_repo_guide(info.id, repo_selector=repo_sel, content=draft)
        ui.ok(f"已自动生成并保存{repo_tag}内部托管开发规范（业务仓库保持只读）")
    return any_verified


def _static_preview_set_wizard(
    pid: str,
    root: Path,
    ui: UI,
    *,
    embedded_in_init: bool = False,
) -> dict:
    """Interactive wizard for registering Web static preview (direct HTML / script / Node)."""
    from .previews import static as static_preview

    detected = static_preview.detect_recipe(root)
    unsupported_node_lock = bool(
        detected
        and detected["mode"] == "node"
        and not detected.get("node_lock_supported", True)
    )
    if detected:
        summary_parts = [detected["label"]]
        if detected["dir"] != ".":
            summary_parts.append(f"目录 {detected['dir']}")
        if detected["mode"] == "node":
            summary_parts.append(f"npm run {detected['script']} → {detected['dist']}")
        elif detected["mode"] == "script":
            summary_parts.append(f"./{detected['script']} → {detected['dist']}")
        else:
            summary_parts.append(f"直出目录 {detected['dist']}")
        ui.ok("自动识别到网页静态预览配方：" + " · ".join(summary_parts))
        if unsupported_node_lock:
            lock_label = (
                "未检测到 package-lock.json"
                if detected.get("lock") == "none"
                else f"检测到 {detected.get('lock')} 锁文件"
            )
            ui.warn(
                f"{lock_label}：静态预览 Node 构建模式目前仅支持 npm package-lock.json；"
                "可改选「自定义（如本地打包脚本 script 模式）」或按 Esc 暂跳过。"
            )
    else:
        ui.note("未自动识别到标准静态网页入口，可手动选择构建模式与产物目录。")

    use_detected = False
    if detected:
        choice = ui.select(
            "确认网页静态预览构建方式",
            [
                Option(
                    "recommended",
                    f"使用推荐配方（{detected['label']}）",
                    f"模式 {detected['mode']} · 目录 {detected['dir']} · 产物 {detected['dist']}",
                ),
                Option(
                    "custom",
                    "自定义构建模式、脚本或产物目录",
                    "适合非标准目录、pnpm/yarn 自定义打包脚本等",
                ),
            ],
            default=1 if unsupported_node_lock else 0,
            allow_cancel=True,
        )
        if choice is None:
            raise _WizardSkipped()
        use_detected = choice == "recommended"

    if use_detected and detected:
        chosen_mode = detected["mode"]
        chosen_dir = detected["dir"]
        chosen_script = detected["script"]
        chosen_dist = detected["dist"]
        chosen_spa = bool(detected["spa"])
    else:
        mode_default = (
            {"direct": 0, "script": 1, "node": 2}.get(detected["mode"], 0)
            if detected
            else 0
        )
        chosen_mode = ui.select(
            "选择网页静态预览构建模式",
            [
                Option(
                    "direct",
                    "纯静态直出（免构建）",
                    "直接托管含 index.html 的静态目录，无需 Node 或打包脚本",
                ),
                Option(
                    "script",
                    "本地打包脚本（如 build.sh）",
                    "断网沙箱内执行仓内打包脚本并托管输出目录",
                ),
                Option(
                    "node",
                    "Node.js 前端构建（Vue / React / Vite / Astro 等）",
                    "按 package-lock.json 隔离安装依赖并执行 npm run <script>",
                ),
            ],
            default=mode_default,
            allow_cancel=True,
        )
        if chosen_mode is None:
            raise _WizardSkipped()
        default_dir = detected["dir"] if detected else "."
        chosen_dir = ui.text_input(
            "前端工程相对仓库根目录路径",
            default=default_dir,
            placeholder=". 或 web",
            allow_cancel=True,
        )
        if chosen_dir is None:
            raise _WizardSkipped()
        chosen_dir = chosen_dir.strip() or "."
        if chosen_mode == "direct":
            chosen_script = ""
            default_dist = (
                detected["dist"] if detected and detected["mode"] == "direct" else "."
            )
            chosen_dist = ui.text_input(
                "要托管的静态目录（相对工程目录）",
                default=default_dist,
                placeholder=". 或 public",
                allow_cancel=True,
            )
            if chosen_dist is None:
                raise _WizardSkipped()
            chosen_dist = chosen_dist.strip() or "."
            chosen_spa = False
        elif chosen_mode == "script":
            default_script = (
                detected["script"]
                if detected and detected["mode"] == "script"
                else "build.sh"
            )
            chosen_script = ui.text_input(
                "仓内打包脚本路径（相对工程目录）",
                default=default_script,
                placeholder="build.sh",
                allow_cancel=True,
            )
            if chosen_script is None:
                raise _WizardSkipped()
            default_dist = (
                detected["dist"]
                if detected and detected["mode"] == "script"
                else "dist"
            )
            chosen_dist = ui.text_input(
                "打包输出产物目录（相对工程目录，须含 index.html）",
                default=default_dist,
                placeholder="dist/sites 或 dist",
                allow_cancel=True,
            )
            if chosen_dist is None:
                raise _WizardSkipped()
            chosen_spa = ui.confirm(
                "这是单页应用（SPA，找不到路径时回退到 index.html）吗？",
                default=False,
            )
        else:
            default_script = (
                detected["script"]
                if detected and detected["mode"] == "node"
                else "build"
            )
            chosen_script = ui.text_input(
                "package.json 中的构建脚本名",
                default=default_script,
                placeholder="build",
                allow_cancel=True,
            )
            if chosen_script is None:
                raise _WizardSkipped()
            default_dist = (
                detected["dist"] if detected and detected["mode"] == "node" else "dist"
            )
            chosen_dist = ui.text_input(
                "构建产物输出目录（相对工程目录，须含 index.html）",
                default=default_dist,
                placeholder="dist 或 build 或 out",
                allow_cancel=True,
            )
            if chosen_dist is None:
                raise _WizardSkipped()
            chosen_spa = ui.confirm(
                "这是单页应用（SPA，前端路由回退到 index.html）吗？",
                default=bool(detected["spa"]) if detected else True,
            )

    has_lan = bool(db.lan_ip())
    access_opts = [
        Option(
            "lan",
            "局域网 HTTPS（推荐，支持本机和手机扫码复测）",
            f"https://{db.lan_ip()}:<随机端口> · 复用 BugPilot 局域网证书，项目成员可见"
            if has_lan
            else "当前未检测到局域网 IPv4，可改选仅本机回环",
            disabled=not has_lan,
        ),
        Option(
            "loopback",
            "仅本机回环（127.0.0.1 HTTP）",
            "仅限当前这台 Mac 的管理员本机打开，不向局域网暴露",
        ),
    ]
    chosen_access = ui.select(
        "选择网页预览访问范围",
        access_opts,
        default=0 if has_lan else 1,
        allow_cancel=True,
    )
    if chosen_access is None:
        raise _WizardSkipped()

    auto_preview = False
    if not embedded_in_init:
        auto_preview = ui.confirm(
            "修复完成后自动构建并启动网页预览？（推荐）",
            default=True,
        )

    watch: list[str] | None = None
    if chosen_dir != ".":
        if ui.confirm(
            f"仅当修复改动命中 {chosen_dir}/ 目录时才自动触发网页预览？（推荐，避免后端改动触发前端重建）",
            default=True,
        ):
            watch = [chosen_dir]

    result = static_preview.configure(
        "set",
        pid,
        mode=chosen_mode,
        project_dir=chosen_dir,
        script=chosen_script,
        dist=chosen_dist,
        install_network="https" if chosen_mode == "node" else "none",
        build_network="none",
        access=chosen_access,
        spa=chosen_spa,
        csp_mode="standard",
        watch=watch,
        enable=True,
        auto_preview=auto_preview if not embedded_in_init else False,
    )
    ui.ok(
        f"已登记并启用网页静态预览（{chosen_mode} · 产物 {chosen_dist} · "
        f"{'局域网 HTTPS' if chosen_access == 'lan' else '仅本机 127.0.0.1'}）"
    )
    return result


def _init_step_previews(info: Project, root: Path, report: dict, ui: UI) -> list[str]:
    """Step 4/5 of guided `init`: proactively guide binding matched preview platforms."""
    from .preview import is_bugpilot_source
    from .previews import android, ios, static as static_preview, wechat
    from .previews.shared import PreviewError

    ui.step(4, 5, "多端构建预览绑定")
    if len(info.repos) != 1:
        ui.note("多仓库项目仅产生本地修复分支，不支持单仓客户端构建预览。")
        return []
    if is_bugpilot_source(root):
        ui.ok(
            "检测到 BugPilot 自身仓库：已内置自动局域网 HTTPS 隔离预览，无需额外登记。"
        )
        return []

    candidates: list[str] = list(
        (report.get("recommendations") or {}).get("preview_candidates") or []
    )
    if not candidates:
        ui.note(
            "当前工程未检测到移动端、小程序或静态网页构建清单；后续如需配置可运行 bugpilot android/ios/wechat/static-preview set。"
        )
        return []

    apk_tools_ok = True
    try:
        android.tools()
    except PreviewError:
        apk_tools_ok = False
    xcode_ok = Path("/usr/bin/xcodebuild").is_file()
    static_info = static_preview.configure("show", info.id)

    platform_opts: list[Option] = []
    defaults: list[str] = []
    for plat in candidates:
        if plat == "wechat":
            configured = bool(info.wechat and info.wechat.configured)
            platform_opts.append(
                Option(
                    "wechat",
                    "微信小程序预览"
                    + ("（已登记，勾选可重新配置）" if configured else ""),
                    "修复后自动编译并生成微信真机开发版预览二维码",
                )
            )
            if not configured:
                defaults.append("wechat")
        elif plat == "android":
            configured = bool(info.android and info.android.configured)
            hint = (
                "已登记，勾选可修改配置"
                if configured
                else "自动识别包名、本机签名与构建配方，手机扫码下载安装"
                if apk_tools_ok
                else "本机暂缺 Android SDK build-tools 或 JDK，可先跳过或仅登记包名"
            )
            platform_opts.append(Option("android", "Android 安装包预览（APK）", hint))
            if not configured and apk_tools_ok:
                defaults.append("android")
        elif plat == "ios":
            configured = bool(info.ios and info.ios.configured)
            detected_bids = _detect_ios_bundle_ids(root, "")
            first_bid = detected_bids[0][0] if detected_bids else ""
            has_local_profile = bool(
                xcode_ok and ios.discover_signing_candidates(first_bid)
            )
            hint = (
                "已登记，勾选可修改配置"
                if configured
                else "已检测到本机 Apple 签名证书，支持 iPhone Safari 扫码无线安装"
                if has_local_profile
                else "自动识别 Bundle ID 与构建配方（需本机有效开发证书或手动提供指纹）"
                if xcode_ok
                else "本机未检测到完整 Xcode，可先跳过"
            )
            platform_opts.append(Option("ios", "iOS 安装包预览（IPA）", hint))
            if not configured and xcode_ok:
                defaults.append("ios")
        elif plat == "static":
            configured = bool(static_info.get("configured"))
            detected_static = static_preview.detect_recipe(root)
            static_lock_ok = not (
                detected_static
                and detected_static.get("mode") == "node"
                and not detected_static.get("node_lock_supported", True)
            )
            if static_info.get("enabled"):
                static_hint = f"已启用（{static_info.get('mode') or 'node'} → {static_info.get('dist') or 'dist'}，勾选可重新配置）"
            elif detected_static and not static_lock_ok:
                lock_name = detected_static.get("lock") or "非 npm"
                static_hint = (
                    f"检测到 {detected_static['label']}（{lock_name}）："
                    "Node 模式暂需 package-lock.json，如需自定义打包脚本可勾选配置"
                )
            elif detected_static:
                static_hint = f"检测到 {detected_static['label']}（产物 {detected_static['dist']}），支持本机或局域网手机扫码预览"
            else:
                static_hint = (
                    "支持纯静态 HTML、build.sh、Vue / React / Vite 等隔离构建预览"
                )
            platform_opts.append(
                Option(
                    "static",
                    "网页编译预览（静态页 / Vue / React / Vite 等）"
                    + ("（已登记）" if configured else ""),
                    static_hint,
                )
            )
            if not configured and static_lock_ok:
                defaults.append("static")

    stack_label = info.repos[0].stack or "当前"
    ui.note(
        f"检测到 {stack_label} 工程支持以下预览端；现在绑定后，Agent 修完 Bug 即可自动出包/出码复测。"
    )
    picked = ui.multiselect(
        "选择现在要配置绑定的预览端（空格勾选/取消，回车确认）",
        platform_opts,
        defaults=defaults,
        allow_cancel=True,
    )
    if not picked:
        ui.note(
            "已跳过构建预览绑定；后续随时可重新运行 bugpilot init 或对应 set 向导补齐。"
        )
        return []

    configured_now: list[str] = []
    for plat in picked:
        try:
            if plat == "wechat":
                tool_st = wechat.tool_status()
                if not tool_st.ok and not wechat.placeholder():
                    if ui.confirm(
                        "尚未安装受管微信出码工具 miniprogram-ci，是否现在自动安装？",
                        default=True,
                    ):
                        with ui.spinner("正在受管沙箱内安装 miniprogram-ci…"):
                            wechat.setup()
                        ui.ok("miniprogram-ci 已安装就绪")
                wx_args = argparse.Namespace(
                    cmd="wechat",
                    wechat="set",
                    project=info.id,
                    test_script="",
                    test_dist="dist/build/mp-weixin",
                    test_appid="",
                    test_key=None,
                    prod_script="",
                    prod_dist="dist/build/mp-weixin",
                    prod_appid="",
                    prod_key=None,
                    robot=wechat.DEFAULT_ROBOTS,
                    node="",
                    dir="",
                    restore=[],
                    build_network="none",
                    watch=[],
                    no_input=True,
                )
                wx_args = _wechat_set_wizard(wx_args, ui)
                wechat.run_cli(wx_args)
                configured_now.append("wechat")
            elif plat == "android":
                apk_args = argparse.Namespace(
                    cmd="android",
                    android="set",
                    project=info.id,
                    package=None,
                    cert=None,
                    cert_sha256=None,
                    build_command=None,
                    restore=None,
                    apk=None,
                    clear_build=False,
                    watch=None,
                    clear_watch=False,
                    enable=False,
                    auto_build=False,
                    enable_auto_merge=False,
                )
                apk_args = _android_set_wizard(apk_args, ui, embedded_in_init=True)
                android.run_cli(apk_args)
                configured_now.append("android")
            elif plat == "ios":
                ipa_args = argparse.Namespace(
                    cmd="ios",
                    ios="set",
                    project=info.id,
                    bundle_id=None,
                    cert=None,
                    cert_sha256=None,
                    build_command=None,
                    restore=None,
                    ipa=None,
                    clear_build=False,
                    watch=None,
                    clear_watch=False,
                    enable=False,
                    auto_build=False,
                    enable_auto_merge=False,
                )
                ipa_args = _ios_set_wizard(ipa_args, ui, embedded_in_init=True)
                ios.run_cli(ipa_args)
                configured_now.append("ios")
            elif plat == "static":
                _static_preview_set_wizard(info.id, root, ui, embedded_in_init=True)
                configured_now.append("static")
        except _WizardSkipped:
            command = "static-preview" if plat == "static" else plat
            ui.note(f"已跳过 {plat} 预览登记，后续可运行 bugpilot {command} set 补齐。")
        except (PreviewError, RuntimeError, ValueError) as exc:
            ui.warn(f"{plat} 预览登记未完成：{exc}")
    return configured_now


def _init_step_switches(
    pid: str,
    ui: UI,
    *,
    explicit_auto_merge: bool | None,
    has_verified_tests: bool,
    touched_previews: list[str],
) -> Project:
    """Step 5/5 of guided `init`: one-click enable preview switches, auto-build & auto-merge."""
    from .previews import android, ios, static as static_preview, wechat
    from .previews.shared import PreviewError

    ui.step(5, 5, "开启自动化闭环与访问交付")
    with db.connect() as conn:
        info = db.project(conn, projects.find(conn, pid))

    if len(info.repos) == 1:
        switch_opts: list[Option] = []
        defaults: list[str] = []

        if info.wechat and info.wechat.configured:
            wx_can_enable = not info.wechat.reasons
            if wx_can_enable and not (info.wechat.enabled and info.wechat.auto_preview):
                switch_opts.append(
                    Option(
                        "wechat_auto",
                        "微信小程序：启用预览并在修复后自动生成预览码",
                        "编译后经 miniprogram-ci 生成真机预览码"
                        if not info.wechat.placeholder
                        else "当前为离线占位二维码模式",
                    )
                )
                if "wechat" in touched_previews or info.wechat.enabled:
                    defaults.append("wechat_auto")

        if info.android and info.android.configured:
            if info.android.build_ready and not (
                info.android.enabled and info.android.auto_build
            ):
                switch_opts.append(
                    Option(
                        "android_auto",
                        "Android 安装包：启用预览并在修复后自动隔离打包 APK",
                        f"包名 {info.android.package_name} · 就绪后自动进入待复测",
                    )
                )
                if "android" in touched_previews or not info.android.enabled:
                    defaults.append("android_auto")
            elif not info.android.build_ready and not info.android.enabled:
                switch_opts.append(
                    Option(
                        "android_enable",
                        "Android 安装包：启用预览（发布复测时上传已签名 APK）",
                        f"包名 {info.android.package_name}",
                    )
                )
                defaults.append("android_enable")

        if info.ios and info.ios.configured:
            if info.ios.build_ready and not (info.ios.enabled and info.ios.auto_build):
                switch_opts.append(
                    Option(
                        "ios_auto",
                        "iOS 安装包：启用预览并在修复后自动隔离打包 IPA",
                        f"Bundle ID {info.ios.bundle_id} · 支持局域网 Safari 无线安装",
                    )
                )
                if "ios" in touched_previews or not info.ios.enabled:
                    defaults.append("ios_auto")
            elif not info.ios.build_ready and not info.ios.enabled:
                switch_opts.append(
                    Option(
                        "ios_enable",
                        "iOS 安装包：启用预览（发布复测时上传已签名 IPA）",
                        f"Bundle ID {info.ios.bundle_id}",
                    )
                )
                defaults.append("ios_enable")

        if info.static_preview and info.static_preview.configured:
            if not (info.static_preview.enabled and info.static_preview.auto_preview):
                access_desc = (
                    "局域网 HTTPS（支持手机扫码）"
                    if info.static_preview.access == "lan"
                    else "仅本机 127.0.0.1"
                )
                switch_opts.append(
                    Option(
                        "static_auto",
                        "网页静态预览：启用并在修复后自动构建预览",
                        f"模式 {info.static_preview.mode} · 产物 {info.static_preview.dist} · {access_desc}",
                    )
                )
                if "static" in touched_previews or info.static_preview.enabled:
                    defaults.append("static_auto")

        if explicit_auto_merge is None and not info.auto_merge:
            switch_opts.append(
                Option(
                    "auto_merge",
                    f"确认后自动合入：人工复测确认关闭后合入本地 {info.repos[0].branch or '主分支'}",
                    "仅针对已绑定预览/测试版本的唯一修复提交，不自动推送远端",
                )
            )
            if touched_previews or has_verified_tests:
                defaults.append("auto_merge")

        if switch_opts:
            picked = ui.multiselect(
                "确认开启以下自动化开关（空格勾选/取消，回车立即生效）",
                switch_opts,
                defaults=defaults,
                allow_cancel=True,
            )
            if picked:
                chosen = set(picked)
                try:
                    with db.connect(write=True) as conn:
                        if "wechat_auto" in chosen:
                            wechat.set_enabled(conn, pid, True, "管理员")
                            wechat.set_auto_preview(conn, pid, True, "管理员")
                        if "android_auto" in chosen:
                            android.set_enabled(conn, pid, True, "管理员")
                            android.set_auto_build(conn, pid, True, "管理员")
                        elif "android_enable" in chosen:
                            android.set_enabled(conn, pid, True, "管理员")
                        if "ios_auto" in chosen:
                            ios.set_enabled(conn, pid, True, "管理员")
                            ios.set_auto_build(conn, pid, True, "管理员")
                        elif "ios_enable" in chosen:
                            ios.set_enabled(conn, pid, True, "管理员")
                        if "static_auto" in chosen:
                            static_preview.set_enabled(conn, pid, True, "管理员")
                            static_preview.set_auto_preview(conn, pid, True, "管理员")
                        if "auto_merge" in chosen:
                            conn.execute(
                                "UPDATE projects SET auto_merge=1 WHERE id=?", (pid,)
                            )
                    ui.ok("已启用所选自动化开关")
                except PreviewError as exc:
                    ui.warn(f"部分预览开关未能启用：{exc}")

    with db.connect() as conn:
        updated_info = db.project(conn, projects.find(conn, pid))

    needs_mobile_or_lan_qr = bool(
        (updated_info.android and updated_info.android.enabled)
        or (updated_info.ios and updated_info.ios.enabled)
        or (
            updated_info.static_preview
            and updated_info.static_preview.enabled
            and updated_info.static_preview.access == "lan"
        )
    )
    if (
        ui.raw_tty
        and needs_mobile_or_lan_qr
        and not db.active_lan_domain()
        and db.lan_ip()
    ):
        ui.note(
            "可选进阶：如你拥有托管在阿里云 DNS 或 Cloudflare 的自有域名，运行 bugpilot domain set "
            "即可自动签发 Let's Encrypt 真实证书，手机与微信扫码无需安装自签根证书。"
        )
    return updated_info


def _guided_init_wizard(
    args: argparse.Namespace,
    ui: UI,
    *,
    cwd: Path,
    targets: list[tuple[Path, Path]],
    root: Path,
    extra: list[Path],
) -> None:
    """Full 5-step one-stop interactive onboarding wizard for `bugpilot init` on real TTYs."""
    from . import guides

    ui.banner("BugPilot 一站式项目接入向导", shorten_path(root))
    branch = getattr(args, "branch", None)
    report, pending_fallbacks, cached_doc = _init_step_preflight(cwd, ui, branch)

    # Step 2/5: Consent, main branch & access registration
    ui.step(2, 5, "项目登记、主分支与访问范围")
    allow_model = bool(getattr(args, "allow_model_data", False))
    allow_shared = bool(getattr(args, "allow_shared_repo", False))
    auto_merge = getattr(args, "auto_merge", None)

    with db.connect() as conn:
        row, added, shared = projects.registration_changes(conn, root, extra)
        expected = projects.registration_snapshots(conn, targets)
        if getattr(args, "expect_registration", None) not in (None, expected):
            raise ValueError("仓库或项目归属已变化，请重新体检并确认")
        current = db.cloud(conn)
        managed = bool(current and current.hostname == db.setting(conn, "site_host"))
        model = agents.config(conn).active if added and not allow_model else ""

    if shared and not allow_shared:
        for path, matches in shared.items():
            ids = "、".join(
                r["id"] + ("（已暂停）" if not r["enabled"] else "") for r in matches
            )
            ui.note(f"{path} 已关联 {ids}。可从所属主仓管理现有项目。")
        if not confirm("仍要让不同项目独立使用这些仓库？暂停状态不共享。", ui=ui):
            raise KeyboardInterrupt
        allow_shared = True

    if added and not allow_model:
        for path in added:
            ui.note(f"新增仓库：{shorten_path(path)}")
        ui.note(
            f"自动修复会把项目源码片段、规范、问题、评论和截图发送给所选模型服务商（当前：{model or '尚未配置'}）。"
        )
        if not confirm(
            "允许这些仓库用于自动修复并发送上述数据？", default=False, ui=ui
        ):
            raise KeyboardInterrupt
        allow_model = True

    git_info = report.get("git") or {}
    branches = list(git_info.get("branches") or [])
    if len(targets) > 1:
        from . import detect as detect_mod

        common_sets = [set(detect_mod._branches(r_root)) for r_root, _ in targets]
        common_set = set.intersection(*common_sets) if common_sets else set()
        branches = [b for b in branches if b in common_set]
    default_br = (
        str(git_info.get("default_main_branch") or "")
        if len(targets) == 1
        else (branches[0] if branches else "")
    )
    saved_explicit_br = str(row["main_branch"]) if row and row["main_branch"] else ""
    if branch is None and len(branches) > 1:
        br_opts = (
            [
                Option(
                    "__auto__",
                    f"自动跟随默认主分支（当前解析为 {default_br}，推荐）",
                    "按 develop → master → main 顺序自动选用",
                )
            ]
            if len(targets) == 1
            else [
                Option(
                    "__auto__",
                    "各关联仓库分别沿用自身默认主分支（推荐）",
                    "按各仓库 develop → master → main 顺序独立选用",
                )
            ]
        ) + [
            Option(
                b,
                b,
                "当前已固定为此分支"
                if b == saved_explicit_br
                else (
                    "各关联仓库统一固定为此分支"
                    if len(targets) > 1
                    else "固定为此本地分支"
                ),
            )
            for b in branches
        ]
        def_idx = (
            branches.index(saved_explicit_br) + 1
            if saved_explicit_br in branches
            else 0
        )
        picked_br = ui.select(
            "确认项目主分支（修复工作树起点与确认关闭后的合入目标）",
            br_opts,
            default=def_idx,
            allow_cancel=True,
        )
        if picked_br is None:
            raise KeyboardInterrupt
        if picked_br != "__auto__":
            branch = picked_br
    elif branch is None and default_br:
        shown_br = saved_explicit_br or default_br
        ui.kv("主分支", shown_br, status="ok", label_width=12)

    enabled = bool(row and row["access"] == "both")
    picked_access = ui.select(
        "选择本项目访问范围",
        [
            Option("lan", "仅局域网（推荐）", "同 Wi-Fi 手机或电脑通过本机 HTTPS 访问"),
            Option(
                "both",
                "局域网及外网",
                f"复用 https://{current.hostname}"
                if current
                else "通过 Cloudflare workers.dev 与邮箱验证码安全访问",
            ),
        ],
        default=1 if enabled else 0,
        allow_cancel=True,
    )
    if picked_access is None:
        raise KeyboardInterrupt
    external = picked_access == "both"
    mode = "both" if external and current else "lan"

    chosen_name = args.name
    if chosen_name is None:
        default_name = targets[0][0].name
        if row is None:
            if ui.confirm(
                f"是否为项目「{default_name}」设置简称/别名？（便于手机端与通知展示）",
                default=False,
            ):
                entered = ui.text_input(
                    "项目别名",
                    placeholder="例如：官网、小程序端（留空沿用目录名）",
                    allow_cancel=True,
                    validator=lambda v: (
                        not v or (1 <= len(v) <= 100 and v.isprintable())
                    ),
                    error_msg="项目别名须为 1 至 100 个可打印字符。",
                )
                if entered:
                    chosen_name = entered
        else:
            current_name = row["name"]
            ui.kv("项目名称", current_name, label_width=12)
            if ui.confirm("是否修改项目名称/别名？", default=False):
                entered = ui.text_input(
                    "项目别名",
                    default=current_name,
                    placeholder=f"留空恢复默认：{default_name}",
                    allow_cancel=True,
                    validator=lambda v: (
                        not v or (1 <= len(v) <= 100 and v.isprintable())
                    ),
                    error_msg="项目别名须为 1 至 100 个可打印字符。",
                )
                if entered is not None:
                    chosen_name = entered or default_name

    info = projects.register(
        cwd,
        args.repo,
        chosen_name,
        mode,
        main_branch=branch,
        auto_merge=auto_merge,
        allow_model_data=allow_model,
        allow_shared_repo=allow_shared,
        expected=expected,
    )
    if saved_explicit_br and branch is None and len(branches) > 1:
        # User explicitly switched from a pinned branch back to `__auto__`.
        with db.connect(write=True) as conn:
            latest_row = projects.find(conn, info.id)
            updated_repos = projects.apply_main_branch(
                json.loads(latest_row["repos"]), ""
            )
            conn.execute(
                "UPDATE projects SET main_branch='', repos=? WHERE id=?",
                (projects.checked_repos(updated_repos), info.id),
            )
            info = db.project(conn, projects.find(conn, info.id))

    created = False
    if external and not current:
        with db.connect() as conn:
            projects.check_sharing(
                conn, info.id, "both", projects.find(conn, info.id)["repos"]
            )
        ui.note(f"已登记 {info.id}，外网开通前仅限局域网。")
        created = setup_external(ui=ui)
        if created:
            info = projects.set_access(info.id, "both")

    ui.ok(f"项目登记就绪：{info.id} · {info.name}")
    if pending_fallbacks and info.repos:
        selected_fallbacks = _prompt_fallback_toolchains(root, pending_fallbacks, ui)
        if selected_fallbacks:
            try:
                guides.save_repo_guide(
                    info.id,
                    repo_selector=info.repos[0].name,
                    toolchain_updates=selected_fallbacks,
                )
                tc_summary = "、".join(
                    f"{k}={v}" for k, v in sorted(selected_fallbacks.items())
                )
                ui.ok(f"已锁定沙箱兜底运行时（不改动业务仓库）：{tc_summary}")
            except ValueError as exc:
                ui.note(f"工具链兜底提示：{exc}")

    # Step 3/5: Automated testing & managed development guide
    verified_tests = _init_step_guides_and_verify(info, root, report, ui)

    # Step 4/5: Tech-stack matched build preview wizards (Android / iOS / WeChat / Static)
    touched_previews = _init_step_previews(info, root, report, ui)

    # Step 5/5: Enable automation switches & render final readiness card
    info = _init_step_switches(
        info.id,
        ui,
        explicit_auto_merge=auto_merge,
        has_verified_tests=verified_tests,
        touched_previews=touched_previews,
    )
    readiness = _registration_readiness(info, cached_doctor=cached_doc)
    _show_registration(info, ui, readiness)
    if info.access == "both":
        ui.warn(
            "成员邮箱需同时加入 Cloudflare Access 白名单和本项目邀请，否则收不到验证码或无法登录。"
        )
        if created or managed:
            ui.note("若隧道未运行，请在终端执行 bugpilot site --connect 并保持连接。")
        if created and confirm(
            "现在前台连接隧道？此终端将持续运行，按 Ctrl+C 停止。", ui=ui
        ):
            from .site import connect_site

            connect_site()
            return
    ui.end(
        "项目一站式接入完成！现在即可打开后台提报 Bug 并开启自动化修复与测试。",
        tone="green",
    )
    _project_followup(info, ui, after_init=True)


def init_project(args: argparse.Namespace, ui: UI | None = None) -> None:
    ui = ui or UI(
        plain=bool(getattr(args, "plain", False)),
        no_input=bool(getattr(args, "no_input", False)),
    )
    target_arg = getattr(args, "path", None)
    cwd = (
        Path(target_arg).expanduser().resolve()
        if target_arg is not None
        else Path.cwd()
    )
    as_json = bool(getattr(args, "as_json", False))
    branch = getattr(args, "branch", None)
    auto_merge = getattr(args, "auto_merge", None)
    no_input = as_json or bool(getattr(args, "no_input", False)) or not ui.interactive
    from .detect import _git_root

    targets = [_git_root(path) for path in [cwd, *args.repo]]
    root = targets[0][0]
    extra = [r for r, _ in targets[1:]]
    if not no_input and not args.access and ui.raw_tty:
        _guided_init_wizard(args, ui, cwd=cwd, targets=targets, root=root, extra=extra)
        return

    allow_model = getattr(args, "allow_model_data", False)
    allow_shared = getattr(args, "allow_shared_repo", False)
    can_confirm = ui.can_confirm and not as_json
    with db.connect() as conn:
        row, added, shared = projects.registration_changes(conn, root, extra)
        expected = projects.registration_snapshots(conn, targets)
        if getattr(args, "expect_registration", None) not in (None, expected):
            raise ValueError("仓库或项目归属已变化，请重新体检并确认")
        current = db.cloud(conn)
        managed = current and current.hostname == db.setting(conn, "site_host")
        model = (
            agents.config(conn).active
            if can_confirm and added and not allow_model
            else ""
        )
    if shared and not allow_shared and can_confirm:
        for path, matches in shared.items():
            ids = "、".join(
                r["id"] + ("（已暂停）" if not r["enabled"] else "") for r in matches
            )
            ui.note(f"{path} 已关联 {ids}。可从所属主仓管理现有项目。")
        if not confirm("仍要让不同项目独立使用这些仓库？暂停状态不共享。", ui=ui):
            raise KeyboardInterrupt
        allow_shared = True
    if added and not allow_model and can_confirm:
        for path in added:
            ui.note(f"新增仓库：{path}")
        ui.note(
            f"自动修复会把项目源码片段、规范、问题、评论和截图发送给所选模型服务商。当前模型为 {model or '尚未配置'}，以后可由管理员更换。"
        )
        if not confirm(
            "允许这些仓库用于自动修复并发送上述数据？", default=False, ui=ui
        ):
            raise KeyboardInterrupt
        allow_model = True
    guided = not no_input and not args.access
    enabled = bool(row and row["access"] == "both")

    if not guided:
        external = False
    elif ui.raw_tty:
        ui.banner("登记项目到 BugPilot", shorten_path(root))
        ui.kv(
            "当前访问范围",
            "局域网及外网" if enabled else "仅局域网",
            label_width=14,
        )
        ui.bar()
        picked = ui.select(
            "选择本项目访问范围",
            [
                Option("lan", "仅局域网（推荐）", "同 Wi-Fi 设备通过本机 HTTPS 访问"),
                Option(
                    "both",
                    "局域网及外网",
                    f"复用 https://{current.hostname}"
                    if current
                    else "通过 Cloudflare workers.dev 与邮箱验证访问",
                ),
            ],
            default=1 if enabled else 0,
            allow_cancel=True,
        )
        if picked is None:
            raise KeyboardInterrupt
        external = picked == "both"
    else:
        print("当前访问范围：" + ("局域网及外网" if enabled else "仅局域网"))
        external = confirm("为本项目开启外网访问？", default=enabled, ui=ui)
        if external and current:
            print(f"复用已配置的外网入口：https://{current.hostname}")

    mode = ("both" if external and current else "lan") if guided else args.access
    info = projects.register(
        cwd,
        args.repo,
        args.name,
        mode,
        main_branch=branch,
        auto_merge=auto_merge,
        allow_model_data=allow_model,
        allow_shared_repo=allow_shared,
        expected=expected,
    )
    created = False
    if external and not current:
        # Validate the project before provisioning. Never hold SQLite open during prompts.
        with db.connect() as conn:
            projects.check_sharing(
                conn, info.id, "both", projects.find(conn, info.id)["repos"]
            )
        if ui.styled and ui.raw_tty:
            ui.note(f"已登记 {info.id}，外网开通前仅限局域网。")
        else:
            print(f"已登记 {info.id}，外网开通前仅限局域网。")
        created = setup_external(ui=ui)
        if created:
            info = projects.set_access(info.id, "both")

    readiness = _registration_readiness(info)
    if as_json:
        qr_link, _ = write_qr(info)
        cert_file = db.home() / "caddy/data/caddy/pki/authorities/local/root.crt"
        admin_ready = db.admin_initialized()
        payload = {
            "id": info.id,
            "name": info.name,
            "access": info.access,
            "enabled": info.enabled,
            "ok": True,
            "auto_merge": info.auto_merge,
            "main_branch": info.repos[0].branch if info.repos else "",
            "local_admin_url": f"http://127.0.0.1:{db.api_port()}/p/{info.id}",
            "lan_url": info.lan_url or info.url,
            "url": info.url,
            "qr_path": str(qr_link),
            "cert_path": str(cert_file),
            "repos": [r.model_dump() for r in info.repos],
            "blockers": info.blockers,
            "preview_hints": _preview_hints(info),
            "admin_initialized": admin_ready,
            "admin_code_hint": _admin_hint(),
            "readiness": readiness,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if not guided and ui.styled:
        ui.banner("BugPilot", f"登记项目 · {shorten_path(cwd)}")
    _show_registration(
        info, ui if not guided or ui.raw_tty else UI(plain=True), readiness
    )
    if not guided:
        if ui.styled:
            ui.end("项目登记完成", tone="green")
        return
    if info.access == "both":
        warn_msg = "成员邮箱需同时加入 Cloudflare Access 白名单和本项目邀请，否则收不到验证码或无法登录。"
        if ui.styled and ui.raw_tty:
            ui.warn(warn_msg)
            if created or managed:
                ui.note(
                    "若隧道未运行，请在终端执行 bugpilot site --connect 并保持连接。"
                )
        else:
            print(warn_msg)
            if created or managed:
                print("若隧道未运行，请在终端执行 bugpilot site --connect 并保持连接。")
        if created and confirm(
            "现在前台连接隧道？此终端将持续运行，按 Ctrl+C 停止。", ui=ui
        ):
            from .site import connect_site

            connect_site()
            return
    if ui.styled and ui.raw_tty:
        ui.end("项目登记完成", tone="green")
        _project_followup(info, ui, after_init=True)


def tunnel_running() -> bool:
    """Whether this installation's cloudflared connector runs, however it was started."""
    token = str(db.home() / "site.token")
    listing = subprocess.run(
        ["/bin/ps", "-axo", "args="], capture_output=True, text=True, check=False
    )
    return any(
        "cloudflared" in line and token in line for line in listing.stdout.splitlines()
    )


def managed_tunnel(conn: sqlite3.Connection) -> bool:
    current = db.cloud(conn)
    return current is not None and current.hostname == db.setting(conn, "site_host")


def managed_tunnel_ready(*, recover: bool) -> bool:
    from . import tunnel

    try:
        return tunnel.ready(recover=recover)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"外网隧道检查失败：{exc}", file=sys.stderr)
        return False


def tunnel_available(*, recover: bool = False) -> bool:
    with db.connect() as conn:
        managed = managed_tunnel(conn)
    return managed_tunnel_ready(recover=recover) if managed else tunnel_running()


def tunnel_start() -> str:
    return (
        "启动隧道（二选一）：\n"
        "  bugpilot site --connect                # 前台运行，保持这个终端开着\n"
        f"  {TUNNEL_START}   # 后台运行，可关掉终端"
    )


def _agents_refresh_command(ui: UI) -> int:
    try:
        models = agents.catalog(refresh=True)
        providers = list(dict.fromkeys(profile.provider for profile in models.values()))
        states = agents.readiness(providers, refresh=True)
    except agents.Unavailable as exc:
        if ui.styled:
            ui.banner("刷新 Pi 模型目录")
            ui.error(str(exc))
            ui.end()
        else:
            print(f"刷新失败：{exc}")
        return 1
    with db.connect() as conn:
        active = agents.config(conn).active
    profile = models.get(active)
    active_ready = bool(profile and states.get(profile.provider, (False, ""))[0])
    ready_count = sum(1 for is_ready, _ in states.values() if is_ready)
    summary = f"已刷新 {len(models)} 个模型，{ready_count}/{len(states)} 个服务商就绪"
    if ui.styled:
        ui.banner("已刷新 Pi 模型目录")
        ui.ok(summary)
        ui.kv("当前启用", active or "未选择")
        for provider, (is_ready, kind) in states.items():
            state = f"就绪（{kind}）" if is_ready else f"未就绪（{kind}）"
            ui.kv(f"服务商 {provider}", state)
        ui.note("已更新数据根共享快照，局域网与外网设置页将立即使用最新列表。")
        ui.end()
    else:
        print(summary)
        print("当前启用：", active or "未选择")
        for provider, (is_ready, kind) in states.items():
            print(
                f"服务商 {provider}：",
                ("就绪" if is_ready else "未就绪"),
                f"（{kind}）",
            )
        print("已更新数据根共享快照，局域网与外网设置页将立即使用最新列表。")
    if not active_ready:
        ui.write(
            "当前模型未就绪，请检查 Pi 登录和 Agents 中的模型选择，再运行 bugpilot doctor。"
        )
        return 1
    return 0


def _doctor_plain(report):
    from .previews import android, ios, wechat

    agent = report["agent"]
    print(f"BugPilot {__version__} · {db.home()}")
    print("Python：", report["python"], " · Agent：", agent["active"])
    print(f"自动扫描：每 {agent['interval_minutes']} 分钟")
    print("PATH：", os.environ.get("PATH", ""))
    if report["host"]["reason"]:
        print("宿主机：", report["host"]["reason"])
    if agent["error"]:
        print("Agent：", agent["error"])
    else:
        print(
            f"Pi {agent['pi_version']}：",
            agent["pi_script"],
            "· node：",
            agent["node_executable"],
        )
        for provider, state in agent["providers"].items():
            print(
                f"服务商 {provider}：",
                "就绪" if state["ready"] else "未就绪",
                f"（{state['detail']}）",
            )
        print("凭据由 Pi 保管，未调用模型")
    for tool, path in report["tools"].items():
        print(
            tool + "：",
            path or ("未安装（外网可选）" if tool == "cloudflared" else "缺失"),
        )
    pw = report.get("playwright") or {}
    if pw:
        print(
            "playwright：",
            "就绪（含 Chromium）"
            if pw.get("ready")
            else "未就绪（Web UI 自动化验证可选）",
        )
    print("SQLite：", report["sqlite"]["quick_check"], report["sqlite"]["journal_mode"])
    external = report["external"]
    print("Access：", "已配置" if external["configured"] else "未配置，外网拒绝访问")
    for info in report["projects"]:
        print(
            info["id"],
            info["name"],
            "；".join(info["blockers"]) or ("启用" if info["enabled"] else "暂停"),
        )
    if external["tunnel_running"] is not None:
        if external["tunnel_running"]:
            print("外网隧道：运行中")
        else:
            print("外网隧道：未连接，外网地址可能打不开")
            print(tunnel_start())
    lan = report["lan"]
    print(
        "局域网：",
        lan["url"],
        "· 根证书：",
        lan["cert_path"] if lan["cert_ready"] else "未生成",
    )
    if lan["hint"]:
        print(lan["hint"])
    if lan["binding_stale"]:
        print(
            "局域网绑定失效：",
            os.getenv("BUGPILOT_LAN_IP", ""),
            "已不在本机网卡上；联网后一分钟内自动重绑，或运行 bugpilot restart 立即重绑。",
        )
    dom_info = lan.get("domain") or {}
    dom_dns = dom_info.get("dns") if isinstance(dom_info, dict) else None
    if isinstance(dom_dns, dict) and not dom_dns.get("ok"):
        print(
            "局域网域名解析异常：", dom_dns.get("detail") or "解析与本机私网 IP 不一致"
        )
    if isinstance(dom_info, dict) and dom_info.get("last_error"):
        print("局域网域名最近错误：", dom_info["last_error"])
    print(*wechat.doctor(), sep="\n")
    print(*android.doctor(), sep="\n")
    print(*ios.doctor(), sep="\n")
    for item in report["services"].values():
        print(item["url"], "正常" if item["healthy"] else "检查失败：" + item["error"])
    return 0 if report["ok"] else 1


def _doctor_report() -> dict:
    import httpx
    import ssl
    from . import host as host_mod

    host_status = host_mod.probe_host(check_desktop=True)
    cert = db.home() / "caddy/data/caddy/pki/authorities/local/root.crt"
    with db.connect() as conn:
        config = agents.config(conn)
        quick = conn.execute("PRAGMA quick_check").fetchone()[0]
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        cloud = db.cloud(conn)
        project_rows = [
            db.project(conn, row)
            for row in conn.execute("SELECT * FROM projects ORDER BY id")
        ]

    ok = host_status.supported and quick == "ok"
    try:
        runtime = agents.resolve(config.active)
        pi_ver = agents.version()
        states = agents.readiness(
            (profile.provider for profile in agents.catalog().values()),
            refresh=True,
        )
        active_ready = bool(states.get(runtime.profile.provider, (False, ""))[0])
        ok = ok and active_ready
        agent_payload: dict[str, object] = {
            "active": config.active,
            "interval_minutes": config.interval_minutes,
            "pi_ready": active_ready,
            "pi_version": pi_ver,
            "pi_script": str(runtime.script),
            "node_executable": str(runtime.executable),
            "providers": {
                prov: {"ready": is_ready, "detail": kind}
                for prov, (is_ready, kind) in states.items()
            },
            "error": "",
        }
    except agents.Unavailable as exc:
        ok = False
        agent_payload = {
            "active": config.active,
            "interval_minutes": config.interval_minutes,
            "pi_ready": False,
            "pi_version": "",
            "pi_script": "",
            "node_executable": "",
            "providers": {},
            "error": str(exc),
        }

    tools: dict[str, str | None] = {}
    for tool in ("git", "caddy", "sandbox-exec", "fd", "cloudflared"):
        found = shutil.which(tool)
        tools[tool] = found
        if tool != "cloudflared":
            ok = ok and bool(found)

    stale = binding_stale()
    if stale:
        ok = False

    has_external = any(info.url != (info.lan_url or "") for info in project_rows)
    tunnel_up: bool | None = None
    if has_external:
        tunnel_up = tunnel_available()
        if not tunnel_up:
            ok = False

    services: dict[str, dict[str, object]] = {}
    for key, url in (
        ("api", f"http://127.0.0.1:{db.api_port()}"),
        ("lan_https", f"https://127.0.0.1:{db.lan_port()}"),
    ):
        try:
            tls = (
                ssl.create_default_context(cafile=str(cert))
                if url.startswith("https")
                else True
            )
            response = httpx.get(
                url + "/healthz", verify=tls, trust_env=False, timeout=4
            )
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            data = response.json()
            if (
                not isinstance(data, dict)
                or data.get("service") != "bugpilot"
                or data.get("version") != __version__
            ):
                raise ValueError("服务或版本不匹配")
            services[key] = {"url": url, "healthy": True, "error": ""}
        except (httpx.HTTPError, ValueError, OSError) as exc:
            ok = False
            services[key] = {"url": url, "healthy": False, "error": str(exc)}

    from . import guides

    loopback = db.lan_url().startswith("https://127.0.0.1:")
    domain_info = domain.status_summary()
    current_lan_ip = db.lan_ip()
    if (
        not loopback
        and not stale
        and current_lan_ip
        and domain_info.get("configured")
        and domain_info.get("cert_ready")
    ):
        active_host = str(
            domain_info.get("active_hostname") or domain_info.get("hostname") or ""
        ).strip()
        if active_host:
            dns_diag = domain.diagnose_dns(active_host, current_lan_ip)
            domain_info["dns"] = dns_diag
            if not dns_diag.get("ok"):
                ok = False
    return {
        "version": __version__,
        "data_home": str(db.home()),
        "python": sys.version.split()[0],
        "admin_initialized": db.admin_initialized(),
        "host": host_status.to_dict(),
        "agent": agent_payload,
        "tools": tools,
        "playwright": guides.probe_playwright(),
        "sqlite": {"quick_check": quick, "journal_mode": journal},
        "lan": {
            "url": db.lan_url(),
            "cert_path": str(cert),
            "cert_ready": cert.is_file(),
            "binding_stale": stale,
            "loopback_only": loopback,
            "hint": _LOOPBACK_HINT if loopback else "",
            "domain": domain_info,
        },
        "external": {
            "configured": bool(cloud),
            "hostname": cloud.hostname if cloud else "",
            "tunnel_running": tunnel_up,
        },
        "services": services,
        "projects": [
            {
                "id": info.id,
                "name": info.name,
                "access": info.access,
                "enabled": info.enabled,
                "auto_merge": info.auto_merge,
                "main_branch": info.repos[0].branch if info.repos else "",
                "repo_count": len(info.repos),
                "blockers": info.blockers,
            }
            for info in project_rows
        ],
        "ok": ok,
    }


def _run_inspect_command(args: argparse.Namespace, ui: UI) -> int:
    from .inspect_env import inspect_project

    report = inspect_project(getattr(args, "path", None))
    if getattr(args, "as_json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    git_info = report["git"]
    stacks = report["stacks"]
    registration = report["registration"]
    baseline = (
        registration["main_branch"] if registration else git_info["default_main_branch"]
    )
    for match in report["registrations"]:
        role = "主仓" if match["role"] == "primary" else "关联仓"
        state = "启用" if match["enabled"] else "暂停或受阻"
        ui.write(f"{match['id']} · {role} · {state} · 主仓 {match['root']}")
    if report["registrations"] and not registration:
        ui.write("目录关联多个项目，请用 --project 指定编号。")
    if not ui.styled:
        print(f"项目：{report['name']} · {report['scan_root']}")
        if git_info["is_repo"]:
            print(
                f"Git：主分支 {baseline or '无'}"
                + (
                    f" · 已登记 {git_info['registered_project_id']}"
                    if git_info["registered_project_id"]
                    else ""
                )
            )
        else:
            print("Git：尚未初始化 Git 仓库")
        for msg in git_info["blockers"]:
            print(f"Git 提示：{msg}")
        if not stacks:
            print("技术栈：未检测到语言清单，无法确认 SDK 是否就绪")
        for item in stacks:
            loc = "" if item["subdir"] == "." else f" ({item['subdir']})"
            state = (
                f"已就绪 ({item['matched_version']})"
                if item["sdk_ready"]
                else "缺失对应版本 SDK"
            )
            mgr_state = "已安装" if item["manager_installed"] else "未安装"
            print(
                f"技术栈：{item['stack']}{loc} · 声明 {item['required_spec']} · "
                f"推荐 {item['recommended_manager']} ({mgr_state}) · SDK {state}"
            )
            if (
                not item["manager_installed"]
                and item["install_manager_cmd"]
                and not item["sdk_ready"]
            ):
                print(f"  安装管理器：{item['install_manager_cmd']}")
            if not item["sdk_ready"] and item["install_sdk_cmd"]:
                print(f"  安装 SDK：{item['install_sdk_cmd']}")
            for note in item["notes"]:
                print(f"  提示：{note}")
        guides_info = report.get("guides") or {}
        src = guides_info.get("effective_source", "none")
        if src == "repository":
            print(
                f"开发规范：主分支已跟踪（{'、'.join(guides_info.get('baseline_files', []))}）"
            )
        elif src == "managed":
            print("开发规范：已配置 BugPilot 内部规范")
        else:
            print("开发规范：未配置（可选生成内部规范以提升修复与自动化验证准确性）")
        for note in guides_info.get("notes", []):
            print(f"  规范提示：{note}")
        pw_info = report.get("playwright")
        if pw_info is not None and not pw_info.get("ready"):
            print("UI 验证：未检测到全局 Playwright Chromium（Web 界面截图自检可选）")
        if report["scan_truncated"]:
            print("扫描未完成，请指定子目录继续检查")
        return 0

    ui.banner(
        "项目环境与工具链体检",
        f"{report['name']} · {shorten_path(Path(report['scan_root']))}",
    )
    if git_info["is_repo"]:
        reg_text = (
            f" · 已登记为 {git_info['registered_project_id']}"
            if git_info["registered_project_id"]
            else " · 关联多个项目"
            if report["registrations"]
            else " · 尚未登记到 BugPilot"
        )
        ui.kv(
            "Git 基线",
            f"{baseline or '无提交'}{reg_text}",
            status="ok"
            if git_info["has_commits"] and not git_info["blockers"]
            else "warn",
            label_width=12,
        )
    else:
        ui.kv("Git 基线", "非 Git 工作树", status="warn", label_width=12)
    for msg in git_info["blockers"]:
        ui.warn(msg)

    ui.section("技术栈与推荐版本管理器", f"共 {len(stacks)} 项")
    if not stacks:
        ui.note("未检测到语言清单，无法确认 SDK 是否就绪。")
    for item in stacks:
        loc = "" if item["subdir"] == "." else f" ({item['subdir']})"
        state_str = (
            ui.green(f"SDK 已就绪 ({item['matched_version']})")
            if item["sdk_ready"]
            else ui.yellow("缺少匹配 SDK")
        )
        mgr = item["recommended_manager"]
        mgr_str = (
            f"推荐 {mgr}（已安装）"
            if item["manager_installed"]
            else f"推荐 {mgr}（未安装）"
        )
        ui.kv(
            f"{item['stack']}{loc}",
            f"需要 {item['required_spec']} · {mgr_str} · {state_str}",
            status="ok" if item["agent_path_ready"] else "warn",
            label_width=14,
        )
        if (
            not item["manager_installed"]
            and item["install_manager_cmd"]
            and not item["sdk_ready"]
        ):
            ui.note(f"安装 {mgr}：{item['install_manager_cmd']}")
        if not item["sdk_ready"] and item["install_sdk_cmd"]:
            ui.note(f"安装 SDK：{item['install_sdk_cmd']}")
        for note in item["notes"]:
            ui.note(note)

    guides_info = report.get("guides") or {}
    ui.section("开发规范与自动化测试")
    g_src = guides_info.get("effective_source", "none")
    if g_src == "repository":
        ui.kv(
            "生效规范",
            f"仓库主分支规范（{'、'.join(guides_info.get('baseline_files', []))}）",
            status="ok",
            label_width=14,
        )
    elif g_src == "managed":
        ui.kv(
            "生效规范",
            f"BugPilot 内部托管规范（{guides_info.get('managed_length', 0)} 字符）",
            status="ok",
            label_width=14,
        )
    else:
        ui.kv(
            "生效规范",
            ui.yellow("未配置（可选，登记后可用 bugpilot guide set 或由编程助手生成）"),
            status="warn",
            label_width=14,
        )
    if guides_info.get("toolchains"):
        tc_str = "、".join(
            f"{k}={v}" for k, v in sorted(guides_info["toolchains"].items())
        )
        ui.kv("工具链兜底", tc_str, status="ok", label_width=14)
    for note in guides_info.get("notes", []):
        ui.note(note)
    pw_info = report.get("playwright")
    if pw_info is not None:
        if pw_info.get("ready"):
            ui.kv(
                "Playwright",
                ui.green("已就绪（含 Chromium 无头浏览器）"),
                status="ok",
                label_width=14,
            )
        else:
            ui.kv(
                "Playwright",
                ui.yellow("未就绪（Web 界面自动化验证可选）"),
                status="warn",
                label_width=14,
            )
            ui.note(f"安装 Playwright：{pw_info['install_cmd']}")

    if report["scan_truncated"]:
        ui.warn("扫描未完成，请指定子目录继续检查")
    tone = (
        "green" if report["all_sdks_ready"] and not git_info["blockers"] else "yellow"
    )
    summary = (
        "声明的 SDK 与工具路径检查通过，尚未运行项目测试"
        if tone == "green"
        else "请核对扫描范围、工具版本和 Git 基线"
    )
    ui.end(summary, tone=tone)
    return 0


def doctor(
    ui: UI | None = None, *, verbose: bool = False, as_json: bool = False
) -> int:
    ui = ui or UI()
    if as_json or not ui.styled:
        report = _doctor_report()
        if as_json:
            report["projects"] = [
                {
                    k: item[k]
                    for k in ("id", "enabled", "access", "auto_merge", "repo_count")
                }
                for item in report["projects"]
            ]
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["ok"] else 1
        return _doctor_plain(report)
    ui.banner("BugPilot 系统体检", f"v{__version__}")
    ui.kv("数据根", shorten_path(db.home()), label_width=10)
    with ui.spinner("正在检测运行环境、服务商与本地服务…"):
        report = _doctor_report()
    agent = report["agent"]
    cert = Path(report["lan"]["cert_path"])
    issues = 0
    service_down = False
    stale_binding = report["lan"]["binding_stale"]
    if report["host"]["reason"]:
        ui.warn(report["host"]["reason"])
        issues += 1
    ui.section("运行环境与 Agent")
    ui.kv("Python", sys.version.split()[0], status="ok", label_width=12)
    ui.kv(
        "当前 Agent",
        f"{ui.bold(agent['active'])}  {ui.dim(f'（每 {agent['interval_minutes']} 分钟自动扫描）')}",
        status="info",
        label_width=12,
    )

    if agent["error"]:
        ui.kv("Agent", ui.red(agent["error"]), status="err", label_width=12)
    else:
        ui.kv(
            f"Pi {agent['pi_version']}",
            f"{shorten_path(Path(agent['pi_script']))}  {ui.dim('· node')} {shorten_path(Path(agent['node_executable']))}",
            status="ok",
            label_width=12,
        )
        for provider, state in agent["providers"].items():
            label = ui.green("就绪") if state["ready"] else ui.yellow("未就绪")
            ui.kv(
                f"服务商 {provider}",
                f"{label}  {ui.dim(state['detail'])}",
                status="ok" if state["ready"] else "warn",
                label_width=12,
            )
        ui.note("凭据由 Pi 保管，本次体检未调用模型。")
    if not agent["pi_ready"]:
        issues += 1
    raw_path = os.environ.get("PATH", "")
    path_entries = [p for p in raw_path.split(os.pathsep) if p]
    if verbose:
        ui.kv("PATH", raw_path or "空", status="dim", label_width=12)
    else:
        ui.kv(
            "PATH",
            f"已配置 {len(path_entries)} 项 {ui.dim('（加 -v / --verbose 查看完整路径）')}",
            status="dim",
            label_width=12,
        )

    ui.section("依赖工具")
    for tool, found in report["tools"].items():
        if found:
            ui.kv(tool, shorten_path(found), status="ok", label_width=12)
        elif tool == "cloudflared":
            ui.kv(tool, ui.yellow("未安装（外网可选）"), status="warn", label_width=12)
        else:
            ui.kv(tool, ui.red("缺失"), status="err", label_width=12)
            issues += 1
    pw = report.get("playwright") or {}
    if pw:
        if pw.get("ready"):
            ui.kv(
                "playwright",
                ui.green("已就绪（含 Chromium）"),
                status="ok",
                label_width=12,
            )
        else:
            ui.kv(
                "playwright",
                ui.yellow("未就绪（Web UI 自动化验证可选）"),
                status="warn",
                label_width=12,
            )

    quick = report["sqlite"]["quick_check"]
    journal = report["sqlite"]["journal_mode"]
    if quick != "ok":
        issues += 1
    cloud = report["external"]["hostname"]
    project_rows = report["projects"]
    ui.section("数据与项目", f"共 {len(project_rows)} 个项目")
    ui.kv(
        "SQLite",
        f"{quick} · {journal}",
        status="ok" if quick == "ok" else "err",
        label_width=12,
    )
    ui.kv(
        "外网 Access",
        f"已配置（https://{cloud}）" if cloud else ui.dim("未配置，外网拒绝访问"),
        status="ok" if cloud else "dim",
        label_width=12,
    )
    for info in project_rows:
        if info["blockers"]:
            status_text = ui.magenta("；".join(info["blockers"]))
            st = "warn"
        elif info["enabled"]:
            status_text = ui.lamp("已启用", "green")
            st = "ok"
        else:
            status_text = ui.lamp("暂停", "dim")
            st = "dim"
        ui.kv(
            info["id"],
            f"{ui.bold(info['name'])}  {status_text}",
            status=st,
            label_width=12,
        )

    ui.section("网络与服务健康")
    dom_info = report["lan"].get("domain") or {}
    if dom_info.get("configured") and dom_info.get("cert_ready"):
        days_left = int(dom_info.get("days_left") or 0)
        cert_kind = (
            "通配符公共受信任证书" if dom_info.get("wildcard") else "公共受信任证书"
        )
        cert_text = ui.green(
            f"{cert_kind}（{dom_info.get('provider')} · 剩余 {days_left} 天）"
        )
        lan_status = "ok"
    elif dom_info.get("configured"):
        cert_text = ui.yellow("自有域名证书未就绪，请运行 bugpilot domain renew")
        lan_status = "warn"
    else:
        cert_text = (
            ui.green("根证书已就绪") if cert.is_file() else ui.yellow("根证书未生成")
        )
        lan_status = "ok" if cert.is_file() else "warn"
    ui.kv(
        "局域网入口",
        f"{ui.cyan(db.lan_url())}  {ui.dim('·')}  {cert_text}",
        status=lan_status,
        label_width=12,
    )
    dom_dns = dom_info.get("dns") if isinstance(dom_info, dict) else None
    if isinstance(dom_dns, dict):
        if dom_dns.get("ok"):
            ui.kv(
                "域名解析",
                ui.green(str(dom_dns.get("detail") or "正常")),
                status="ok",
                label_width=12,
            )
        else:
            issues += 1
            ui.kv(
                "域名解析",
                ui.red(str(dom_dns.get("detail") or "解析与当前私网 IP 不一致")),
                status="err",
                label_width=12,
            )
            if dom_dns.get("status") == "local_cache_stale":
                ui.note(
                    "可清理本机或代理 DNS 缓存后重试，或运行 bugpilot domain sync-dns 切换到零缓存递增代号。"
                )
    if isinstance(dom_info, dict) and dom_info.get("last_error"):
        ui.kv(
            "域名同步告警",
            ui.yellow(str(dom_info["last_error"])),
            status="warn",
            label_width=12,
        )
    if report["lan"]["hint"]:
        ui.note(report["lan"]["hint"])
    if stale_binding:
        issues += 1
        ui.kv(
            "局域网绑定",
            ui.red(f"{os.getenv('BUGPILOT_LAN_IP')} 已不在本机网卡上"),
            status="err",
            label_width=12,
        )
        ui.note("联网后一分钟内自动重绑，或运行 bugpilot restart 立即重绑。")

    up = report["external"]["tunnel_running"]
    if up is not None:
        if up:
            ui.kv("外网隧道", ui.green("运行中"), status="ok", label_width=12)
        else:
            issues += 1
            ui.kv(
                "外网隧道",
                ui.red("未连接，外网地址可能打不开"),
                status="err",
                label_width=12,
            )
            for line in tunnel_start().splitlines():
                ui.note(line)

    # 微信预览只做本机离线预检；离线通过不代表微信端可用，也不影响退出码。
    from .previews import wechat

    wx_lines = list(wechat.doctor())
    if wx_lines:
        ui.section("微信预览离线预检", "不影响退出码")
        for line in wx_lines:
            ui.bar(ui.dim(line))

    # Android 与 iOS 安装包同样只做本机离线预检。
    from .previews import android, ios

    apk_lines = list(android.doctor())
    if apk_lines:
        ui.section("Android 预览离线预检", "不影响退出码")
        for line in apk_lines:
            ui.bar(ui.dim(line))

    ipa_lines = list(ios.doctor())
    if ipa_lines:
        ui.section("iOS 预览离线预检", "不影响退出码")
        for line in ipa_lines:
            ui.bar(ui.dim(line))

    ui.section("本地服务探活")
    for key, label in (("api", "本地 API"), ("lan_https", "局域网 HTTPS")):
        service = report["services"][key]
        url = service["url"]
        err_msg = service["error"]
        if not err_msg:
            ui.kv(
                label,
                f"{ui.cyan(url)}  {ui.green('正常')}",
                status="ok",
                label_width=12,
            )
        else:
            service_down = True
            issues += 1
            ui.kv(
                label,
                f"{ui.cyan(url)}  {ui.red('检查失败')}：{err_msg}",
                status="err",
                label_width=12,
            )

    if report["ok"]:
        ui.end("全部检查通过", tone="green")
        return 0

    ui.end(f"发现 {issues} 项异常，请按上方提示处理", tone="red")
    if ui.raw_tty and (service_down or stale_binding):
        repair_opts = [
            Option(
                "restart",
                "立即运行 bugpilot restart",
                "重启网页服务并重绑局域网地址",
            ),
            Option("start", "立即运行 bugpilot start", "启动后台服务并检查隧道"),
            Option("exit", "稍后手动处理", "直接退出"),
        ]
        choice = ui.select("是否尝试自动恢复服务？", repair_opts, allow_cancel=True)
        if choice in ("restart", "start"):
            return service_command(choice)
    return 1


def change(pid: str, args: argparse.Namespace) -> Project:
    if args.cmd == "access":
        return projects.set_access(pid, args.mode)
    with db.connect(write=True) as conn:
        row = projects.find(conn, pid)
        if args.cmd == "pause":
            conn.execute("UPDATE projects SET enabled=0 WHERE id=?", (pid,))
        elif args.cmd == "resume":
            projects.ensure_idle(conn, pid)
            repos = projects.refreshed(json.loads(row["repos"]), row["main_branch"])
            try:
                agents.resolve(agents.config(conn).active)
                fault = ""
            except agents.Unavailable as exc:
                fault = str(exc)
            conn.execute(
                "UPDATE projects SET repos=?,enabled=1,fault=? WHERE id=?",
                (json.dumps(repos), fault, pid),
            )
        return db.project(conn, projects.find(conn, pid))


def _maybe_bind_network_alias_on_restart(
    ui: UI | None, *, explicit_alias: str = ""
) -> None:
    """On `start`/`restart`, bind an unrecognized router (by gateway MAC) to a friendly alias."""
    try:
        cfg = domain.load_config()
    except domain.DomainError:
        return
    if cfg is None or not cfg.wildcard:
        return
    cert_info = domain.inspect_cert()
    if cert_info is None or not cert_info.valid or not cert_info.wildcard:
        return
    ident = domain.detect_live_network()
    if ident is None or not ident.ip:
        return

    chosen_alias = explicit_alias.strip()
    if chosen_alias:
        key, fqdn, _ = domain.set_alias(
            chosen_alias,
            gateway_mac=ident.gateway_mac or None,
            cidr=None if ident.gateway_mac else ident.ip,
            sync_now=False,
        )
        msg = f"已将当前网络（{key}）绑定为 {fqdn}"
        if ui is not None:
            ui.ok(msg)
        else:
            print(msg)
        return

    if ui is None or not ui.interactive or not ident.gateway_mac:
        return
    if domain.match_alias(cfg, ident.ip, gateway_mac=ident.gateway_mac) is not None:
        return

    used_labels = {label for _key, label in cfg.aliases}
    prefix = cfg.fallback_prefix
    options: list[Option] = []
    if "office" not in used_labels:
        options.append(
            Option(
                "office",
                f"office.{cfg.hostname}",
                "绑定为公司路由器（记住硬件网关 MAC，同网段也能精准区分）",
            )
        )
    if "home" not in used_labels:
        options.append(
            Option(
                "home",
                f"home.{cfg.hostname}",
                "绑定为家庭路由器（记住硬件网关 MAC，同网段也能精准区分）",
            )
        )
    options.append(
        Option(
            "ephemeral",
            f"临时网络（使用零缓存 {prefix}1/{prefix}2…）",
            "不绑定固定别名，适合咖啡馆/酒店/出差",
        )
    )
    options.append(
        Option(
            "custom",
            "自定义其他别名…",
            f"输入自定义名称（如 studio → studio.{cfg.hostname}）",
        )
    )
    short_gw = ident.gateway_mac.removeprefix("gw:")
    choice = ui.select(
        f"检测到新局域网路由器（本机 {ident.ip} · 网关 {short_gw}），选择对应域名",
        options,
        allow_cancel=True,
    )
    if not choice or choice == "ephemeral":
        return
    if choice == "custom":
        raw = ui.text_input(
            "输入子域别名（小写字母/数字/连字符，例如 studio）："
        ).strip()
        if not raw:
            return
        choice = raw
    try:
        key, fqdn, _ = domain.set_alias(
            choice, gateway_mac=ident.gateway_mac, sync_now=False
        )
        ui.ok(f"已记住当前路由器（{key}）→ {fqdn}，后续重启将自动切换")
    except domain.DomainError as exc:
        ui.warn(f"别名绑定未生效（本次将继续按零缓存代号同步）：{exc}")


def service_command(cmd: str, *, ui: UI | None = None, alias: str = "") -> int:
    if cmd in {"start", "restart"}:
        _maybe_bind_network_alias_on_restart(ui, explicit_alias=alias)
    installer = Path(__file__).resolve().parents[2] / "scripts/install.py"
    if not installer.is_file():
        raise RuntimeError(f"缺少安装器，无法管理服务：{installer}")
    result = subprocess.run([sys.executable, "-P", str(installer), cmd])
    if result.returncode:
        return result.returncode
    try:
        with db.connect() as conn:
            if cmd == "stop":
                if db.cloud(conn):
                    print(
                        "若在其他终端运行了 bugpilot site --connect，"
                        "请在那个终端按 Ctrl+C 停止隧道。"
                    )
                return 0
            recover = (
                managed_tunnel(conn)
                and conn.execute(
                    "SELECT 1 FROM projects WHERE access = 'both' LIMIT 1"
                ).fetchone()
                is not None
            )
    except (sqlite3.Error, ValidationError):
        if cmd != "stop":
            print("本机服务已就绪，无法读取外网配置，请运行 bugpilot doctor。")
        return 0
    if recover and not managed_tunnel_ready(recover=True):
        print("本机服务已就绪，外网隧道未连接；请使用局域网或运行 bugpilot doctor。")
    return 0


def _list_all_projects(conn: sqlite3.Connection) -> list[Project]:
    return [
        db.project(conn, row)
        for row in conn.execute("SELECT * FROM projects ORDER BY id")
    ]


def _pick_project(
    conn: sqlite3.Connection, ui: UI, title: str = "选择要操作的项目"
) -> Project | None:
    items = _list_all_projects(conn)
    if not items:
        return None
    options: list[Option] = []
    for info in items:
        lamp = ui.lamp("启用", "green") if info.enabled else ui.lamp("暂停", "dim")
        access = "LAN+外网" if info.access == "both" else "仅局域网"
        pending = info.counts.get("pending", 0)
        extra = f" · 待处理 {pending}" if pending else ""
        options.append(
            Option(info.id, f"{info.id}  {info.name}", f"{lamp} · {access}{extra}")
        )
    chosen = ui.select(title, options, allow_cancel=True)
    if chosen is None:
        return None
    return next((p for p in items if p.id == chosen), None)


def resolve_project_id(
    conn: sqlite3.Connection,
    requested: str | None,
    ui: UI,
    *,
    prompt_title: str = "选择项目",
) -> str:
    """Resolve explicit --project or CWD project; interactively pick on TTY if missing."""
    try:
        return projects.find(conn, requested)["id"]
    except ValueError:
        if requested or not ui.interactive:
            raise
        items = _list_all_projects(conn)
        if not items:
            raise
        picked = _pick_project(conn, ui, prompt_title)
        if picked is None:
            raise KeyboardInterrupt from None
        return picked.id


def _render_static_preview(result: dict, ui: UI, *, as_json: bool) -> None:
    if as_json or not ui.styled:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    pid = result.get("project_id", "")
    configured = bool(result.get("configured"))
    enabled = bool(result.get("enabled"))
    eligible = bool(result.get("eligible"))
    ui.banner("静态预览配置", pid)
    if not configured:
        state_lamp = ui.lamp("未登记", "dim")
    elif eligible:
        state_lamp = ui.lamp("已启用 · 就绪", "green")
    elif enabled:
        state_lamp = ui.lamp("已启用 · 有阻塞", "yellow")
    else:
        state_lamp = ui.lamp("已登记 · 未启用", "dim")
    ui.kv("状态", state_lamp, label_width=10)
    if result.get("repo_name") or result.get("repo"):
        repo_label = result.get("repo_name") or ""
        repo_path = shorten_path(result.get("repo", "")) if result.get("repo") else ""
        text = f"{repo_label}  {ui.dim(repo_path)}".strip()
        ui.kv("仓库", text, label_width=10)
    if configured:
        mode_labels = {
            "direct": "纯静态直出（免构建）",
            "script": "本地打包脚本",
            "node": "Node.js 前端构建",
        }
        mode = result.get("mode", "")
        if mode:
            ui.kv("构建模式", mode_labels.get(mode, mode), label_width=10)
        if result.get("dir") and result.get("dir") != ".":
            ui.kv("工程目录", result["dir"], label_width=10)
        if result.get("script"):
            script_text = (
                f"npm run {result['script']}" if mode == "node" else result["script"]
            )
            ui.kv("构建脚本", script_text, label_width=10)
        if result.get("dist"):
            ui.kv("产物目录", result["dist"], label_width=10)
        access = result.get("access", "loopback")
        ui.kv(
            "访问范围",
            "局域网 HTTPS（支持手机扫码）"
            if access == "lan"
            else "仅本机 127.0.0.1 HTTP",
            label_width=10,
        )
        ui.kv(
            "自动预览",
            ui.green("已开启（修复后自动构建）")
            if result.get("auto_preview")
            else ui.dim("未开启（管理员手动启动）"),
            label_width=10,
        )
        if result.get("watch"):
            ui.kv("监听路径", ", ".join(result["watch"]), label_width=10)
    if result.get("updated_at"):
        ui.kv("更新时间", result["updated_at"].replace("T", " ")[:19], label_width=10)
    for reason in result.get("reasons", []):
        ui.warn(reason)
    ui.end()


def _remove_project_command(args: argparse.Namespace, ui: UI) -> int:
    as_json = bool(getattr(args, "as_json", False))
    confirmed = bool(getattr(args, "yes", False))
    pos_id = (getattr(args, "project_id", None) or "").strip()
    opt_id = (getattr(args, "project", None) or "").strip()
    if pos_id and opt_id and pos_id.upper() != opt_id.upper():
        raise ValueError("位置参数与 --project 指定的项目编号不一致，请只传一个")
    requested = pos_id or opt_id or None

    if not confirmed and (as_json or not ui.can_confirm):
        raise ValueError("删除项目不可撤销，请在交互终端确认或显式传入 --yes")

    with db.connect() as conn:
        if as_json or confirmed:
            row = projects.find(conn, requested)
            pid = row["id"]
        else:
            pid = resolve_project_id(
                conn, requested, ui, prompt_title="选择要从 BugPilot 移除的项目"
            )
            row = projects.find(conn, pid)
        projects.ensure_idle(conn, pid, "删除项目")
        if conn.execute(
            "SELECT 1 FROM runs WHERE project_id=? AND stage='preview' AND result IN ('starting','ready')",
            (pid,),
        ).fetchone():
            raise ValueError("项目有正在运行的隔离预览，请先停止预览后再删除项目")
        info = db.project(conn, row)

    if not confirmed:
        total_bugs = sum(info.counts.values())
        repo_summary = "、".join(shorten_path(r.path) for r in info.repos)
        if ui.styled:
            ui.banner("移除项目确认", f"{info.id} · {info.name}")
            ui.kv("项目", f"{info.id} · {info.name}", label_width=10)
            ui.kv("关联仓库", repo_summary or "-", label_width=10)
            ui.kv(
                "问题记录",
                f"共 {total_bugs} 条" if total_bugs else "无",
                label_width=10,
            )
            ui.warn(
                "将永久清理 BugPilot 本机的该项目登记、问题与运行记录及受管预览产物（项目编号不再复用）。"
            )
            ui.note("原业务 Git 仓库代码、分支与工作树不会被删除或修改。")
            ui.bar()
        else:
            print(f"即将移除项目 {info.id}（{info.name}）· 仓库：{repo_summary}")
            print(
                "说明：仅清理 BugPilot 本机登记与受管产物，原 Git 仓库代码与分支不会改动。"
            )
        if not ui.confirm(
            f"确认从 BugPilot 移除项目 {info.id}（{info.name}）？", default=False
        ):
            raise KeyboardInterrupt

    deleted = projects.delete_project(pid)
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "deleted": deleted.id,
                    "name": deleted.name,
                    "repos": [r.path for r in deleted.repos],
                },
                ensure_ascii=False,
            )
        )
        return 0
    if ui.styled:
        ui.banner("已移除项目", f"{deleted.id} · {deleted.name}")
        ui.ok(f"已从 BugPilot 移除项目 {deleted.id}（{deleted.name}）及本机受管产物。")
        ui.note("原业务 Git 仓库代码与分支未做任何改动。")
        ui.end()
    else:
        print(f"已移除项目 {deleted.id} {deleted.name}（原 Git 仓库未改动）")
    return 0


def _format_bytes(size: int) -> str:
    if size >= 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024 * 1024):.2f} GiB"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size} B"


def _clean_worktrees_command(args: argparse.Namespace, ui: UI) -> int:
    from . import repair

    as_json = bool(getattr(args, "as_json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    confirmed = bool(getattr(args, "yes", False))
    include_branches = bool(getattr(args, "branches", False))
    requested_pid = (getattr(args, "project", None) or "").strip() or None

    preview = repair.clean_worktrees(
        project_id=requested_pid,
        include_branches=include_branches,
        dry_run=True,
    )
    candidates = list(preview["candidates"])  # type: ignore[arg-type]
    merged_branches = list(preview["merged_branches"])  # type: ignore[arg-type]
    planned_bytes = int(preview["planned_bytes"])  # type: ignore[arg-type]

    if dry_run or (not candidates and not merged_branches):
        if as_json:
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return 0
        title = "历史隔离工作树检查（预览）" if dry_run else "历史隔离工作树清理"
        scope = requested_pid or "全部项目"
        if ui.styled:
            ui.banner(title, scope)
            ui.kv(
                "工作树根目录",
                shorten_path(Path(str(preview["worktree_root"]))),
                label_width=14,
            )
            if not candidates and not merged_branches:
                ui.ok(
                    "当前没有可清理的已关闭问题历史工作树"
                    + ("或已合入分支。" if include_branches else "。")
                )
            else:
                ui.kv(
                    "可清理工作树",
                    f"{len(candidates)} 个（预计释放 {_format_bytes(planned_bytes)}）",
                    label_width=14,
                )
                for item in candidates[:20]:
                    ui.note(
                        f"{item['task']}（{item['project_id']} · {item['reason']} · {_format_bytes(int(item['size_bytes']))}）"
                    )
                if include_branches and merged_branches:
                    ui.kv(
                        "可清理已合入分支", f"{len(merged_branches)} 条", label_width=14
                    )
                    for br in merged_branches[:20]:
                        ui.note(
                            f"{br['repo']}：{br['branch']}（已包含在 {br['main_branch']}）"
                        )
            if preview["skipped"]:
                ui.note(
                    f"已保护并保留 {len(preview['skipped'])} 个未关闭或进行中的工作树。"
                )
            ui.end()
        else:
            if not candidates and not merged_branches:
                print("没有可清理的已关闭问题历史工作树。")
            else:
                print(
                    f"可清理工作树：{len(candidates)} 个（预计释放 {_format_bytes(planned_bytes)}）"
                )
                for item in candidates:
                    print(
                        f"  {item['task']}  {item['reason']}  {_format_bytes(int(item['size_bytes']))}"
                    )
                if include_branches and merged_branches:
                    print(f"可清理已合入分支：{len(merged_branches)} 条")
        return 0

    if not confirmed and (as_json or not ui.can_confirm):
        raise ValueError(
            "清理历史工作树需在交互终端确认，或显式传入 --yes（仅预览请传 --dry-run）"
        )

    if not confirmed:
        if ui.styled:
            ui.banner("确认清理历史隔离工作树", requested_pid or "全部项目")
            ui.kv(
                "待清理工作树",
                f"{len(candidates)} 个（预计释放 {_format_bytes(planned_bytes)}）",
                label_width=14,
            )
            for item in candidates[:12]:
                ui.note(
                    f"{item['task']} · {item['reason']} · {_format_bytes(int(item['size_bytes']))}"
                )
            if len(candidates) > 12:
                ui.note(f"…其余 {len(candidates) - 12} 个工作树")
            if include_branches and merged_branches:
                ui.kv("待清理已合入分支", f"{len(merged_branches)} 条", label_width=14)
            ui.note("未关闭、待复测、待人工或等待自动合入的工作树均不会触碰。")
            ui.bar()
        else:
            print(
                f"即将清理 {len(candidates)} 个已关闭问题的历史工作树（预计释放 {_format_bytes(planned_bytes)}）。"
            )
        if not ui.confirm("确认执行清理？", default=False):
            raise KeyboardInterrupt

    executed = repair.clean_worktrees(
        project_id=requested_pid,
        include_branches=include_branches,
        dry_run=False,
    )
    if as_json:
        print(json.dumps(executed, ensure_ascii=False, indent=2))
        return 0
    removed_cnt = len(executed["removed_worktrees"])  # type: ignore[arg-type]
    reclaimed_str = _format_bytes(int(executed["reclaimed_bytes"]))  # type: ignore[arg-type]
    deleted_br = list(executed["deleted_branches"])  # type: ignore[arg-type]
    if ui.styled:
        ui.banner("已完成历史工作树清理", requested_pid or "全部项目")
        ui.ok(f"已移除 {removed_cnt} 个历史工作树，释放空间 {reclaimed_str}。")
        if include_branches:
            ui.ok(f"已删除 {len(deleted_br)} 条已合入主分支的本地修复分支。")
        ui.end()
    else:
        print(f"已移除 {removed_cnt} 个历史工作树，释放 {reclaimed_str}。")
    return 0


def _print_ascii_qr(url: str) -> None:
    import qrcode

    code = qrcode.QRCode(border=2)
    code.add_data(url)
    code.make(fit=True)
    buf = io.StringIO()
    code.print_ascii(out=buf, invert=True)
    for line in buf.getvalue().splitlines():
        print(f"  {line}")


def _prompt_secret(prompt_text: str) -> str:
    import getpass
    import warnings

    if not sys.stdin.isatty():
        raise domain.DomainError("请在本机交互终端隐藏输入凭据")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt_text).strip()
        except (getpass.GetPassWarning, EOFError):
            raise domain.DomainError("无法隐藏读取凭据，请使用本机交互终端") from None
    if not value:
        raise domain.DomainError("凭据不能为空")
    return value


def _render_domain_status(
    summary: dict[str, object], ui: UI, *, as_json: bool = False
) -> None:
    if as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if not summary.get("configured"):
        if summary.get("error"):
            ui.warn(f"局域网自有域名配置异常：{summary['error']}")
        else:
            ui.note(
                "尚未配置局域网自有域名（当前使用 Caddy 局域网自签根证书）。"
                "运行 bugpilot domain set 可接入阿里云 DNS 或 Cloudflare DNS 自动签发真实 HTTPS 证书。"
            )
        return
    provider_label = (
        "阿里云 DNS (Alidns)"
        if summary.get("provider") == "aliyun"
        else "Cloudflare DNS"
    )
    cert_ready = bool(summary.get("cert_ready"))
    days = int(summary.get("days_left") or 0)
    is_wild = bool(summary.get("wildcard"))
    base_host = str(summary.get("hostname") or "")
    active_host = str(summary.get("active_hostname") or base_host)
    aliases = summary.get("aliases") if isinstance(summary.get("aliases"), list) else []
    pending_alias = str(summary.get("pending_alias") or "")
    prefix = str(summary.get("fallback_prefix") or domain.DEFAULT_FALLBACK_PREFIX)
    if ui.styled:
        scope_label = f"*.{base_host} + {base_host}" if is_wild else base_host
        ui.section("局域网自有域名真证书", scope_label)
        ui.kv(
            "当前生效入口",
            ui.cyan(str(summary.get("url") or "")),
            status="ok" if cert_ready else "warn",
            label_width=12,
        )
        ui.kv(
            "DNS 服务商",
            f"{provider_label}（主域 {summary.get('zone_name') or '—'}）",
            label_width=12,
        )
        ui.kv(
            "当前私网 IP",
            str(summary.get("lan_ip") or summary.get("last_ip") or "—"),
            label_width=12,
        )
        if aliases:
            alias_lines = []
            for item in aliases:
                if not isinstance(item, dict):
                    continue
                raw_key = str(item.get("key") or item.get("cidr") or "")
                key_label = (
                    f"路由器 {raw_key.removeprefix('gw:')}"
                    if raw_key.startswith("gw:")
                    else raw_key
                )
                tail = f"（{item['last_ip']}）" if item.get("last_ip") else ""
                alias_lines.append(f"{key_label} → {item['hostname']}{tail}")
            ui.kv(
                "网络别名",
                "  |  ".join(alias_lines),
                label_width=12,
            )
        elif is_wild:
            ui.kv(
                "网络别名",
                ui.dim(
                    "未设置（切换 Wi-Fi 后运行 bugpilot restart 可一键绑定 office / home）"
                ),
                label_width=12,
            )
        if is_wild:
            seq = int(summary.get("lan_seq") or 0)
            ui.kv(
                "递增零缓存代号",
                f"{prefix}1、{prefix}2…（当前计数 {seq}）",
                label_width=12,
            )
        if pending_alias and pending_alias != active_host:
            ui.kv(
                "缓存过渡中",
                ui.yellow(
                    f"临时使用零缓存入口 {active_host}，待 {pending_alias} 缓存过期后自动切回"
                ),
                status="warn",
                label_width=12,
            )
        ui.kv(
            "证书状态",
            ui.green(
                f"{'通配符' if is_wild else '单域名'}有效 · 剩余 {days} 天（到期 {str(summary.get('not_after') or '')[:10]}）"
            )
            if cert_ready
            else ui.red("无效或缺失，请运行 bugpilot domain renew"),
            status="ok" if cert_ready else "err",
            label_width=12,
        )
        if summary.get("issuer"):
            ui.kv("签发机构", str(summary["issuer"]), label_width=12)
        if summary.get("last_error"):
            ui.kv(
                "最近错误",
                ui.yellow(str(summary["last_error"])),
                status="warn",
                label_width=12,
            )
    else:
        print(
            f"局域网自有域名：{base_host}{'（含通配符 *.' + base_host + '）' if is_wild else ''}（{provider_label}）"
        )
        print(f"当前访问地址：{summary.get('url')}")
        print(f"私网 IP：{summary.get('lan_ip') or summary.get('last_ip') or '—'}")
        if aliases:
            for item in aliases:
                if isinstance(item, dict):
                    tail = f" -> {item['last_ip']}" if item.get("last_ip") else ""
                    print(f"网段别名：{item['cidr']} => {item['hostname']}{tail}")
        if pending_alias and pending_alias != active_host:
            print(
                f"缓存过渡：当前使用 {active_host}，待 {pending_alias} 缓存过期后自动切回"
            )
        print(
            f"证书状态：{'有效' if cert_ready else '无效'}（剩余 {days} 天，到期 {summary.get('not_after') or '—'}）"
        )
        if summary.get("last_error"):
            print(f"最近错误：{summary['last_error']}")


def _domain_set_wizard(
    ui: UI,
    *,
    provider: str | None = None,
    hostname: str | None = None,
    email: str = "",
    lan_ip: str = "",
    wildcard: bool = True,
    alias: str = "",
    cidr: str = "",
    fallback_prefix: str = domain.DEFAULT_FALLBACK_PREFIX,
) -> domain.CertInfo:
    existing_cfg: domain.DomainConfig | None = None
    try:
        existing_cfg = domain.load_config()
    except domain.DomainError:
        existing_cfg = None

    if ui.styled and ui.raw_tty:
        ui.section(
            "配置局域网自有域名真证书",
            "自动维护私网 A 记录 + Let's Encrypt ACME DNS-01 通配符真证书（免装根证书）",
        )
    chosen_provider = provider
    if not chosen_provider:
        if ui.interactive:
            chosen_provider = ui.select(
                "选择域名所在的 DNS 服务商",
                [
                    Option(
                        "aliyun",
                        "阿里云 DNS（Alidns）",
                        "支持单域名最小权限 RAM 子账号 AccessKey（无需迁至 Cloudflare）",
                    ),
                    Option(
                        "cloudflare",
                        "Cloudflare DNS",
                        "支持单域名 Zone:DNS:Edit 最小权限 API Token（自动设灰云 DNS-Only）",
                    ),
                ],
                allow_cancel=True,
            )
            if not chosen_provider:
                raise KeyboardInterrupt
        elif existing_cfg is not None:
            chosen_provider = existing_cfg.provider
        else:
            raise domain.DomainError("非交互模式下请指定 --provider aliyun|cloudflare")

    target_host = hostname
    if not target_host:
        if not ui.interactive:
            raise domain.DomainError("非交互模式下请指定 --hostname <域名>")
        target_host = ui.text_input("局域网基准域名（例如 bugpilot.example.com）：")
    clean_host = domain.normalize_hostname(target_host)

    reuse_existing = (
        existing_cfg is not None and existing_cfg.provider == chosen_provider
    )
    access_key_id = ""
    access_key_secret = ""
    api_token = ""
    if chosen_provider == "aliyun":
        access_key_id = os.getenv("BUGPILOT_ALIYUN_ACCESS_KEY_ID", "").strip()
        access_key_secret = os.getenv("BUGPILOT_ALIYUN_ACCESS_KEY_SECRET", "").strip()
        if (
            not access_key_id
            and not access_key_secret
            and reuse_existing
            and existing_cfg
        ):
            access_key_id = existing_cfg.access_key_id
            access_key_secret = existing_cfg.access_key_secret
        else:
            ui.note(
                "请使用仅授权该单域名 alidns 记录读写的 RAM 子账号 AccessKey（勿用主账号密钥）。"
            )
            if not access_key_id:
                access_key_id = ui.text_input("阿里云 RAM AccessKey ID：").strip()
            if not access_key_secret:
                access_key_secret = _prompt_secret(
                    "阿里云 RAM AccessKey Secret（隐藏输入）："
                )
    else:
        api_token = os.getenv("BUGPILOT_CF_DNS_TOKEN", "").strip()
        if not api_token and reuse_existing and existing_cfg:
            api_token = existing_cfg.api_token
        else:
            ui.note(
                "请使用仅授予目标域名 Zone → DNS → Edit 单一权限的 Cloudflare API Token。"
            )
            if not api_token:
                api_token = _prompt_secret("Cloudflare DNS API Token（隐藏输入）：")

    clean_prefix = domain.normalize_fallback_prefix(fallback_prefix)
    merged_aliases: dict[str, str] = (
        dict(existing_cfg.aliases) if (existing_cfg is not None and wildcard) else {}
    )
    if alias.strip():
        if not wildcard:
            raise domain.DomainError(
                "使用 --alias 子域别名时须启用通配符证书（不能传 --no-wildcard）"
            )
        target_cidr = domain.normalize_cidr(cidr or lan_ip or db.lan_ip())
        alias_label = domain.normalize_alias(alias, fallback_prefix=clean_prefix)
        for old_cidr, old_label in list(merged_aliases.items()):
            if old_label == alias_label and old_cidr != target_cidr:
                del merged_aliases[old_cidr]
        merged_aliases[target_cidr] = alias_label

    cfg = domain.DomainConfig(
        provider=chosen_provider,  # type: ignore[arg-type]
        hostname=clean_host,
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        api_token=api_token,
        acme_email=email.strip() or (existing_cfg.acme_email if existing_cfg else ""),
        wildcard=bool(wildcard),
        aliases=tuple(sorted(merged_aliases.items())),
        fallback_prefix=clean_prefix,
    )
    cert_label = f"{clean_host} + *.{clean_host}" if wildcard else clean_host
    with ui.spinner(
        f"正在通过 Let's Encrypt DNS-01 签发 {cert_label} 证书并同步局域网解析…"
    ):
        cert_info = domain.setup_domain(cfg, lan_ip=lan_ip or None, reload_caddy=True)
    refresh_qr_codes()
    ip = lan_ip or db.lan_ip()
    active_host = domain.active_hostname() or clean_host
    dns_diag = domain.diagnose_dns(active_host, ip)
    ui.ok(
        f"真证书已就绪：https://{active_host}:{db.lan_port()}（{'通配符' if cert_info.wildcard else '单域名'} · 剩余 {cert_info.days_left} 天，自动续期已启用）"
    )
    if dns_diag.get("ok"):
        ui.ok(f"本机 DNS 解析自检通过：{active_host} → {ip}")
    else:
        ui.warn(str(dns_diag.get("detail") or f"本机当前尚未解析到私网 IP {ip}"))
    return cert_info


def _run_domain_cli(args: argparse.Namespace, ui: UI) -> int:
    action = getattr(args, "domain_action", None) or "show"
    as_json = bool(getattr(args, "as_json", False))
    try:
        if action == "show":
            _render_domain_status(domain.status_summary(), ui, as_json=as_json)
            return 0
        if action == "set":
            cert_info = _domain_set_wizard(
                ui,
                provider=getattr(args, "provider", None),
                hostname=getattr(args, "hostname", None),
                email=str(getattr(args, "email", "") or ""),
                lan_ip=str(getattr(args, "ip", "") or ""),
                wildcard=bool(getattr(args, "wildcard", True)),
                alias=str(getattr(args, "alias", "") or ""),
                cidr=str(getattr(args, "cidr", "") or ""),
                fallback_prefix=str(
                    getattr(args, "fallback_prefix", domain.DEFAULT_FALLBACK_PREFIX)
                    or domain.DEFAULT_FALLBACK_PREFIX
                ),
            )
            if as_json:
                print(json.dumps(domain.status_summary(), ensure_ascii=False, indent=2))
            else:
                del cert_info
            return 0
        if action == "alias":
            sub = getattr(args, "alias_action", None) or "list"
            if sub == "list":
                summary = domain.status_summary()
                aliases = (
                    summary.get("aliases")
                    if isinstance(summary.get("aliases"), list)
                    else []
                )
                if as_json:
                    print(
                        json.dumps(
                            {
                                "hostname": summary.get("hostname", ""),
                                "wildcard": bool(summary.get("wildcard", False)),
                                "aliases": aliases,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                elif not summary.get("configured"):
                    ui.note("尚未配置局域网自有域名，请先运行 bugpilot domain set。")
                elif not aliases:
                    ui.note(
                        "尚未配置网段别名。示例：bugpilot domain alias set home（或加 --cidr 192.168.202.0/24）。"
                    )
                else:
                    for item in aliases:
                        if isinstance(item, dict):
                            last = (
                                f"（最近 IP {item['last_ip']}）"
                                if item.get("last_ip")
                                else ""
                            )
                            ui.write(f"{item['cidr']}  →  {item['hostname']}{last}")
                return 0
            if sub == "set":
                cidr_val, fqdn, sync_res = domain.set_alias(
                    str(getattr(args, "alias", "") or ""),
                    str(getattr(args, "cidr", "") or "") or None,
                )
                if sync_res is not None:
                    refresh_qr_codes()
                payload = {
                    "cidr": cidr_val,
                    "hostname": fqdn,
                    "synced": sync_res is not None,
                    "active_hostname": sync_res.active_hostname
                    if sync_res is not None
                    else domain.active_hostname(),
                }
                if as_json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    ui.ok(f"已绑定网段别名：{cidr_val} → {fqdn}")
                    if sync_res is not None:
                        ui.ok(
                            f"当前生效入口：https://{sync_res.active_hostname}:{db.lan_port()}（{sync_res.ip}）"
                        )
                return 0
            if sub == "remove":
                removed_pair = domain.remove_alias(
                    str(getattr(args, "target", "") or "")
                )
                if as_json:
                    print(
                        json.dumps(
                            {
                                "removed": removed_pair is not None,
                                "cidr": removed_pair[0] if removed_pair else "",
                                "alias": removed_pair[1] if removed_pair else "",
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                elif removed_pair is not None:
                    ui.ok(f"已移除网段别名：{removed_pair[0]}（{removed_pair[1]}）")
                else:
                    ui.note("未找到匹配的网段别名。")
                return 0
            return 0
        if action == "renew":
            with ui.spinner("正在通过 ACME DNS-01 续期局域网域名证书…"):
                info = domain.renew_domain(reload_caddy=True)
            if as_json:
                print(json.dumps(domain.status_summary(), ensure_ascii=False, indent=2))
            else:
                ui.ok(
                    f"证书续期成功：{info.hostname}（{'通配符' if info.wildcard else '单域名'} · 剩余 {info.days_left} 天）"
                )
            return 0
        if action == "sync-dns":
            quiet = bool(getattr(args, "quiet", False))
            if domain.load_config() is None:
                if not quiet and not as_json:
                    ui.note("尚未配置局域网自有域名，已跳过 DNS 同步。")
                elif as_json:
                    print(
                        json.dumps(
                            {"synced": False, "configured": False}, ensure_ascii=False
                        )
                    )
                return 0
            res = domain.sync_dns_detail(getattr(args, "ip", "") or None)
            if as_json:
                print(
                    json.dumps(
                        {
                            "synced": True,
                            "ip": res.ip,
                            "active_hostname": res.active_hostname,
                            "alias_hostname": res.alias_hostname,
                            "ephemeral_hostname": res.ephemeral_hostname,
                            "used_ephemeral": res.used_ephemeral,
                            "cleaned_hosts": list(res.cleaned_hosts),
                        },
                        ensure_ascii=False,
                    )
                )
            elif not quiet:
                url = f"https://{res.active_hostname}:{db.lan_port()}"
                if res.used_ephemeral and res.alias_hostname:
                    ui.ok(
                        f"已同步 {res.alias_hostname} → {res.ip}，同时启用零缓存入口 {url}（缓存过期后自动切回别名）"
                    )
                else:
                    ui.ok(f"已同步局域网域名 {url} → {res.ip}")
            return 0
        if action == "remove":
            if not getattr(args, "yes", False) and not confirm(
                "确认移除本机自有域名配置与本地真证书，并切回 Caddy 局域网自签根证书？",
                default=False,
                ui=ui,
            ):
                return 0
            removed = domain.remove_domain(reload_caddy=True)
            if removed:
                refresh_qr_codes()
            if as_json:
                print(json.dumps({"removed": removed}, ensure_ascii=False))
            elif removed:
                ui.ok(
                    "已移除自有域名配置并切回局域网自签根证书（云端旧 A 记录可按需手动清理）。"
                )
            else:
                ui.note("本机尚未配置自有局域网域名。")
            return 0
    except domain.DomainError as exc:
        raise RuntimeError(str(exc)) from None
    return 0


def _run_cert_cli(args: argparse.Namespace, ui: UI) -> int:
    action = getattr(args, "cert_action", None) or "show"
    as_json = bool(getattr(args, "as_json", False))
    base_url = db.lan_url()
    setup_url = db.lan_cert_url()
    loopback_only = not bool(db.lan_ip())

    if action == "export":
        item = cert.require_root_cert()
        label = db.lan_ip() or db.lan_host()
        dest = Path(getattr(args, "target", "bugpilot-cert") or "bugpilot-cert")
        written = cert.export_bundle(item, dest, lan_label=label)
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dir": str(dest.expanduser().resolve()),
                        "files": [str(p) for p in written],
                        "sha256": item.sha256,
                        "fingerprint": item.fingerprint,
                        "short_code": item.short_code,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if ui.styled:
            ui.banner("已导出局域网公开根证书", item.short_code)
            ui.kv("导出目录", str(dest.expanduser().resolve()), label_width=10)
            ui.kv("核对码", item.short_code, label_width=10)
            ui.kv("SHA-256", item.fingerprint, label_width=10)
            for file_path in written:
                ui.ok(file_path.name)
            ui.note(
                "仅包含公开 CA 证书，未包含私钥；可通过 AirDrop 或企业微信发送给测试设备。"
            )
            ui.end()
        else:
            print(f"导出目录：{dest.expanduser().resolve()}")
            print(f"核对码：{item.short_code}")
            print(f"SHA-256：{item.fingerprint}")
            for file_path in written:
                print(f"- {file_path}")
        return 0

    if action == "trust-mac":
        if sys.platform != "darwin":
            raise RuntimeError("trust-mac 仅适用于 macOS")
        item = cert.require_root_cert()
        if not ui.can_confirm:
            raise ValueError(
                "修改本机登录钥匙串证书信任必须在交互终端核对指纹并手动确认"
            )
        keychain = Path.home() / "Library/Keychains/login.keychain-db"
        if ui.styled:
            ui.banner("信任 BugPilot 局域网根证书", item.short_code)
            ui.kv("证书路径", shorten_path(str(item.path)), label_width=10)
            ui.kv("证书主体", item.subject, label_width=10)
            ui.kv("核对码", item.short_code, label_width=10)
            ui.kv("SHA-256", item.fingerprint, label_width=10)
            ui.kv("目标钥匙串", shorten_path(str(keychain)), label_width=10)
            ui.note(
                "仅添加当前用户的 SSL 信任（不使用 sudo），完成后请重启浏览器生效。"
            )
            ui.bar()
        else:
            print(f"证书路径：{item.path}")
            print(f"核对码：{item.short_code}")
            print(f"SHA-256：{item.fingerprint}")
        if not ui.confirm(
            "确认指纹无误并将该根证书加入当前用户 SSL 信任？", default=False
        ):
            raise KeyboardInterrupt
        res = subprocess.run(
            [
                "/usr/bin/security",
                "add-trusted-cert",
                "-r",
                "trustRoot",
                "-p",
                "ssl",
                "-k",
                str(keychain),
                str(item.path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
            raise RuntimeError(f"添加钥匙串信任失败：{detail}")
        verify_url = f"https://127.0.0.1:{db.lan_port()}/healthz"
        check = subprocess.run(
            ["/usr/bin/curl", "--noproxy", "*", "-fsS", verify_url],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        verified = check.returncode == 0
        if ui.styled:
            if verified:
                ui.ok(f"已添加信任并通过严格 HTTPS 校验：{verify_url}")
            else:
                ui.warn(
                    f"已添加钥匙串信任，但 {verify_url} 校验未通过（请确认 BugPilot Caddy 已启动）"
                )
            ui.note("请完全退出并重新打开浏览器以使新信任生效。")
            ui.end()
        else:
            print(
                "已添加信任并通过 HTTPS 校验。"
                if verified
                else "已添加信任，但本机 HTTPS 校验未通过，请检查服务状态。"
            )
        return 0 if verified else 1

    item = cert.load_root_cert()
    if as_json:
        if item is None:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "available": False,
                        "loopback_only": loopback_only,
                        "setup_url": setup_url,
                        "error": "局域网根证书尚未生成，请先启动 BugPilot 服务",
                    },
                    ensure_ascii=False,
                )
            )
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "available": True,
                    "loopback_only": loopback_only,
                    "path": str(item.path),
                    "subject": item.subject,
                    "not_before": item.not_before,
                    "not_after": item.not_after,
                    "sha256": item.sha256,
                    "fingerprint": item.fingerprint,
                    "short_code": item.short_code,
                    "setup_url": setup_url,
                    "mac_command": cert.mac_trust_command(base_url, item.sha256),
                    "windows_command": cert.windows_trust_command(
                        base_url, item.sha256
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 0

    if item is None:
        raise cert.CertUnavailableError(
            "局域网根证书尚未生成或不可读，请先启动 BugPilot 服务（bugpilot start）"
        )

    validity = (
        f"{item.not_before} 至 {item.not_after}"
        if item.not_before and item.not_after
        else "长期有效"
    )
    if ui.styled:
        ui.banner("局域网根证书与设备安装", item.short_code)
        ui.kv("引导页", setup_url, label_width=10)
        ui.kv("核对码", item.short_code, label_width=10)
        ui.kv("SHA-256", item.fingerprint, label_width=10)
        ui.kv("证书主体", item.subject, label_width=10)
        ui.kv("有效期", validity, label_width=10)
        ui.kv("证书路径", shorten_path(str(item.path)), label_width=10)
        if loopback_only:
            ui.warn(_LOOPBACK_HINT)
        else:
            ui.note(
                "手机或其他电脑打开上方引导页（首次遇浏览器不安全提示，点「显示详细信息→访问此网站」或「高级→继续前往」即可进入），按平台提示安装一次即可免告警预览。"
            )
        ui.note(
            "本机快捷信任：bugpilot cert trust-mac ｜ 离线导出文件：bugpilot cert export"
        )
        ui.end()
    else:
        print(f"引导页：{setup_url}")
        print(f"核对码：{item.short_code}")
        print(f"SHA-256：{item.fingerprint}")
        print(f"证书主体：{item.subject}")
        print(f"有效期：{validity}")
        print(f"证书路径：{item.path}")
    if not getattr(args, "no_qr", False) and not loopback_only:
        print()
        _print_ascii_qr(setup_url)
    return 0


def _show_projects_command(ui: UI) -> int:
    with db.connect() as conn:
        items = _list_all_projects(conn)
    if not ui.styled:
        for info in items:
            show(info, ui=ui)
        return 0
    ui.banner("本机项目", f"共 {len(items)} 个")
    if not items:
        ui.note("还没有登记任何项目。进入 Git 仓库目录运行 bugpilot init 即可登记。")
        ui.end()
        return 0
    for info in items:
        show(info, ui=ui, compact=True)
    ui.end()
    if ui.raw_tty:
        action = ui.select(
            "下一步操作",
            [
                Option("pick", "选择项目执行操作", "打开 / 详情 / 立即运行 / 启停"),
                Option("exit", "退出", "返回终端"),
            ],
            allow_cancel=True,
        )
        if action == "pick":
            with db.connect() as conn:
                chosen = _pick_project(conn, ui, "选择要操作的项目")
            if chosen is not None:
                show(chosen, ui=ui)
                ui.end()
                _project_followup(chosen, ui)
    return 0


def _show_admin_command(ui: UI) -> int:
    name, code = db.admin_identity()
    if not ui.styled:
        if code:
            print(f"{name}：{code}")
        else:
            print("管理员邀请码尚未记录。" + _admin_hint())
        return 0
    ui.banner("管理员身份与邀请码")
    if not code:
        ui.warn("管理员邀请码尚未记录。")
        ui.note(_admin_hint())
        ui.end()
        return 0
    ui.kv("管理员", ui.bold(name), label_width=10)
    ui.kv("邀请码", ui.brand_tag(code), label_width=10)
    ui.note("请妥善保管，切勿发给模型或对外泄露。")
    ui.end()
    if ui.raw_tty:
        action = ui.select(
            "下一步操作",
            [
                Option("copy", "复制管理员邀请码到剪贴板", "使用 pbcopy"),
                Option("exit", "退出", "返回终端"),
            ],
            allow_cancel=True,
        )
        if action == "copy":
            ui.copy_action("管理员邀请码", code)
    return 0


def _rotate_admin_code(ui: UI) -> int:
    rotate = db.has_admin()
    if rotate:
        if not ui.can_confirm:
            raise ValueError(
                "管理员已存在，请用 bugpilot admin 查看，换码须在交互终端确认"
            )
        ui.note("查看现有码请运行 bugpilot admin。换码会立即撤销旧码和所有管理员会话。")
        if not ui.confirm("确认轮换管理员码？", default=False):
            raise KeyboardInterrupt
    code = db.admin_code(rotate=rotate)
    if not ui.styled:
        print(code)
        return 0
    ui.banner("已生成新管理员邀请码")
    ui.kv("新邀请码", ui.brand_tag(code), label_width=10)
    if rotate:
        ui.warn("旧管理员邀请码与所有已登录管理员会话均已失效。")
    ui.end()
    if ui.raw_tty:
        action = ui.select(
            "下一步操作",
            [
                Option("copy", "复制新邀请码到剪贴板", "使用 pbcopy"),
                Option("exit", "退出", "返回终端"),
            ],
            allow_cancel=True,
        )
        if action == "copy":
            ui.copy_action("管理员邀请码", code)
    return 0


def _local_project_link(pid: str) -> tuple[str, str]:
    local = f"{db.lan_url()}/p/{pid}"
    local_label = (
        "仅本机链接" if local.startswith("https://127.0.0.1:") else "局域网链接"
    )
    return local_label, local


def _format_member_invite(
    project: str,
    pid: str,
    access: str,
    cloud_host: str,
    email: str,
    code: str,
) -> str:
    local_label, local = _local_project_link(pid)
    lines = [project, f"{local_label}：{local}"]
    if access == "both" and cloud_host and email:
        lines.append(f"外网链接：https://{cloud_host}/p/{pid}")
        lines.append(f"外网登录邮箱：{email}")
    lines.append(f"邀请码：{code}")
    return "\n".join(lines)


def _format_project_members_invite(
    project: str,
    pid: str,
    access: str,
    cloud_host: str,
    members: list[tuple[str, str, str]],
) -> str:
    local_label, local = _local_project_link(pid)
    has_external = bool(
        access == "both" and cloud_host and any(email for _, email, _ in members)
    )
    lines = [project, f"{local_label}：{local}"]
    if has_external:
        lines.append(f"外网链接：https://{cloud_host}/p/{pid}")
    lines.append("成员邀请码：")
    for name, email, code in members:
        if email:
            who = email
        elif has_external:
            who = f"{name}（仅局域网）"
        else:
            who = name
        lines.append(f"- {who}：{code}")
    return "\n".join(lines)


def _format_all_members_invite(
    project_groups: list[tuple[str, str, str, list[tuple[str, str, str]]]],
    cloud_host: str,
) -> str:
    return "\n\n".join(
        _format_project_members_invite(project, pid, access, cloud_host, members)
        for pid, project, access, members in project_groups
    )


def _show_member_codes_command(ui: UI) -> int:
    with db.connect() as conn:
        cloud = db.cloud(conn)
        cloud_host = cloud.hostname if cloud else ""
        rows = conn.execute(
            "SELECT p.id AS pid, p.name AS project, p.access AS access,"
            " u.name AS name, u.email AS email, u.code AS code"
            " FROM members m JOIN projects p ON p.id=m.project_id"
            " JOIN users u ON u.id=m.user_id ORDER BY p.id, u.id"
        ).fetchall()
    if not ui.styled:
        if not rows:
            print("还没有受邀成员。在项目设置的「成员与邀请」里生成邀请码。")
            return 0
        for row in rows:
            who = row["name"] + (f"（{row['email']}）" if row["email"] else "")
            if row["code"]:
                print(f"{row['project']} · {who}：{row['code']}")
            else:
                print(f"{row['project']} · {who}：邀请码需重置后可见")
        return 0

    ui.banner("项目成员邀请码", f"共 {len(rows)} 条")
    if not rows:
        ui.note("还没有受邀成员。在网页项目设置的「成员与邀请」里生成邀请码。")
        ui.end()
        return 0

    grouped: dict[str, list] = {}
    for row in rows:
        key = f"{row['pid']}  {row['project']}"
        grouped.setdefault(key, []).append(row)
    copyable: list[tuple[str, str, str]] = []
    copyable_projects: list[tuple[str, str, str, list[tuple[str, str, str]]]] = []
    for header, members in grouped.items():
        ui.section(header)
        project_members: list[tuple[str, str, str]] = []
        for row in members:
            who = row["name"] + (
                f" {ui.dim(f'({row['email']})')}" if row["email"] else ""
            )
            if row["code"]:
                code_display = ui.yellow(ui.bold(row["code"]))
                has_external = bool(
                    row["access"] == "both" and cloud_host and row["email"]
                )
                if has_external:
                    hint = f"{row['email']} · 局域网+外网"
                elif row["email"]:
                    hint = f"{row['email']} · 仅局域网"
                else:
                    hint = "仅局域网"
                invite_text = _format_member_invite(
                    row["project"],
                    row["pid"],
                    row["access"],
                    cloud_host,
                    row["email"],
                    row["code"],
                )
                copyable.append(
                    (f"{row['project']} · {row['name']}", hint, invite_text)
                )
                project_members.append((row["name"], row["email"], row["code"]))
            else:
                code_display = ui.dim("需重置后可见")
            ui.bar(f"{pad(who, 28)}  {code_display}")
        if project_members:
            first = members[0]
            copyable_projects.append(
                (first["pid"], first["project"], first["access"], project_members)
            )
    ui.end()

    if ui.raw_tty and copyable:
        copy_all_hint = (
            f"共用访问链接与成员邀请码 · 共 {len(copyable)} 位成员"
            if len(copyable_projects) == 1
            else f"按项目或全部复制 · 共 {len(copyable_projects)} 个项目 / {len(copyable)} 位成员"
        )
        action = ui.select(
            "下一步操作",
            [
                Option(
                    "copy",
                    "复制某位成员的邀请信息到剪贴板",
                    f"含访问链接与邀请码 · 共 {len(copyable)} 个",
                ),
                Option(
                    "copy_all",
                    "复制全部成员邀请列表到剪贴板",
                    copy_all_hint,
                ),
                Option("exit", "退出", "返回终端"),
            ],
            allow_cancel=True,
        )
        if action == "copy":
            selected: tuple[str, str, str] | None = None
            if len(copyable) == 1:
                selected = copyable[0]
            else:
                picked = ui.select(
                    "选择要复制邀请信息的成员",
                    [
                        Option(str(idx), label, hint)
                        for idx, (label, hint, _) in enumerate(copyable)
                    ],
                    allow_cancel=True,
                )
                if picked is not None:
                    selected = copyable[int(picked)]
            if selected is not None:
                label, _, invite_text = selected
                ui.copy_action(f" {label} 的邀请信息", invite_text)
                if binding_stale():
                    ui.warn(
                        "当前局域网地址已失效，建议先运行 bugpilot restart 更新后再发送给成员。"
                    )
        elif action == "copy_all":
            copy_label: str | None = None
            copy_text: str | None = None
            if len(copyable_projects) == 1:
                pid, project, access, project_members = copyable_projects[0]
                copy_label = (
                    f" {project} 全部成员邀请列表（共 {len(project_members)} 人）"
                )
                copy_text = _format_project_members_invite(
                    project, pid, access, cloud_host, project_members
                )
            else:
                scope_options = [
                    Option(
                        "all",
                        "全部项目",
                        f"共 {len(copyable_projects)} 个项目 · {len(copyable)} 位成员",
                    ),
                    *[
                        Option(
                            str(idx),
                            f"{pid}  {project}",
                            f"{len(project_members)} 位成员",
                        )
                        for idx, (pid, project, _, project_members) in enumerate(
                            copyable_projects
                        )
                    ],
                ]
                picked_scope = ui.select(
                    "选择要复制的项目范围",
                    scope_options,
                    allow_cancel=True,
                )
                if picked_scope == "all":
                    copy_label = (
                        f"全部项目成员邀请列表（共 {len(copyable_projects)} 个项目 /"
                        f" {len(copyable)} 人）"
                    )
                    copy_text = _format_all_members_invite(
                        copyable_projects, cloud_host
                    )
                elif picked_scope is not None:
                    pid, project, access, project_members = copyable_projects[
                        int(picked_scope)
                    ]
                    copy_label = (
                        f" {project} 全部成员邀请列表（共 {len(project_members)} 人）"
                    )
                    copy_text = _format_project_members_invite(
                        project, pid, access, cloud_host, project_members
                    )
            if copy_label is not None and copy_text is not None:
                ui.copy_action(copy_label, copy_text)
                if binding_stale():
                    ui.warn(
                        "当前局域网地址已失效，建议先运行 bugpilot restart 更新后再发送给成员。"
                    )
    return 0


def _try_current_project(conn: sqlite3.Connection) -> Project | None:
    try:
        return db.project(conn, projects.find(conn, None))
    except ValueError:
        return None


def _cwd_is_git_repo() -> bool:
    from .detect import _git_root

    try:
        _git_root(Path.cwd())
        return True
    except ValueError:
        return False


def home_menu(ui: UI) -> int:
    """Interactive command hub when `bugpilot` is invoked with no subcommand."""
    if not ui.interactive:
        sys.stdout.write(format_root_help(ui))
        return 0

    db.setup()
    with db.connect() as conn:
        current = _try_current_project(conn)
        all_projects = _list_all_projects(conn)

    ui.banner("BugPilot", f"v{__version__} · 提报 · Agent 修复 · 复测")
    if current:
        lamp = (
            ui.lamp("Agent 已启用", "green")
            if current.enabled
            else ui.lamp("Agent 暂停", "dim")
        )
        counts = (
            f"  {ui.dim('·')}  {ui.format_counts(current.counts)}"
            if current.counts
            else ""
        )
        ui.bar(
            f"{ui.dim('当前目录')}  {ui.bold(current.name)} ({current.id})  {lamp}{counts}"
        )
    else:
        ui.bar(
            f"{ui.dim('已登记项目')}  {len(all_projects)} 个  {ui.dim('·')}  {shorten_path(Path.cwd())}"
        )
    ui.bar()

    options: list[Option] = []
    if current:
        options.append(
            Option("open_cur", f"打开当前项目页面 ({current.id})", current.url)
        )
        options.append(
            Option(
                "init_cur",
                "一站式配置向导：补齐测试与多端预览 (init)",
                "自动检查工具链、沙箱自动化测试与 Android / iOS / 微信预览绑定",
            )
        )
        options.append(
            Option("status_cur", "查看当前项目详情 (status)", "仓库、分支与状态统计")
        )
        if current.enabled:
            options.append(
                Option("run_cur", "立即执行当前项目队列 (run)", "扫描并领取待处理 Bug")
            )
    elif _cwd_is_git_repo():
        options.append(
            Option(
                "init_cur",
                "一站式接入当前 Git 仓库到 BugPilot (init)",
                shorten_path(Path.cwd()),
            )
        )

    if all_projects:
        options.append(
            Option(
                "open_pick", "打开其他项目页面", f"从 {len(all_projects)} 个项目中选择"
            )
        )
    options.append(
        Option("projects", "查看所有本机项目 (projects)", f"共 {len(all_projects)} 个")
    )
    if all_projects:
        options.append(
            Option(
                "previews",
                "构建预览（微信 / Android / iOS / 静态）",
                "交互向导配置或查看项目构建预览",
            )
        )
        options.append(
            Option(
                "guide",
                "开发规范与沙箱测试验证 (guide)",
                "查看托管开发规范、工具链兜底或实测验证命令",
            )
        )
        options.append(
            Option(
                "clean",
                "清理历史隔离工作树 (clean)",
                "安全释放已关闭问题的历史 worktrees 磁盘空间",
            )
        )
        options.append(
            Option(
                "remove_proj",
                "移除已登记项目 (remove)",
                "清理本机项目登记与受管产物，不改动原 Git 仓库",
            )
        )
    options.append(
        Option(
            "connect",
            "接入外部 AI 助手插件 (connect)",
            "同步 Skill + MCP 到本机助手或导出跨平台插件包",
        )
    )
    options.append(
        Option(
            "cert_domain",
            "局域网证书与自有域名 (cert / domain)",
            "扫码安装根证书或配置 Let's Encrypt 真实证书",
        )
    )
    options.append(Option("log", "查看运行日志 (log)", "从最近运行记录中选择"))
    options.append(Option("doctor", "系统体检 (doctor)", "检查服务、Pi、证书与隧道"))
    options.append(
        Option("codes", "查看邀请码 (admin / code)", "管理员与项目成员邀请码")
    )
    options.append(
        Option("service", "后台服务管理", "启动 / 重启 / 停止 BugPilot 服务")
    )
    options.append(
        Option("help", "查看全部命令帮助 (--help)", "按类别列出所有 CLI 子命令")
    )
    options.append(Option("exit", "退出", "返回终端"))

    choice = ui.select("你想做什么？", options, allow_cancel=True)
    if choice in (None, "exit"):
        ui.end()
        return 0
    ui.write()

    if choice == "open_cur" and current:
        show(current, qr=True, ui=ui)
        _open_project(current, ui)
        ui.end()
        return 0
    if choice == "status_cur" and current:
        show(current, ui=ui)
        ui.end()
        _project_followup(current, ui)
        return 0
    if choice == "run_cur" and current:
        return _run_project_queue(current, ui)
    if choice == "init_cur":
        init_project(
            argparse.Namespace(
                path=None,
                repo=[],
                name=None,
                access=None,
                branch=None,
                auto_merge=None,
                allow_model_data=False,
                allow_shared_repo=False,
                expect_registration=None,
                as_json=False,
                no_input=False,
                plain=False,
            ),
            ui=ui,
        )
        return 0
    if choice == "open_pick":
        with db.connect() as conn:
            chosen = _pick_project(conn, ui, "选择要打开的项目")
        if chosen is None:
            return 0
        show(chosen, qr=True, ui=ui)
        _open_project(chosen, ui)
        ui.end()
        return 0
    if choice == "projects":
        return _show_projects_command(ui)
    if choice == "remove_proj":
        return _remove_project_command(
            argparse.Namespace(project_id=None, project=None, yes=False, as_json=False),
            ui,
        )
    if choice == "clean":
        return _clean_worktrees_command(
            argparse.Namespace(
                project=current.id if current else None,
                branches=False,
                dry_run=False,
                yes=False,
                as_json=False,
            ),
            ui,
        )
    if choice == "guide":
        target_id = current.id if current else None
        if not target_id:
            with db.connect() as conn:
                chosen = _pick_project(conn, ui, "选择要查看规范的项目")
            if chosen is None:
                return 0
            target_id = chosen.id
        return _run_guide_cli(
            argparse.Namespace(
                guide_action="show", project=target_id, repo=None, as_json=False
            ),
            ui,
        )
    if choice == "connect":
        sub = ui.select(
            "外部 AI 助手插件管理",
            [
                Option(
                    "sync",
                    "同步插件到本机 AI 助手 (bugpilot connect)",
                    "空格勾选 Antigravity / Claude Code / Cursor / Z Code / MiniMax Code 等",
                ),
                Option(
                    "list",
                    "查看本机 AI 助手检测与安装状态 (connect list)",
                    "列出全部 13 类助手路径与状态",
                ),
                Option(
                    "export",
                    "导出跨平台脱敏插件包 (connect export)",
                    "生成供 Windows / Linux / 其他 Mac 使用的 .zip 包",
                ),
                Option(
                    "uninstall",
                    "从本机 AI 助手移除受管插件 (connect uninstall)",
                    "仅移除 BugPilot 受管条目，不改动其他 MCP 配置",
                ),
            ],
            allow_cancel=True,
        )
        if sub is None:
            return 0
        if sub == "sync":
            return _run_connect_cli(
                argparse.Namespace(
                    connect_action=None,
                    agent=[],
                    all_detected=False,
                    path=None,
                    as_json=False,
                ),
                ui,
            )
        if sub == "list":
            return _run_connect_cli(
                argparse.Namespace(connect_action="list", as_json=False), ui
            )
        if sub == "export":
            dest = (
                ui.text_input(
                    "导出文件路径",
                    default="bugpilot-agent-plugin.zip",
                    allow_cancel=True,
                )
                or ""
            ).strip()
            if not dest:
                return 0
            return _run_connect_cli(
                argparse.Namespace(
                    connect_action="export", target=Path(dest), url="", as_json=False
                ),
                ui,
            )
        if sub == "uninstall":
            return _run_connect_cli(
                argparse.Namespace(
                    connect_action="uninstall",
                    agent=[],
                    all_detected=False,
                    path=None,
                    as_json=False,
                ),
                ui,
            )
        return 0
    if choice == "cert_domain":
        sub = ui.select(
            "局域网 HTTPS 证书与自有域名",
            [
                Option(
                    "cert_show",
                    "展示局域网根证书指纹与手机扫码引导 (cert)",
                    "打印 /cert 引导页二维码与核对码",
                ),
                Option(
                    "cert_trust",
                    "信任本机当前用户登录钥匙串 (cert trust-mac)",
                    "免 sudo 消除本机浏览器安全警告",
                ),
                Option(
                    "domain_set",
                    "配置局域网自有域名真证书 (domain set)",
                    "阿里云 / Cloudflare DNS-01 自动签发 Let's Encrypt 证书，手机免装根证书",
                ),
                Option(
                    "domain_show",
                    "查看自有域名真证书状态 (domain show)",
                    "查看域名、服务商与剩余有效期",
                ),
            ],
            allow_cancel=True,
        )
        if sub == "cert_show":
            return _run_cert_cli(
                argparse.Namespace(cert_action="show", as_json=False, no_qr=False), ui
            )
        if sub == "cert_trust":
            return _run_cert_cli(
                argparse.Namespace(cert_action="trust-mac", as_json=False), ui
            )
        if sub == "domain_set":
            return _run_domain_cli(
                argparse.Namespace(
                    domain_action="set",
                    provider=None,
                    hostname=None,
                    email="",
                    ip="",
                    as_json=False,
                ),
                ui,
            )
        if sub == "domain_show":
            return _run_domain_cli(
                argparse.Namespace(domain_action="show", as_json=False), ui
            )
        return 0
    if choice == "previews":
        target_id = current.id if current else None
        if not target_id:
            with db.connect() as conn:
                chosen = _pick_project(conn, ui, "选择要操作的项目")
            if chosen is None:
                return 0
            target_id = chosen.id
        return _launch_preview_menu(target_id, ui)
    if choice == "log":
        from .runlog import run_log

        return run_log(argparse.Namespace(run=None, follow=False, pick=True), ui=ui)
    if choice == "doctor":
        return doctor(ui=ui)
    if choice == "codes":
        sub = ui.select(
            "查看哪类邀请码？",
            [
                Option("admin", "管理员邀请码 (admin)", "当前管理员名字与邀请码"),
                Option("code", "项目成员邀请码 (code)", "按项目查看受邀成员邀请码"),
                Option(
                    "rotate", "轮换管理员邀请码 (admin-code)", "生成新码并撤销旧会话"
                ),
            ],
            allow_cancel=True,
        )
        if sub == "admin":
            return _show_admin_command(ui)
        if sub == "code":
            return _show_member_codes_command(ui)
        if sub == "rotate":
            return _rotate_admin_code(ui)
        return 0
    if choice == "service":
        svc = ui.select(
            "选择服务操作",
            [
                Option("start", "启动后台服务 (start)", "启动本地服务并检查外网隧道"),
                Option(
                    "restart", "重启后台服务 (restart)", "重启服务并按需重绑局域网地址"
                ),
                Option("stop", "停止全部后台服务 (stop)", "停止服务，保留全部数据"),
            ],
            allow_cancel=True,
        )
        if svc in ("start", "restart", "stop"):
            return service_command(svc)
        return 0
    if choice == "help":
        sys.stdout.write(format_root_help(ui))
        return 0
    return 0


def _parse_toolchain_pairs(pairs: list[str]) -> dict[str, str]:
    updates: dict[str, str] = {}
    for item in pairs:
        if "=" not in item:
            raise ValueError(
                f"--toolchain 格式须为 TOOL=VERSION（如 node=18.20.8）：{item}"
            )
        key, val = item.split("=", 1)
        key = key.strip().lower()
        if not key:
            raise ValueError(f"--toolchain 缺少工具名：{item}")
        updates[key] = val.strip()
    return updates


def _render_guide_report(
    report: dict, ui: UI, *, as_json: bool, show_body: bool = False
) -> None:
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    pid = report["project_id"]
    pname = report["project_name"]
    if not ui.styled:
        print(f"{pid}  {pname}")
        for item in report["repositories"]:
            src = item["effective_source"]
            if src == "repository":
                label = "主分支规范：" + "、".join(item["baseline_files"])
            elif src == "managed":
                label = f"BugPilot 内部规范（{item['managed_length']} 字符）"
            else:
                label = "未配置开发规范"
            print(
                f"  {item['name']} ({item['path']}) @ {item['baseline_branch'] or '无基线'} · {label}"
            )
            if item["toolchains"]:
                tc = "、".join(
                    f"{k}={v}" for k, v in sorted(item["toolchains"].items())
                )
                print(f"    工具链兜底：{tc}")
            for note in item["notes"]:
                print(f"    提示：{note}")
            if show_body and item["managed_content"]:
                print("    --- 内部规范正文 ---")
                for line in item["managed_content"].rstrip("\n").splitlines():
                    print(f"    {line}")
        return

    ui.banner("项目开发规范", f"{pid} · {pname}")
    for item in report["repositories"]:
        ui.section(
            f"{item['name']}  @ {item['baseline_branch'] or '无基线'}",
            shorten_path(Path(item["path"])),
        )
        src = item["effective_source"]
        if src == "repository":
            ui.kv(
                "生效来源",
                ui.green("仓库主分支规范（" + "、".join(item["baseline_files"]) + "）"),
                status="ok",
                label_width=12,
            )
        elif src == "managed":
            ui.kv(
                "生效来源",
                ui.green(f"BugPilot 内部托管规范（{item['managed_length']} 字符）"),
                status="ok",
                label_width=12,
            )
        else:
            ui.kv("生效来源", ui.yellow("未配置"), status="warn", label_width=12)
        if item["managed_configured"]:
            updated = item["managed_updated_at"].replace("T", " ")[:19]
            state_txt = "生效中" if item["managed_active"] else "休眠（主分支已有规范）"
            ui.kv("内部规范", f"{state_txt} · 更新于 {updated}", label_width=12)
        if item["toolchains"]:
            tc = "、".join(f"{k}={v}" for k, v in sorted(item["toolchains"].items()))
            ui.kv("工具链兜底", tc, status="ok", label_width=12)
        for note in item["notes"]:
            ui.note(note)
        if show_body and item["managed_content"]:
            ui.bar()
            for line in item["managed_content"].rstrip("\n").splitlines():
                ui.bar(line)
    ui.end()


def _run_guide_cli(args: argparse.Namespace, ui: UI) -> int:
    from . import guides

    action = args.guide_action
    as_json = bool(getattr(args, "as_json", False))
    requested_pid = getattr(args, "project", None)
    repo_sel = getattr(args, "repo", None)

    with db.connect() as conn:
        pid = (
            projects.find(conn, requested_pid)["id"]
            if as_json
            else resolve_project_id(
                conn, requested_pid, ui, prompt_title="选择要管理开发规范的项目"
            )
        )

    if action == "show":
        report = guides.project_guides_report(pid, repo_selector=repo_sel)
        _render_guide_report(report, ui, as_json=as_json, show_body=True)
        return 0

    if action == "set":
        content: str | None = None
        if getattr(args, "stdin", False):
            content = sys.stdin.read()
        elif getattr(args, "file", None) is not None:
            file_path = Path(args.file).expanduser()
            if not file_path.is_file():
                raise ValueError(f"找不到指定的规范文件：{file_path}")
            raw_bytes = file_path.read_bytes()
            if len(raw_bytes) > guides.MAX_GUIDE_CHARS * 4 + 1024:
                raise ValueError(
                    f"规范文件过大，请精简至 {guides.MAX_GUIDE_CHARS} 字符以内"
                )
            try:
                content = raw_bytes.decode("utf-8-sig")
            except UnicodeDecodeError as exc:
                raise ValueError("规范文件必须是有效的 UTF-8 文本") from exc
        tc_updates = _parse_toolchain_pairs(list(getattr(args, "toolchain", []) or []))
        report = guides.save_repo_guide(
            pid,
            repo_selector=repo_sel,
            content=content,
            toolchain_updates=tc_updates,
            clear_toolchains=bool(getattr(args, "clear_toolchains", False)),
        )
        _render_guide_report(report, ui, as_json=as_json, show_body=False)
        return 0

    if action == "remove":
        report = guides.remove_repo_guide(
            pid,
            repo_selector=repo_sel,
            keep_toolchains=bool(getattr(args, "keep_toolchains", False)),
        )
        _render_guide_report(report, ui, as_json=as_json, show_body=False)
        return 0

    if action == "export":
        report = guides.project_guides_report(pid, repo_selector=repo_sel)
        items = report["repositories"]
        if len(items) != 1:
            names = "、".join(r["name"] for r in items)
            raise ValueError(f"多仓库项目导出请用 --repo 指定仓库（可选：{names}）")
        body = items[0]["managed_content"]
        if not body:
            raise ValueError(f"仓库 {items[0]['name']} 尚未配置 BugPilot 内部托管规范")
        output_path: Path | None = getattr(args, "output", None)
        if output_path is None:
            sys.stdout.write(body if body.endswith("\n") else body + "\n")
            return 0
        dest = output_path.expanduser()
        if dest.exists() and not getattr(args, "force", False):
            raise ValueError(f"目标文件已存在：{dest}（如需覆盖请显式添加 --force）")
        if dest.is_symlink():
            raise ValueError(f"拒绝写入符号链接路径：{dest}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body if body.endswith("\n") else body + "\n", encoding="utf-8")
        if ui.styled:
            ui.banner("已导出开发规范", f"{pid} · {items[0]['name']}")
            ui.ok(f"已写入 {shorten_path(dest)}")
            ui.end()
        else:
            print(f"已导出至 {dest}")
        return 0

    if action == "verify":
        explicit_cmd = (getattr(args, "command", None) or "").strip()
        rem = list(getattr(args, "verify_argv", []) or [])
        if rem and rem[0] == "--":
            rem = rem[1:]
        if explicit_cmd and rem:
            raise ValueError("请勿同时使用 --command 与位置命令参数")
        if explicit_cmd:
            cmd_str = explicit_cmd
        elif len(rem) == 1:
            cmd_str = rem[0].strip()
        elif rem:
            cmd_str = shlex.join(rem)
        else:
            raise ValueError(
                "请通过 --command '<命令>' 或 `-- <命令...>` 指定要验证的命令"
            )

        if ui.styled and not as_json:
            with ui.spinner(f"正在隔离沙箱快照中验证 {pid}：{cmd_str}"):
                result = guides.verify_in_sandbox(
                    pid,
                    cmd_str,
                    repo_selector=repo_sel,
                    timeout=int(getattr(args, "timeout", 300)),
                )
        else:
            result = guides.verify_in_sandbox(
                pid,
                cmd_str,
                repo_selector=repo_sel,
                timeout=int(getattr(args, "timeout", 300)),
            )

        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ok"] else 1

        if not ui.styled:
            state = (
                "通过"
                if result["ok"]
                else (
                    "超时"
                    if result["timed_out"]
                    else f"失败 (exit {result['exit_code']})"
                )
            )
            print(
                f"{result['project_id']} · {result['repo']} @ {result['branch']} · 沙箱验证{state} ({result['duration_seconds']}s)"
            )
            if result["output"]:
                print(result["output"].rstrip("\n"))
            return 0 if result["ok"] else 1

        ui.banner(
            "隔离沙箱验证结果",
            f"{result['project_id']} · {result['repo']} @ {result['branch']}",
        )
        ui.kv("执行命令", str(result["command"]), label_width=12)
        if result["ok"]:
            ui.kv(
                "结果",
                ui.green(f"通过（{result['duration_seconds']}s）"),
                status="ok",
                label_width=12,
            )
        elif result["timed_out"]:
            ui.kv(
                "结果",
                ui.red(f"超时（>{args.timeout}s）"),
                status="err",
                label_width=12,
            )
        else:
            ui.kv(
                "结果",
                ui.red(
                    f"退出码 {result['exit_code']}（{result['duration_seconds']}s）"
                ),
                status="err",
                label_width=12,
            )
        if result["output"]:
            ui.section("命令输出（尾部脱敏快照）")
            for line in str(result["output"]).rstrip("\n").splitlines():
                ui.bar(line)
        ui.end()
        return 0 if result["ok"] else 1

    return 1


def _run_notify_cli(args: argparse.Namespace, ui: UI) -> int:
    from . import notify

    if getattr(args, "drain", False):
        notify.drain()
        return 0
    action = getattr(args, "notify_action", None) or "status"
    if action == "status":
        with db.connect() as conn:
            st = notify.status(conn, probe=True)
        print(f"全局开关：{'已开启' if st.enabled else '未开启'}")
        print(
            f"wecom-cli：{'就绪' if st.cli_ready else '未就绪'}"
            + (f"（{st.cli_version}）" if st.cli_version else "")
        )
        print(
            f"授权状态：{'已授权' if st.auth_ready else '未就绪'}（{st.auth_detail}）"
        )
        admin_disp = (
            f"{st.admin_wecom_name or st.admin_wecom_userid} ({st.admin_wecom_userid})"
            if st.admin_wecom_userid
            else "未绑定"
        )
        print(f"管理员企业微信：{admin_disp}")
        print(
            f"派发统计：待发 {st.queued} · 近 24h 成功 {st.sent_24h} · 近 24h 失败 {st.failed_24h}"
        )
        if st.last_error:
            print(f"最近错误：{st.last_error}")
        print(
            f"企业邮箱通知：{'已开启' if st.mail_enabled else '未开启'}"
            f" · 待发 {st.mail_queued} · 近 24h 成功 {st.mail_sent_24h}"
            f" · 近 24h 失败 {st.mail_failed_24h}"
        )
        if st.mail_last_error:
            print(f"邮件最近错误：{st.mail_last_error}")
        return 0
    if action in {"enable", "disable"}:
        enabled = action == "enable"
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, enabled)
        print("已开启全局企业微信通知。" if enabled else "已关闭全局企业微信通知。")
        return 0
    if action == "search":
        users = notify.search_users(args.keyword)
        if not users:
            print("未搜索到匹配的企业微信成员。")
            return 0
        for item in users:
            dept = f" · {'/'.join(item.departments)}" if item.departments else ""
            alias = f" ({item.alias})" if item.alias else ""
            print(f"{item.name}{alias}{dept}\t{item.userid}")
        return 0
    if action == "sessions":
        sessions = notify.list_sessions()
        if not sessions:
            print("机器人暂无最近活跃会话；请先在企业微信里给机器人发一条消息。")
            return 0
        for item in sessions:
            kind = "群聊" if item.chat_type == "group" else "单聊"
            print(f"[{kind}] {item.chat_name}\t{item.chat_id}\t{item.last_msg_time}")
        return 0
    if action == "test":
        msg = notify.send_test(args.chat_id)
        print(msg)
        return 0
    if action == "bind":
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT u.id, u.name, u.email, u.admin, "
                "coalesce(w.wecom_userid,'') AS wecom_userid, "
                "coalesce(w.wecom_name,'') AS wecom_name "
                "FROM users u LEFT JOIN user_wecom w ON w.user_id=u.id "
                "ORDER BY u.admin DESC, u.id"
            ).fetchall()
        if not rows:
            print("当前没有可绑定的用户。")
            return 0
        options = [
            Option(
                str(r["id"]),
                f"{'管理员' if r['admin'] else '成员'}：{r['name']}",
                f"已绑定：{r['wecom_name'] or r['wecom_userid']}"
                if r["wecom_userid"]
                else "未绑定",
            )
            for r in rows
        ]
        chosen_id = ui.select("选择要绑定企业微信的用户", options, allow_cancel=True)
        if not chosen_id:
            return 0
        target_row = next(r for r in rows if str(r["id"]) == chosen_id)
        default_kw = target_row["name"] if not target_row["admin"] else ""
        keyword = (
            input(
                f"输入企业微信姓名/别名搜索关键词（回车默认 {default_kw or '跳过'}）："
            ).strip()
            or default_kw
        )
        if not keyword:
            print("已取消。")
            return 0
        candidates = notify.search_users(keyword)
        if not candidates:
            print("未搜索到匹配的企业微信成员。")
            return 1
        pick_opts = [
            Option(
                c.userid,
                c.name + (f" ({c.alias})" if c.alias else ""),
                "/".join(c.departments) or c.email or c.userid,
            )
            for c in candidates
        ]
        wecom_uid = ui.select("选择对应的企业微信成员", pick_opts, allow_cancel=True)
        if not wecom_uid:
            return 0
        picked = next(c for c in candidates if c.userid == wecom_uid)
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
                (target_row["id"], picked.userid, picked.name),
            )
        print(
            f"已将 {target_row['name']} 绑定到企业微信：{picked.name} ({picked.userid})"
        )
        if ui.confirm("是否立即发送一条测试消息验证？", default=True):
            print(notify.send_test(picked.userid, picked.name))
        return 0
    if action == "bind-group":
        with db.connect() as conn:
            pid = resolve_project_id(
                conn, args.project, ui, prompt_title="选择要绑定群聊的项目"
            )
        if args.clear:
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE project_notify SET wecom_chatid='', wecom_chat_name='' WHERE project_id=?",
                    (pid,),
                )
            print(f"已取消项目 {pid} 的企业微信群抄送。")
            return 0
        sessions = [s for s in notify.list_sessions() if s.chat_type == "group"]
        if not sessions:
            print(
                "未找到机器人最近的群聊会话；请先将机器人拉入项目群并在群里发一条消息。"
            )
            return 1
        pick_opts = [
            Option(s.chat_id, s.chat_name, s.last_msg_time or s.chat_id)
            for s in sessions
        ]
        chat_id = ui.select("选择要绑定的企业微信群", pick_opts, allow_cancel=True)
        if not chat_id:
            return 0
        picked = next(s for s in sessions if s.chat_id == chat_id)
        with db.connect(write=True) as conn:
            existing = conn.execute(
                "SELECT notify_events FROM project_notify WHERE project_id=?", (pid,)
            ).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO project_notify(project_id, wecom_chatid, wecom_chat_name, notify_events) "
                "VALUES(?,?,?,?)",
                (
                    pid,
                    picked.chat_id,
                    picked.chat_name,
                    existing["notify_events"] if existing else "",
                ),
            )
        print(f"已将项目 {pid} 绑定到群聊：{picked.chat_name} ({picked.chat_id})")
        if ui.confirm("是否立即向该群发送一条测试消息验证？", default=True):
            print(notify.send_test(picked.chat_id, picked.chat_name))
        return 0
    return 0


def _select_connect_targets(
    items: list[dict], ui: UI, *, for_uninstall: bool = False
) -> list[str] | None:
    """Interactive npx-style Space-to-toggle + Enter-to-confirm agent picker."""
    if for_uninstall:
        installed_items = [item for item in items if item["installed"]]
        if not installed_items:
            return []
        options = [
            Option(
                value=item["agent"],
                label=item["label"],
                hint=shorten_path(item["target"]),
            )
            for item in installed_items
        ]
        return ui.multiselect(
            "选择要移除 BugPilot 插件的 AI 助手",
            options,
            defaults=(),
            allow_cancel=True,
            hint="↑↓ 移动 · 空格 勾选 · a 全选 · Enter 确认 · Esc 取消",
        )

    any_detected = any(item["detected"] for item in items)
    ordered = sorted(items, key=lambda item: not item["detected"])
    options = []
    for item in ordered:
        short_target = shorten_path(item["target"])
        if item["installed"]:
            hint = f"已安装 · {short_target}"
        elif item["detected"]:
            hint = f"已检测到 · {short_target}"
        else:
            hint = f"未检测到 · {short_target}"
        options.append(
            Option(
                value=item["agent"],
                label=item["label"],
                hint=hint,
                disabled=any_detected and not item["detected"],
            )
        )
    return ui.multiselect(
        "选择要接入 BugPilot 插件的 AI 助手",
        options,
        defaults=(),
        allow_cancel=True,
        hint="↑↓ 移动 · 空格 勾选 · a 全选 · Enter 确认 · Esc 取消",
    )


def _run_connect_cli(args: argparse.Namespace, ui: UI) -> int:
    from . import agent_connect

    action = getattr(args, "connect_action", None)
    as_json = bool(getattr(args, "as_json", False))

    if action == "list":
        items = agent_connect.list_agents()
        payload = {"ok": True, "agents": items}
        if as_json:
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        ui.banner("本机 AI 助手插件状态", f"共支持 {len(items)} 类助手")
        for item in items:
            det = "已检测到" if item["detected"] else "未检测到"
            inst = " · 已安装 BugPilot 插件" if item["installed"] else ""
            ui.kv(item["label"], f"{det}{inst}（{shorten_path(item['target'])}）")
        ui.end()
        return 0

    if action == "export":
        res = agent_connect.export_portable_plugin(args.target, url_override=args.url)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
            return 0
        ui.banner("已导出跨平台 AI 助手插件包", res["output"])
        ui.kv("预填服务地址", res["base_url"])
        ui.kv("HTTP MCP 端点", res["mcp_url"])
        ui.kv(
            "内置局域网根证书", "是（仅公开 root.crt）" if res["bundled_ca"] else "否"
        )
        ui.note(
            "将该压缩包发给 Windows / Linux / 其他 Mac 电脑的团队成员，解压后运行 "
            "python3 bin/install_plugin.py（Windows 运行 py bin\\install_plugin.py）按空格勾选助手并输入个人邀请码即可接入。"
        )
        ui.end()
        return 0

    skills_path = getattr(args, "path", None)
    selected_agents = list(getattr(args, "agent", []) or [])
    all_detected = bool(getattr(args, "all_detected", False))

    if action == "uninstall":
        if skills_path is not None:
            res = agent_connect.uninstall_skills_from_path(skills_path)
            if as_json:
                print(json.dumps(res, ensure_ascii=False))
                return 0
            removed_text = "、".join(res["removed_skills"]) or "无受管条目"
            print(f"已从 {res['path']} 移除：{removed_text}")
            return 0
        if not selected_agents and not all_detected and ui.interactive and not as_json:
            items = agent_connect.list_agents()
            if not any(item["installed"] for item in items):
                ui.banner("移除 BugPilot AI 助手插件")
                ui.note("当前未检测到已安装的受管 BugPilot 插件条目。")
                ui.end()
                return 0
            ui.banner("移除 BugPilot AI 助手插件", "空格勾选要移除的目标")
            picked = _select_connect_targets(items, ui, for_uninstall=True)
            if picked is None:
                ui.end("已取消操作。")
                return 0
            if not picked:
                ui.end("未勾选任何助手，未做更改（按空格键勾选后再按回车确认）。")
                return 0
            selected_agents = picked
        res = agent_connect.uninstall_agents(requested_agents=selected_agents or None)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
            return 0
        removed_text = "、".join(res["removed"]) or "无已安装的受管条目"
        ui.banner("已移除 BugPilot AI 助手插件", removed_text)
        ui.end()
        return 0

    if skills_path is not None:
        res = agent_connect.install_skills_to_path(skills_path)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
            return 0
        ui.banner("已安装 BugPilot Skills", res["path"])
        ui.kv("包含技能", "、".join(res["skills"]))
        ui.end()
        return 0

    opened_banner = False
    if not selected_agents and not all_detected and ui.interactive and not as_json:
        items = agent_connect.list_agents()
        ui.banner("接入 BugPilot AI 助手插件", "Skill + MCP 组合包")
        opened_banner = True
        picked = _select_connect_targets(items, ui, for_uninstall=False)
        if picked is None:
            ui.end("已取消安装。")
            return 0
        if not picked:
            ui.note("未勾选任何 AI 助手，未执行安装。")
            ui.end(
                "提示：使用 ↑↓ 移动光标，按「空格键」勾选目标后再按回车确认（或加 --all 一键同步全部）。"
            )
            return 0
        selected_agents = picked

    res = agent_connect.connect_agents(requested_agents=selected_agents or None)
    if as_json:
        print(json.dumps(res, ensure_ascii=False))
        return 0
    if not res["installed"]:
        ui.note(
            "未在本机默认目录检测到已安装的 AI 助手，可使用 bugpilot connect --agent <名称> 显式指定（运行 bugpilot connect list 查看全部支持列表）。"
        )
        return 0
    if not opened_banner:
        ui.banner("已同步 BugPilot AI 助手插件", f"共 {len(res['installed'])} 个目标")
    else:
        ui.section("已完成同步", f"共 {len(res['installed'])} 个目标")
    for item in res["installed"]:
        ui.kv(item["label"], shorten_path(item["target"]), status="ok")
    ui.note(
        "本机插件直接调用受管 CLI（bugpilot mcp），无需在配置文件中保存明文邀请码；"
        "其他电脑请运行 bugpilot connect export 或在网页「设置 → 个人账号」下载跨平台插件包。"
    )
    ui.end()
    return 0


def _error_hint(message: str) -> str:
    if "未登记项目" in message or "找不到项目" in message or "没有对应" in message:
        return "提示：可进入项目目录重试，或附加 --project <ID>，或先运行 bugpilot init 登记。"
    if "不是 Git" in message or "git" in message.lower():
        return "提示：请在 Git 仓库目录中运行，或用 bugpilot projects 查看已登记项目。"
    return ""


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = parser(json_errors="--json" in argv).parse_args(argv)
    ui = UI(
        plain=bool(getattr(args, "plain", False)),
        no_input=bool(getattr(args, "no_input", False)),
    )
    os.umask(0o077)
    try:
        if not args.cmd:
            return home_menu(ui)
        if args.cmd == "preview-worker":
            from .preview import run

            run(args.run_id)
            return 0
        if args.cmd == "wechat-worker":
            from .previews.wechat import run

            return run()
        if args.cmd == "android-worker":
            from .previews.android import run

            return run()
        if args.cmd == "ios-worker":
            from .previews.ios import run

            return run()
        if args.cmd == "serve":
            import uvicorn
            from .api import create_app

            port = args.port or (
                db.api_port() if args.entry == "lan" else db.external_port()
            )
            if not 1 <= port <= 65535:
                raise ValueError("服务端口必须在 1–65535 之间")
            uvicorn.run(
                create_app(args.entry, warm_agents=True),
                host="127.0.0.1",
                port=port,
                access_log=False,
                proxy_headers=False,
            )
            return 0
        if args.cmd == "inspect":
            return _run_inspect_command(args, ui)
        if args.cmd in {"start", "restart", "stop"}:
            return service_command(
                args.cmd,
                ui=ui,
                alias=str(getattr(args, "alias", "") or ""),
            )
        db.setup()
        if args.cmd == "init":
            init_project(args, ui=ui)
        elif args.cmd == "projects":
            return _show_projects_command(ui)
        elif args.cmd == "remove":
            return _remove_project_command(args, ui)
        elif args.cmd == "clean":
            return _clean_worktrees_command(args, ui)
        elif args.cmd == "doctor":
            return doctor(
                ui=ui,
                verbose=bool(getattr(args, "verbose", False)),
                as_json=bool(getattr(args, "as_json", False)),
            )
        elif args.cmd == "agents":
            if args.agents_action == "refresh":
                return _agents_refresh_command(ui)
            return 1
        elif args.cmd == "refresh-qr":
            refresh_qr_codes()
        elif args.cmd == "preview-stop":
            from .preview import stop as stop_active_preview
            from .previews.shared import PreviewError

            try:
                stop_active_preview()
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
        elif args.cmd == "preview-rebind":
            from .preview import rebind_lan
            from .previews.shared import PreviewError

            try:
                rebind_lan(args.ip)
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
        elif args.cmd == "admin-code":
            return _rotate_admin_code(ui)
        elif args.cmd == "admin":
            return _show_admin_command(ui)
        elif args.cmd == "code":
            return _show_member_codes_command(ui)
        elif args.cmd == "log":
            from .runlog import run_log

            return run_log(args, ui=ui)
        elif args.cmd == "site":
            from .site import run_site

            run_site(args)
        elif args.cmd == "cloudflare":
            cf = Cloudflare(
                team=args.team,
                aud=args.aud,
                hostname=args.hostname,
                admin_email=args.admin_email,
            )
            with db.connect(write=True) as conn:
                db.save_setting(conn, "cloudflare", cf.model_dump_json())
                conn.execute("DELETE FROM sessions WHERE entry='external'")
            msg = f"Access 校验参数已保存。请将受 Access 保护的 Tunnel 指向 http://127.0.0.1:{db.external_port()}。"
            if ui.styled:
                ui.banner("Cloudflare Access 参数已保存")
                ui.ok(msg)
                ui.end()
            else:
                print(msg)
        elif args.cmd == "android":
            from .previews.android import run_cli
            from .previews.shared import PreviewError

            has_android_flags = any(
                (
                    getattr(args, "package", None),
                    getattr(args, "cert", None),
                    getattr(args, "cert_sha256", None),
                    getattr(args, "build_command", None) is not None,
                    getattr(args, "restore", None) is not None,
                    getattr(args, "apk", None) is not None,
                    getattr(args, "clear_build", False),
                    getattr(args, "watch", None) is not None,
                    getattr(args, "clear_watch", False),
                    getattr(args, "enable", False),
                    getattr(args, "auto_build", False),
                )
            )
            if args.android == "set" and not has_android_flags and ui.interactive:
                args = _android_set_wizard(args, ui)
            elif hasattr(args, "project") and not args.project:
                with db.connect() as conn:
                    args.project = resolve_project_id(
                        conn, args.project, ui, prompt_title="选择 Android 预览项目"
                    )
            try:
                return run_cli(args)
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
        elif args.cmd == "ios":
            from .previews.ios import run_cli
            from .previews.shared import PreviewError

            has_ios_flags = any(
                (
                    getattr(args, "bundle_id", None),
                    getattr(args, "cert", None),
                    getattr(args, "cert_sha256", None),
                    getattr(args, "build_command", None) is not None,
                    getattr(args, "restore", None) is not None,
                    getattr(args, "ipa", None) is not None,
                    getattr(args, "clear_build", False),
                    getattr(args, "watch", None) is not None,
                    getattr(args, "clear_watch", False),
                    getattr(args, "enable", False),
                    getattr(args, "auto_build", False),
                )
            )
            if args.ios == "set" and not has_ios_flags and ui.interactive:
                args = _ios_set_wizard(args, ui)
            elif hasattr(args, "project") and not args.project:
                with db.connect() as conn:
                    args.project = resolve_project_id(
                        conn, args.project, ui, prompt_title="选择 iOS 预览项目"
                    )
            try:
                return run_cli(args)
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
        elif args.cmd == "wechat":
            from .previews.shared import PreviewError
            from .previews.wechat import run_cli

            if (
                args.wechat == "set"
                and (not args.test_script or not args.test_appid)
                and ui.interactive
            ):
                args = _wechat_set_wizard(args, ui)
            elif hasattr(args, "project") and not args.project:
                with db.connect() as conn:
                    args.project = resolve_project_id(
                        conn, args.project, ui, prompt_title="选择微信预览项目"
                    )
            try:
                return run_cli(args)
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
        elif args.cmd == "static-preview":
            from .previews.shared import PreviewError
            from .previews.static import configure

            try:
                with db.connect() as conn:
                    pid = resolve_project_id(
                        conn, args.project, ui, prompt_title="选择静态预览项目"
                    )
                    proj_info = db.project(conn, projects.find(conn, pid))
                if args.static_action == "set":
                    explicit = any(
                        getattr(args, attr, None) is not None
                        for attr in (
                            "mode",
                            "project_dir",
                            "script",
                            "dist",
                            "install_network",
                            "build_network",
                            "access",
                            "spa",
                            "csp_mode",
                            "node",
                            "restore",
                            "watch",
                            "enable",
                            "auto_preview",
                        )
                    )
                    if not explicit and ui.interactive and not args.as_json:
                        if len(proj_info.repos) != 1:
                            raise PreviewError("静态预览仅支持单仓库项目")
                        try:
                            result = _static_preview_set_wizard(
                                pid, Path(proj_info.repos[0].path), ui
                            )
                        except _WizardSkipped:
                            return 0
                    else:
                        result = configure(
                            "set",
                            pid,
                            mode=args.mode,
                            project_dir=args.project_dir,
                            script=args.script,
                            dist=args.dist,
                            install_network=args.install_network,
                            build_network=args.build_network,
                            access=args.access,
                            spa=args.spa,
                            csp_mode=args.csp_mode,
                            node=args.node,
                            restore=args.restore,
                            watch=args.watch,
                            enable=args.enable,
                            auto_preview=args.auto_preview,
                        )
                else:
                    result = configure(args.static_action, pid)
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
            _render_static_preview(result, ui, as_json=bool(args.as_json))
            return 0
        elif args.cmd == "notify":
            return _run_notify_cli(args, ui)
        elif args.cmd == "cert":
            return _run_cert_cli(args, ui)
        elif args.cmd == "domain":
            return _run_domain_cli(args, ui)
        elif args.cmd == "guide":
            return _run_guide_cli(args, ui)
        elif args.cmd == "mcp":
            from . import mcp_server

            return mcp_server.run_stdio(
                url=args.url, code=args.code, ca_cert=args.ca_cert
            )
        elif args.cmd == "connect":
            return _run_connect_cli(args, ui)
        elif args.cmd == "run":
            from .worker import drain_merges, drain_requests, run

            pid = None
            if args.drain_merges:
                if args.project or args.scheduled or args.all or args.drain_requests:
                    raise ValueError("--drain-merges 不能与项目或调度选项一起使用")
                results = drain_merges()
                _format_run_results(results, ui)
                return int(any(r["error"] for r in results))
            if args.drain_requests:
                if args.project or args.scheduled or args.all or args.drain_merges:
                    raise ValueError("--drain-requests 不能与项目或调度选项一起使用")
                results = drain_requests()
                _format_run_results(results, ui)
                return int(any(r["error"] for r in results))
            if not (args.scheduled or args.all):
                with db.connect() as conn:
                    chosen_pid = resolve_project_id(
                        conn, args.project, ui, prompt_title="选择要立即运行的项目"
                    )
                    info = db.project(conn, projects.find(conn, chosen_pid))
                if not info.enabled:
                    show(info, ui=ui)
                    if ui.styled:
                        ui.end("项目已暂停，未领取任务", tone="yellow")
                    return 1
                pid = info.id
            elif args.project:
                raise ValueError("--project 不能与全局调度选项一起使用")
            if args.scheduled:
                if binding_stale():
                    # 换网后由每分钟的定时任务重绑；失败不影响本轮扫描。
                    service_command("rebind")
                else:
                    # 主服务在线时也自愈 IP/域名/证书/进程漂移的活跃局域网网页预览；失败不影响本轮扫描。
                    try:
                        from . import preview

                        if preview.lan_binding_stale():
                            preview.rebind_lan()
                    except Exception as exc:
                        print(
                            f"BugPilot: 无法重绑活跃网页预览：{exc}",
                            file=sys.stderr,
                        )
            if args.scheduled or not ui.raw_tty:
                results = run(pid, args.scheduled)
            else:
                label = (
                    f"正在扫描并执行项目 {pid} 队列…"
                    if pid
                    else "正在轮询全部项目队列…"
                )
                with ui.spinner(label):
                    results = run(pid, args.scheduled)
            if not results and not args.scheduled:
                if ui.styled:
                    ui.note("未领取任务：队列为空或已有运行中的任务。")
                    ui.end()
                else:
                    print("未领取任务：队列为空或已有运行中的任务")
            if results:
                if ui.styled:
                    ui.banner("队列执行结果", f"共 {len(results)} 条")
                _format_run_results(results, ui)
                if ui.styled:
                    ui.end()
                    if ui.raw_tty:
                        act = ui.select(
                            "下一步操作",
                            [
                                Option(
                                    "log", "查看最新运行日志", "打开刚执行的运行记录"
                                ),
                                Option("exit", "退出", "返回终端"),
                            ],
                            allow_cancel=True,
                        )
                        if act == "log":
                            from .runlog import run_log

                            run_log(
                                argparse.Namespace(run=None, follow=False, pick=False),
                                ui=ui,
                            )
            return int(any(r["error"] for r in results))
        else:
            with db.connect() as conn:
                pid = resolve_project_id(
                    conn, args.project, ui, prompt_title=f"选择要执行 {args.cmd} 的项目"
                )
            info = change(pid, args)
            if ui.styled:
                titles = {
                    "status": "项目状态",
                    "open": "打开项目",
                    "pause": "已暂停自动修复",
                    "resume": "已重新检测并恢复",
                    "access": "已更新访问范围",
                }
                ui.banner(titles.get(args.cmd, "项目信息"), info.id)
            show(info, qr=args.cmd in {"access", "open"}, ui=ui)
            if args.cmd == "open":
                _open_project(info, ui, entry=args.entry)
            if ui.styled:
                ui.end()
            if args.cmd == "resume" and not info.enabled:
                return 1
            if args.cmd == "status":
                _project_followup(info, ui)
        return 0
    except (EOFError, KeyboardInterrupt):
        if ui.styled:
            print(f"\n{ui.dim('└  已取消操作。')}", file=sys.stderr)
        else:
            print("\n已取消操作。", file=sys.stderr)
        return 130
    except ValidationError:
        message = "参数格式错误，请检查域名、团队标识、受众及邮箱。"
    except (
        OSError,
        sqlite3.Error,
        ValueError,
        RuntimeError,
        subprocess.TimeoutExpired,
    ) as exc:
        message = str(exc)
    if getattr(args, "as_json", False):
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    else:
        ui.error(message, hint=_error_hint(message))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
