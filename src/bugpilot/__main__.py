import argparse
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

from . import __version__, agents, db, projects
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
            ("agents", "管理 Pi 模型目录缓存（agents refresh 立即刷新）"),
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
            ("static-preview", "静态预览：登记、查看、启停或删除本机 127.0.0.1 预览"),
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
    # 安装器重绑局域网地址后调用：局域网二维码内嵌该地址。
    cmds.add_parser("refresh-qr", help=argparse.SUPPRESS)

    from .previews import android as android_preview
    from .previews import wechat as wechat_preview

    android_preview.parser(cmds)
    wechat_preview.parser(cmds)
    for name in ("android", "wechat"):
        sub = cmds.choices[name]
        _add_global_flags(sub)
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                for leaf in action.choices.values():
                    _add_global_flags(leaf)

    static_preview = cmds.add_parser(
        "static-preview", help="静态预览：登记、查看、启停或删除本机 127.0.0.1 预览"
    )
    static_commands = static_preview.add_subparsers(dest="static_action", required=True)
    for name, help_text in (
        ("set", "按固定配方登记当前项目的静态预览"),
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
    if not args.restore:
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


def _detect_android_packages(repo_path: Path, existing: str) -> list[tuple[str, str]]:
    """Read-only scan for candidate Android applicationId / package names."""
    from .previews import android

    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(pkg: str, source: str) -> None:
        pkg = pkg.strip()
        if not pkg or pkg in seen or not android.PACKAGE_NAME.fullmatch(pkg):
            return
        if pkg.startswith(("com.example.", "org.example.")):
            return
        seen.add(pkg)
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
                return found
    return found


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


def _pick_android_cert(
    existing_digest: str, existing_cert: Path | None, ui: UI
) -> Path | None:
    """Interactive selector/prompt for the Android signing certificate (.cer/.pem)."""
    from .previews import android, shared

    if existing_cert is not None:
        return existing_cert
    options: list[Option] = []
    if existing_digest:
        options.append(
            Option(
                "__keep__",
                f"沿用已登记的签名证书指纹（{existing_digest[:16]}…）",
                "不重新读取证书文件",
            )
        )
    for path in _recent_download_certs():
        options.append(Option(str(path), path.name, shorten_path(path.parent)))
    options.append(
        Option(
            "__manual__",
            "手动输入签名证书文件路径",
            "支持 .cer / .crt / .pem，可直接从访达拖入终端",
        )
    )
    if len(options) > 1:
        picked = ui.select(
            "选择 Android 签名证书文件（仅读取一次指纹，不保存原件）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None:
            raise KeyboardInterrupt
        if picked == "__keep__":
            return None
        if picked != "__manual__":
            candidate = Path(picked)
            try:
                android.fingerprint(candidate)
                return candidate
            except shared.PreviewError as exc:
                ui.warn(str(exc))

    ui.note("证书仅用于提取 SHA-256 指纹以校验 APK 签名，BugPilot 不保存证书或密钥库。")
    while True:
        raw = ui.text_input("请输入签名证书文件路径（.cer/.crt/.pem，输入 q 取消）：")
        if raw.lower() in ("q", "quit", "exit"):
            raise KeyboardInterrupt
        candidate = _strip_shell_path(raw)
        try:
            android.fingerprint(candidate)
            return candidate
        except shared.PreviewError as exc:
            ui.warn(str(exc))


def _detect_android_build_commands(
    repo_path: Path, existing_cmd: str
) -> list[tuple[str, str]]:
    """Read-only candidate Android build commands from package.json & Gradle wrapper."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(cmd: str, hint: str) -> None:
        cmd = cmd.strip()
        if cmd and cmd not in seen:
            seen.add(cmd)
            found.append((cmd, hint))

    if existing_cmd:
        add(existing_cmd, "当前已登记")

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
        add("./gradlew assembleRelease", "根目录 Gradle Release 构建")
        add("./gradlew assembleDebug", "根目录 Gradle Debug 构建")
    if (repo_path / "android" / "gradlew").is_file():
        add("cd android && ./gradlew assembleRelease", "android/ 目录 Gradle 构建")
    if (repo_path / "pubspec.yaml").is_file():
        add("flutter build apk --release", "Flutter Android Release 构建")
    return found[:12]


def _detect_android_apk_globs(
    repo_path: Path, existing_globs: list[str]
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
    if (repo_path / "app").is_dir():
        add("app/build/outputs/apk/release/*.apk", "标准 Android Gradle Release 产物")
        add("app/build/outputs/apk/**/*.apk", "标准 Android Gradle 产物")
    if (repo_path / "android" / "app").is_dir():
        add(
            "android/app/build/outputs/apk/release/*.apk", "android/ 子目录 Gradle 产物"
        )
    if (repo_path / "pubspec.yaml").is_file():
        add("build/app/outputs/flutter-apk/app-release.apk", "Flutter Release APK 产物")
    add("dist/**/*.apk", "通用 dist 目录 APK 产物")
    add("output/**/*.apk", "通用 output 目录 APK 产物")
    return found


def _android_set_wizard(args: argparse.Namespace, ui: UI) -> argparse.Namespace:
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
            picked_pkg = ui.select(
                "确认 Android 应用包名（--package / applicationId）",
                pkg_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_pkg is None:
                raise KeyboardInterrupt
            package = "" if picked_pkg == "__manual__" else picked_pkg
        if not package:
            package = ui.text_input(
                "请输入 Android 应用包名（例如 com.example.app）：",
                validator=lambda v: bool(android.PACKAGE_NAME.fullmatch(v)),
                error_msg="包名格式无效：应为至少两段点分标识符，例如 com.example.app。",
            )

    # 2. 签名证书（--cert）
    cert = _pick_android_cert(
        existing["cert_sha256"] if existing else "", args.cert, ui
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
        cmd_candidates = _detect_android_build_commands(repo_path, existing_cmd)
        recipe_opts = [
            Option(
                "configure",
                "配置隔离构建命令（修复后自动打包 APK）",
                "需要提供构建命令与 APK 产物规则",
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
            raise KeyboardInterrupt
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
                raise KeyboardInterrupt
            if picked_cmd == "__manual__":
                build_command = ui.text_input(
                    "请输入在仓库根目录执行的构建命令：",
                    validator=lambda v: bool(v.strip()),
                    error_msg="构建命令不能为空。",
                )
            else:
                build_command = picked_cmd

            if apk_globs is None:
                apk_candidates = _detect_android_apk_globs(repo_path, existing_apk)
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
                    raise KeyboardInterrupt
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
                ignored_candidates = _detect_ignored_candidates(
                    repo_path, existing_restore
                )
                if ignored_candidates:
                    ui.note(
                        "如果构建命令依赖被 Git 忽略的本地配置或签名目录（如 local.properties、.secrets/android），可在下一步勾选只读挂回。"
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
                            raise KeyboardInterrupt
                        restore = picked_restore
                    else:
                        restore = []

    # 4. 自动构建监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if existing else []
    watch = list(args.watch) if args.watch is not None else None
    clear_watch = bool(args.clear_watch)
    if not clear_watch and watch is None:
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
                raise KeyboardInterrupt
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
                    raise KeyboardInterrupt
                watch = picked_watch
                if not watch and existing_watch:
                    clear_watch = True
            elif existing_watch:
                clear_watch = True

    # 5. 汇总确认
    if ui.styled:
        ui.section("登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        ui.kv("包名", package, label_width=10)
        cert_text = (
            shorten_path(cert)
            if cert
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
        else:
            ui.kv("构建配方", "暂不配置（仅手工上传 APK）", label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        elif clear_watch:
            ui.kv("监听路径", "已清除（所有修复均触发）", label_width=10)
        ui.bar()
    if not ui.confirm("确认保存以上 Android 预览配置？", default=True):
        raise KeyboardInterrupt

    args.project = pid
    args.package = package
    args.cert = cert
    args.build_command = build_command
    args.restore = restore
    args.apk = apk_globs
    args.clear_build = clear_build
    args.watch = watch
    args.clear_watch = clear_watch
    return args


def _launch_preview_menu(pid: str, ui: UI) -> int:
    """Interactive submenu to view or configure WeChat / Android / Static previews."""
    action = ui.select(
        "构建预览操作",
        [
            Option(
                "status",
                "查看项目的微信 / Android 预览状态",
                "只读查看登记与工具就绪状态",
            ),
            Option(
                "wechat_set",
                "交互式登记微信小程序预览 (wechat set)",
                "自动识别构建脚本、产物目录与挂回项",
            ),
            Option(
                "android_set",
                "交互式登记 Android 安装包预览 (android set)",
                "自动识别包名、证书与构建配方",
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
            build_command=None,
            restore=None,
            apk=None,
            clear_build=False,
            watch=None,
            clear_watch=False,
        )
        wizard_args = _android_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "static":
        from .previews.static import configure

        static_act = ui.select(
            "本机静态预览操作",
            [
                Option("show", "查看当前静态预览状态", ""),
                Option("enable", "启用静态预览", "登记单仓 Vue/Vite 静态预览"),
                Option("disable", "停用静态预览", ""),
            ],
            default=0,
            allow_cancel=True,
        )
        if static_act is None:
            return 0
        try:
            result = configure(static_act, pid)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
        _render_static_preview(result, ui, as_json=False)
        return 0
    return 0


def _show_preview_status(pid: str, ui: UI) -> int:
    """Read-only overview of a project's WeChat & Android preview registrations."""
    from .previews import android as android_preview
    from .previews import wechat as wechat_preview

    with db.connect() as conn:
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        wx = wechat_preview.project_info(conn, row, repos)
        apk_head = android_preview._registered(conn, pid)
        apk_body = android_preview._recipe_text(conn, pid)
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
        ui.end()
    else:
        print(f"{pid}  {row['name']}")
        wechat_preview.show(wx, detail=True)
        print(apk_head)
        if apk_body:
            print(apk_body)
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
                "配置或查看构建预览（微信 / Android / 静态）",
                "通过交互向导快速登记或查看预览状态",
            )
        )
    options.append(
        Option(
            "guide",
            "查看开发规范与工具链状态 (guide show)",
            "查看主分支规范、内部托管规范与工具链兜底",
        )
    )
    if not after_init:
        if info.enabled:
            options.append(Option("run", "立即执行该项目队列", "扫描并领取待处理 Bug"))
            options.append(Option("pause", "暂停自动修复", "暂停后续自动领取"))
        else:
            options.append(Option("resume", "重新检测并恢复自动修复", "解除暂停状态"))
        options.append(Option("log", "查看最近运行日志", "打开日志流"))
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
    elif action == "guide":
        _run_guide_cli(
            argparse.Namespace(
                guide_action="show", project=info.id, repo=None, as_json=False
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


def _preview_hints(info: Project) -> list[str]:
    """Concise CLI registration hints for single-repo projects (open-source generic)."""
    if len(info.repos) != 1:
        return []
    stack = info.repos[0].stack
    wx_ready = bool(info.wechat and info.wechat.configured)
    apk_ready = bool(info.android and info.android.configured)
    hints: list[str] = []
    if stack == "uni-app" and not wx_ready:
        hints.append(
            f"如需微信小程序预览，运行：bugpilot wechat set --project {info.id}（交互向导）"
        )
    if stack in {"uni-app", "android", "flutter"} and not apk_ready:
        hints.append(
            f"如需 Android 安装包预览，运行：bugpilot android set --project {info.id}（交互向导）"
        )
    if not hints and not (wx_ready or apk_ready):
        hints.append(
            "如需配置构建预览，直接运行 bugpilot 在菜单中选择「构建预览」，或运行 bugpilot wechat set / bugpilot android set。"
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


def _registration_readiness(info: Project) -> dict:
    from . import guides
    from .inspect_env import registration_sdks

    # A post-registration diagnostic must not turn a committed registration into a retry.
    services_ready = pi_ready = None
    try:
        report = _doctor_report()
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


def init_project(args: argparse.Namespace, ui: UI | None = None) -> None:
    ui = ui or UI(
        plain=bool(getattr(args, "plain", False)),
        no_input=bool(getattr(args, "no_input", False)),
    )
    cwd = Path.cwd()
    as_json = bool(getattr(args, "as_json", False))
    branch = getattr(args, "branch", None)
    auto_merge = getattr(args, "auto_merge", None)
    no_input = as_json or bool(getattr(args, "no_input", False)) or not ui.interactive
    from .detect import _git_root

    targets = [_git_root(path) for path in [cwd, *args.repo]]
    root = targets[0][0]
    extra = [r for r, _ in targets[1:]]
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
            ui.err(str(exc))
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
        ui.info("已更新数据根共享快照，局域网与外网设置页将立即使用最新列表。")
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
    from .previews import android, wechat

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
    print(*wechat.doctor(), sep="\n")
    print(*android.doctor(), sep="\n")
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
    cert_text = (
        ui.green("根证书已就绪") if cert.is_file() else ui.yellow("根证书未生成")
    )
    ui.kv(
        "局域网入口",
        f"{ui.cyan(db.lan_url())}  {ui.dim('·')}  {cert_text}",
        status="ok" if cert.is_file() else "warn",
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

    # Android 安装包同样只做本机离线预检。
    from .previews import android

    apk_lines = list(android.doctor())
    if apk_lines:
        ui.section("Android 预览离线预检", "不影响退出码")
        for line in apk_lines:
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


def service_command(cmd: str) -> int:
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
    if result.get("updated_at"):
        ui.kv("更新时间", result["updated_at"].replace("T", " ")[:19], label_width=10)
    for reason in result.get("reasons", []):
        ui.warn(reason)
    ui.end()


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
                "登记当前 Git 仓库到 BugPilot (init)",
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
                "构建预览（微信 / Android / 静态）",
                "交互向导配置或查看项目构建预览",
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
            argparse.Namespace(repo=[], name=None, access=None, no_input=False),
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
            return service_command(args.cmd)
        db.setup()
        if args.cmd == "init":
            init_project(args, ui=ui)
        elif args.cmd == "projects":
            return _show_projects_command(ui)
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
                    getattr(args, "build_command", None) is not None,
                    getattr(args, "restore", None) is not None,
                    getattr(args, "apk", None) is not None,
                    getattr(args, "clear_build", False),
                    getattr(args, "watch", None) is not None,
                    getattr(args, "clear_watch", False),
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
                result = configure(args.static_action, pid)
            except PreviewError as exc:
                raise RuntimeError(str(exc)) from None
            _render_static_preview(result, ui, as_json=bool(args.as_json))
            return 0
        elif args.cmd == "notify":
            return _run_notify_cli(args, ui)
        elif args.cmd == "guide":
            return _run_guide_cli(args, ui)
        elif args.cmd == "run":
            from .worker import drain_requests, run

            pid = None
            if args.drain_requests:
                if args.project or args.scheduled or args.all:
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
            if args.scheduled and binding_stale():
                # 换网后由每分钟的定时任务重绑；失败不影响本轮扫描。
                service_command("rebind")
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
