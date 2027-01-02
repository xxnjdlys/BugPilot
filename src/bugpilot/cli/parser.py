"""BugPilot argument parsing and terminal help."""

import argparse
import json
import sys
from pathlib import Path

from .. import __version__, domain
from ..cli_ui import UI, display_width, pad

_HELP_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "项目与状态",
        (
            ("init", "登记当前 Git 仓库，重复运行保留历史和暂停状态"),
            ("inspect", "检查项目使用的技术、开发规范和本机开发工具"),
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
            ("run", "执行当前项目修复和全部项目待合入任务（--all 轮询全部）"),
            ("log", "查看运行日志（-f 实时跟随，-i 选择历史运行）"),
            ("pause", "暂停接收新的自动修复任务"),
            ("resume", "重新检测并恢复自动修复"),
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
                "局域网域名受信任的 HTTPS 证书（阿里云 / Cloudflare DNS-01 自动签发与续期）",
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
                    {
                        "ok": False,
                        "error_kind": "argument",
                        "error": "命令参数错误，请检查子命令和选项。",
                    },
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


def _add_nested_json_flag(target: argparse.ArgumentParser) -> None:
    # 子命令未重复传入 --json 时，保留父命令的无交互输出设置。
    target.add_argument(
        "--json", dest="as_json", action="store_true", default=argparse.SUPPRESS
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
    branch_group = init.add_mutually_exclusive_group()
    branch_group.add_argument(
        "--branch",
        metavar="BRANCH",
        default=None,
        help="固定项目主分支（修复起点与合入目标），省略则保留已有设置",
    )
    branch_group.add_argument(
        "--default-branch",
        action="store_true",
        help="取消固定主分支，恢复按每个仓库的本地分支自动选择",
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
        "inspect", help="检查项目使用的技术、开发规范和本机开发工具"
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
        help="在主分支快照与隔离沙箱中运行测试/构建命令并预热依赖缓存",
    )
    _add_global_flags(guide_verify)
    guide_verify.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
    if sys.platform == "linux":
        guide_verify.add_argument(
            "--fetch-deps",
            action="append",
            metavar="FILE",
            help="仅本次允许按主分支清单从 npm 或 PyPI 官方源预取依赖，可重复指定仓库相对路径。项目命令仍断网",
        )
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
        ("pause", "暂停接收新的自动修复任务"),
        ("resume", "重新检测并恢复自动修复"),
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

    from ..previews import android as android_preview
    from ..previews import ios as ios_preview
    from ..previews import wechat as wechat_preview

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
                help="node 模式依赖安装网络策略：none（默认仅离线缓存）或 https（受控 443+DNS）",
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
    _add_nested_json_flag(cert_show)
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
    _add_nested_json_flag(cert_export)
    cert_trust = cert_sub.add_parser(
        "trust-mac",
        help="核对指纹并确认后，将公开根证书加入当前用户的 macOS 登录钥匙串 SSL 信任",
    )
    _add_global_flags(cert_trust)

    domain_cmd = cmds.add_parser(
        "domain",
        help="为局域网域名配置受信任的 HTTPS 证书（阿里云 DNS / Cloudflare DNS + Let's Encrypt）",
    )
    _add_global_flags(domain_cmd)
    domain_cmd.add_argument("--json", dest="as_json", action="store_true")
    domain_sub = domain_cmd.add_subparsers(dest="domain_action")
    domain_show = domain_sub.add_parser("show", help="查看当前局域网自有域名与证书状态")
    _add_global_flags(domain_show)
    _add_nested_json_flag(domain_show)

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
        help="签发受信任的通配符证书（*.<域名> + <域名>，默认开启，用于网段别名与零缓存递增代号）",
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
    _add_nested_json_flag(domain_set)

    domain_alias = domain_sub.add_parser(
        "alias",
        help="管理按局域网网段绑定的子域别名（如公司 office、家里 home），切网互不覆盖",
    )
    _add_global_flags(domain_alias)
    _add_nested_json_flag(domain_alias)
    domain_alias_sub = domain_alias.add_subparsers(dest="alias_action")
    domain_alias_list = domain_alias_sub.add_parser(
        "list", help="列出已绑定的网段别名映射"
    )
    _add_global_flags(domain_alias_list)
    _add_nested_json_flag(domain_alias_list)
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
    _add_nested_json_flag(domain_alias_set)
    domain_alias_remove = domain_alias_sub.add_parser(
        "remove", help="移除指定别名或网段映射"
    )
    _add_global_flags(domain_alias_remove)
    domain_alias_remove.add_argument(
        "target", help="要移除的别名（如 home）、完整子域名或网段"
    )
    _add_nested_json_flag(domain_alias_remove)

    domain_renew = domain_sub.add_parser(
        "renew", help="立即续期局域网自有域名证书并重载 Caddy"
    )
    _add_global_flags(domain_renew)
    _add_nested_json_flag(domain_renew)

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
    _add_nested_json_flag(domain_sync)

    domain_remove = domain_sub.add_parser(
        "remove", help="移除本机自有域名配置与证书，切回 Caddy 自签根证书"
    )
    _add_global_flags(domain_remove)
    domain_remove.add_argument("--yes", action="store_true", help="跳过交互确认")
    _add_nested_json_flag(domain_remove)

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

    from ..agent_connect import SUPPORTED_AGENTS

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
    _add_nested_json_flag(connect_list)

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
    _add_nested_json_flag(connect_export)

    connect_uninstall = connect_sub.add_parser(
        "uninstall", help="从本机 AI 助手移除由 BugPilot 托管的插件、Skills 与 MCP 条目"
    )
    _add_global_flags(connect_uninstall)
    connect_uninstall.add_argument(
        "--agent",
        dest="uninstall_agents",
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
        default=argparse.SUPPRESS,
        help="直接移除本机全部已安装的受管 BugPilot 插件条目，跳过交互勾选",
    )
    connect_uninstall.add_argument(
        "--path",
        type=Path,
        default=argparse.SUPPRESS,
        metavar="SKILLS_DIR",
        help="仅从指定的本地 skills 目录移除受管的 BugPilot Skills",
    )
    _add_nested_json_flag(connect_uninstall)

    if json_errors:
        _enable_json_errors(cli)
    return cli
