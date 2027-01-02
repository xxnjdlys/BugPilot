import argparse
import io
import json
import os
import shlex
import shutil as shutil
import sqlite3
import subprocess
import sys
import webbrowser
from contextlib import ExitStack
from pathlib import Path

from pydantic import ValidationError

from . import __version__, agents, db, domain, projects
from .cli import diagnostics, onboarding
from .cli.diagnostics import (
    TUNNEL_START as TUNNEL_START,
    _admin_hint,
    _agents_refresh_command,
    _clean_worktrees_command,
    _readiness_summary,
    _registration_readiness,
    _run_inspect_command,
    binding_stale,
    managed_tunnel,
    managed_tunnel_ready,
    refresh_qr_codes,
    show,
    tunnel_available,
    tunnel_running,
    tunnel_start,
)
from .cli.onboarding import (
    _execute_sdk_install_action,
    _init_step_guides_and_verify,
    _init_step_switches as _init_step_switches,
    _installed_versions_for_ecosystem,
    _run_sandbox_verify_loop as _run_sandbox_verify_loop,
)
from .cli.parser import format_root_help, parser
from .cli.domain_cert import (
    _domain_set_wizard as _domain_set_wizard,
    _print_ascii_qr as _print_ascii_qr,
    _prompt_secret as _prompt_secret,
    _render_domain_status as _render_domain_status,
    _run_cert_cli as _run_cert_cli,
    _run_domain_cli as _run_domain_cli,
)
from .cli.preview_wizards import (
    _WizardSkipped as _WizardSkipped,
    _abort_or_skip as _abort_or_skip,
    _android_set_wizard as _android_set_wizard,
    _ask_build_preview_enable_choice as _ask_build_preview_enable_choice,
    _choose_wizard_project as _choose_wizard_project,
    _detect_android_apk_globs as _detect_android_apk_globs,
    _detect_android_build_commands as _detect_android_build_commands,
    _detect_android_packages as _detect_android_packages,
    _detect_ignored_candidates as _detect_ignored_candidates,
    _detect_ios_build_commands as _detect_ios_build_commands,
    _detect_ios_bundle_ids as _detect_ios_bundle_ids,
    _detect_ios_ipa_globs as _detect_ios_ipa_globs,
    _detect_watch_candidates as _detect_watch_candidates,
    _detect_wechat_appid as _detect_wechat_appid,
    _detect_wechat_dist_candidates as _detect_wechat_dist_candidates,
    _gradle_signing_mode as _gradle_signing_mode,
    _ios_set_wizard as _ios_set_wizard,
    _is_unsafe_auto_restore as _is_unsafe_auto_restore,
    _launch_preview_menu as _launch_preview_menu,
    _list_all_projects as _list_all_projects,
    _pick_android_cert as _pick_android_cert,
    _pick_ios_cert as _pick_ios_cert,
    _pick_project as _pick_project,
    _pick_wechat_key as _pick_wechat_key,
    _prompt_keystore_password as _prompt_keystore_password,
    _recent_download_certs as _recent_download_certs,
    _recent_download_keys as _recent_download_keys,
    _render_static_preview as _render_static_preview,
    _repo_workspace_dirs as _repo_workspace_dirs,
    _scan_build_hints as _scan_build_hints,
    _sort_wechat_scripts as _sort_wechat_scripts,
    _static_preview_set_wizard as _static_preview_set_wizard,
    _strip_shell_path as _strip_shell_path,
    _try_current_project as _try_current_project,
    _valid_robot_spec as _valid_robot_spec,
    _wechat_project_dirs as _wechat_project_dirs,
    _wechat_set_wizard as _wechat_set_wizard,
)
from .cli_ui import (
    Option,
    RUN_RESULT_META,
    UI,
    pad,
    shorten_path,
)
from .models import Cloudflare, Project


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
        if not tunnel_available(recover=True, probe=tunnel_running):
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
    from .runlog import safe_line

    if not ui.styled:
        for result in results:
            print(
                result["task"],
                f"#{result['number']}",
                result["result"],
                safe_line(result["error"]),
                " ".join(result["commits"]),
                f"运行 #{result['run_id']}" if result.get("run_id") else "",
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
        if result.get("run_id"):
            detail += f"  运行 #{result['run_id']}"
        if result.get("error"):
            detail += f"  {ui.red(safe_line(result['error']))}"
        ui.bar(detail)


def _offer_run_log(results: list[dict], ui: UI) -> None:
    if not ui.raw_tty:
        return
    jobs = [r for r in results if r.get("stage") == "repair" and r.get("run_id")]
    if not jobs:
        return
    options = [
        Option(
            str(job["run_id"]) if len(jobs) > 1 else "log",
            f"查看本次修复日志 · 运行 #{job['run_id']}",
            job["task"],
        )
        for job in jobs
    ]
    choice = ui.select(
        "下一步操作", [*options, Option("exit", "退出", "返回终端")], allow_cancel=True
    )
    for job, option in zip(jobs, options):
        if choice == option.value:
            from .runlog import run_log

            run_log(
                argparse.Namespace(run=job["run_id"], follow=False, pick=False), ui=ui
            )
            break


def _run_project_queue(info: Project, ui: UI) -> int:
    from .worker import run

    if not info.enabled:
        show(info, ui=ui)
        if ui.styled:
            ui.end("项目已暂停，无法立即运行。", tone="yellow")
        return 1
    ui.note(f"仅处理 {info.id} 的修复队列，同时检查全部项目的待合入任务。")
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
        _offer_run_log(results, ui)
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
                "配置局域网域名受信任的 HTTPS 证书（阿里云 / Cloudflare）",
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
            options.append(
                Option(
                    "run", "立即执行该项目队列", "处理该项目修复及全部项目待合入任务"
                )
            )
            options.append(Option("pause", "暂停自动修复", "暂停接收新的自动修复任务"))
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

        run_log(
            argparse.Namespace(run=None, follow=False, pick=False, project_id=info.id),
            ui=ui,
        )
    elif action == "remove":
        _remove_project_command(
            argparse.Namespace(
                project_id=info.id, project=None, yes=False, as_json=False
            ),
            ui,
        )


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
        elif plat == "ios":
            configured = bool(info.ios and info.ios.configured)
            hint = (
                "已登记，勾选可修改配置"
                if configured
                else "尝试识别 Bundle ID，部分项目需手动提供构建命令与签名指纹"
                if xcode_ok
                else "本机未检测到完整 Xcode，可先跳过"
            )
            platform_opts.append(Option("ios", "iOS 安装包预览（IPA）", hint))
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
                    "Node 模式要求 npm 与单一 package-lock.json，可勾选配置自定义打包脚本"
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

    stack_label = info.repos[0].stack or "当前"
    ui.note(
        f"检测到 {stack_label} 工程支持以下预览端。选择后登记配方，自动构建与自动合入另行授权。"
    )
    picked = ui.multiselect(
        "选择现在要配置绑定的预览端（空格勾选/取消，回车确认）",
        platform_opts,
        allow_cancel=True,
    )
    if picked is None:
        raise KeyboardInterrupt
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
                        "尚未安装受管微信出码工具 miniprogram-ci，是否现在联网下载并安装？",
                        default=False,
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


def _prompt_fallback_toolchains(
    repo_root: Path, candidates: dict[str, str], ui: UI
) -> dict[str, str]:
    return onboarding._prompt_fallback_toolchains(
        repo_root, candidates, ui, installed_versions=_installed_versions_for_ecosystem
    )


def init_project(args: argparse.Namespace, ui: UI | None = None) -> None:
    actions = onboarding.InitActions(
        confirm=confirm,
        service_command=service_command,
        install_sdk=_execute_sdk_install_action,
        setup_external=setup_external,
        choose_toolchains=_prompt_fallback_toolchains,
        verify=_init_step_guides_and_verify,
        previews=_init_step_previews,
        followup=_project_followup,
    )
    onboarding.init_project(args, ui, actions)


def _doctor_report(*, check_projects: bool = False) -> dict:
    return diagnostics._doctor_report(
        check_projects=check_projects, tunnel_probe=tunnel_running
    )


def doctor(
    ui: UI | None = None,
    *,
    verbose: bool = False,
    as_json: bool = False,
    allow_repair: bool = True,
) -> int:
    return diagnostics.doctor(
        ui,
        verbose=verbose,
        as_json=as_json,
        allow_repair=allow_repair,
        report_fn=_doctor_report,
        service_command=service_command,
    )


def change(pid: str, args: argparse.Namespace) -> Project:
    if args.cmd == "access":
        return projects.set_access(pid, args.mode)
    with db.connect(write=args.cmd in {"pause", "resume"}) as conn:
        row = projects.find(conn, pid)
        if args.cmd == "pause":
            conn.execute("UPDATE projects SET enabled=0 WHERE id=?", (pid,))
        elif args.cmd == "resume":
            repos = projects.refreshed(json.loads(row["repos"]), row["main_branch"])
            projects.ensure_idle(conn, pid, new_repos=json.dumps(repos))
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


def _show_projects_command(ui: UI) -> int:
    items = []
    if (db.home() / "bugpilot.sqlite3").is_file():
        with db.read_only(), db.connect() as conn:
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
    if (db.home() / "bugpilot.sqlite3").is_file():
        with db.connect() as conn:
            if not any(
                row["name"] == "code"
                for row in conn.execute("PRAGMA table_info(users)")
            ):
                ui.write(
                    "旧版未保留管理员邀请码。请先运行安装器升级，再运行 bugpilot admin-code 重新生成。"
                )
                return 0
    name, code = (
        db.admin_identity()
        if (db.home() / "bugpilot.sqlite3").is_file()
        else ("管理员", "")
    )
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
                f" {ui.dim(f'({row["email"]})')}" if row["email"] else ""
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
            "扫码安装根证书或配置 Let's Encrypt 证书",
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
        diagnostics._show_storage_hint(ui)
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
                    "配置局域网域名受信任的 HTTPS 证书 (domain set)",
                    "阿里云 / Cloudflare DNS-01 自动签发 Let's Encrypt 证书，手机免装根证书",
                ),
                Option(
                    "domain_show",
                    "查看自有域名 HTTPS 证书状态 (domain show)",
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

        cmd_str = guides.validate_verify_command(cmd_str)
        if ui.styled and not as_json:
            with ui.spinner(f"正在隔离沙箱快照中验证 {pid}：{cmd_str}"):
                result = guides.verify_in_sandbox(
                    pid,
                    cmd_str,
                    repo_selector=repo_sel,
                    fetch_deps=getattr(args, "fetch_deps", None),
                    timeout=int(getattr(args, "timeout", 300)),
                )
        else:
            result = guides.verify_in_sandbox(
                pid,
                cmd_str,
                repo_selector=repo_sel,
                fetch_deps=getattr(args, "fetch_deps", None),
                timeout=int(getattr(args, "timeout", 300)),
            )

        if as_json:
            if not result["ok"]:
                result["error_kind"] = (
                    "timeout" if result["timed_out"] else "verification"
                )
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
        print(
            f"wecom-cli：{'就绪' if st.cli_ready else '未就绪'}"
            + (f"（{st.cli_version}）" if st.cli_version else "")
        )
        print(
            f"本机授权：{'已授权' if st.auth_ready else st.auth_detail or '未就绪'}"
            "（发送权限和额度以实际派发结果为准）"
        )
        print(f"管理员企业微信：{'已绑定' if st.admin_wecom_userid else '未绑定'}")
        print(
            f"企业微信通知：{'已开启' if st.enabled else '未开启'}"
            f" · 待发 {st.queued} · 近 24h 成功 {st.sent_24h} · 近 24h 失败 {st.failed_24h}"
        )
        print(
            f"  最近尝试 {st.last_attempt_at or '—'} · 最近成功 {st.last_success_at or '—'}"
        )
        if st.last_error:
            print(f"  最近失败 {st.last_failure_at or '—'}  {st.last_error}")
        if st.next_retry_at or st.cooldown_reason:
            print(
                f"  下次可尝试 {st.next_retry_at or '—'}  {st.cooldown_reason}".rstrip()
            )
        if st.group_warning:
            print(f"  {st.group_warning}")
        print(
            f"企业邮箱通知：{'已开启' if st.mail_enabled else '未开启'}"
            f" · 待发 {st.mail_queued} · 近 24h 成功 {st.mail_sent_24h}"
            f" · 近 24h 失败 {st.mail_failed_24h}"
        )
        print(
            f"  最近尝试 {st.mail_last_attempt_at or '—'} · 最近成功 {st.mail_last_success_at or '—'}"
        )
        if st.mail_last_error:
            print(f"  最近失败 {st.mail_last_failure_at or '—'}  {st.mail_last_error}")
        if st.mail_next_retry_at or st.mail_cooldown_reason:
            print(
                f"  下次可尝试 {st.mail_next_retry_at or '—'}  {st.mail_cooldown_reason}".rstrip()
            )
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
    if not ui.can_confirm and (
        action == "bind" or (action == "bind-group" and not args.clear)
    ):
        raise ValueError("绑定通知对象需要在交互终端选择用户或群聊，请移除 --no-input")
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
        keyword = ui.text_input(
            "输入企业微信姓名或别名", default=default_kw, allow_cancel=True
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
        if not ui.confirm(
            f"将 {target_row['name']} 的后续项目通知发给企业微信成员 {picked.name}（{picked.userid}）？",
            default=False,
        ):
            return 0
        with db.connect(write=True) as conn:
            notify.set_user_wecom(conn, target_row["id"], picked.userid, picked.name)
        print(
            f"已将 {target_row['name']} 绑定到企业微信：{picked.name} ({picked.userid})"
        )
        if ui.confirm("是否立即发送一条测试消息验证？", default=False):
            print(notify.send_test(picked.userid, picked.name))
        return 0
    if action == "bind-group":
        with db.connect() as conn:
            pid = resolve_project_id(
                conn, args.project, ui, prompt_title="选择要绑定群聊的项目"
            )
        if args.clear:
            with db.connect(write=True) as conn:
                notify.set_project_notify(conn, pid, "", "")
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
        if not ui.confirm(
            f"将项目 {pid} 的后续通知抄送到企业微信群 {picked.chat_name}（{picked.chat_id}）？",
            default=False,
        ):
            return 0
        with db.connect(write=True) as conn:
            notify.set_project_notify(conn, pid, picked.chat_id, picked.chat_name)
        print(f"已将项目 {pid} 绑定到群聊：{picked.chat_name} ({picked.chat_id})")
        if ui.confirm("是否立即向该群发送一条测试消息验证？", default=False):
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
        if any(
            host_token in str(res["base_url"])
            for host_token in ("://127.0.0.1", "://localhost", "://[::1]")
        ):
            ui.warn(
                "当前预填地址为本机回环地址，仅能在当前宿主机使用；如需发给其他电脑，"
                "请先启用局域网或外网访问，或通过 --url 指定局域网/外网 HTTPS 地址重新导出。"
            )
        ui.note(
            "将该压缩包发给 Windows / Linux / 其他 Mac 电脑的团队成员，解压后运行 "
            "python3 bin/install_plugin.py（Windows 运行 py bin\\install_plugin.py）按空格勾选助手并输入个人邀请码即可接入。"
        )
        ui.end()
        return 0

    skills_path = getattr(args, "path", None)
    selected_agents = list(getattr(args, "agent", []) or [])
    selected_agents.extend(getattr(args, "uninstall_agents", []))
    all_detected = bool(getattr(args, "all_detected", False))
    if (
        skills_path is None
        and not selected_agents
        and not all_detected
        and (as_json or not ui.interactive)
    ):
        raise ValueError("非交互模式必须指定 --agent、--all 或 --path。")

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


def _check_only(args: argparse.Namespace) -> bool:
    cmd = args.cmd
    if cmd in {"status", "projects", "doctor", "log", "admin", "code"}:
        return True
    if cmd in {"wechat", "ios", "android"}:
        return getattr(args, cmd) == "show"
    if cmd == "static-preview":
        return args.static_action == "show"
    if cmd == "domain":
        return args.domain_action in (None, "show") or (
            args.domain_action == "alias" and args.alias_action in (None, "list")
        )
    if cmd == "guide":
        return args.guide_action in ("show", "export")
    if cmd == "clean":
        return args.dry_run
    if cmd == "site":
        return not (args.init_config or args.apply or args.connect or args.update)
    if cmd == "notify":
        return not args.drain and args.notify_action in (
            None,
            "status",
            "search",
            "sessions",
        )
    if cmd == "cert":
        return args.cert_action in (None, "show", "export")
    if cmd == "connect":
        return args.connect_action == "list"
    return False


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    args = parser(json_errors="--json" in argv).parse_args(argv)
    as_json = bool(getattr(args, "as_json", False))
    ui = UI(
        plain=as_json or bool(getattr(args, "plain", False)),
        no_input=as_json or bool(getattr(args, "no_input", False)),
        stdout=io.StringIO() if as_json else None,
    )
    os.umask(0o077)
    scope = ExitStack()
    try:
        # Only an omitted project may default to the current checkout or all projects.
        for key in ("project", "project_id"):
            value = getattr(args, key, None)
            if value is not None and not value.strip():
                raise ValueError("项目编号不能为空，请核对要操作的项目")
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
        if _check_only(args):
            if os.path.lexists(db.home()):
                db.validate_data_root()
            if (
                args.cmd
                not in {
                    "domain",
                    "doctor",
                    "admin",
                    "cert",
                    "connect",
                    "projects",
                    "site",
                }
                and not (
                    args.cmd == "notify"
                    and args.notify_action in ("search", "sessions")
                )
                and not (db.home() / "bugpilot.sqlite3").is_file()
            ):
                raise ValueError(
                    "尚未初始化 BugPilot，请先完成安装或运行 bugpilot init。"
                )
            # Interactive project menus and doctor can explicitly request new actions.
            if not ui.raw_tty or args.cmd not in {"projects", "doctor"}:
                scope.enter_context(db.read_only())
        else:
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
                    fields = (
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
                    )
                    recipe = {
                        key: getattr(args, key)
                        for key in fields
                        if getattr(args, key) is not None
                    }
                    explicit = recipe or args.enable or args.auto_preview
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
                        if len(proj_info.repos) != 1:
                            raise PreviewError("静态预览仅支持单仓库项目")
                        root = Path(proj_info.repos[0].path).resolve()
                        current = configure("show", pid)
                        saved = {
                            key: current["dir" if key == "project_dir" else key]
                            for key in fields
                        }
                        # 重复登记沿用原授权。命令、目录或范围变化时不继承旧配方权限。
                        unchanged = (
                            current["configured"]
                            and current["repo"] == str(root)
                            and all(
                                saved[key] == value for key, value in recipe.items()
                            )
                        )
                        if unchanged and not (args.enable or args.auto_preview):
                            result = current
                        else:
                            if unchanged:
                                recipe = saved
                            result = configure(
                                "set",
                                pid,
                                expected=(root, current),
                                **recipe,
                                enable=args.enable,
                                auto_preview=args.auto_preview
                                or (current["auto_preview"] if unchanged else None),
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
                if info.blockers:
                    show(info, ui=ui)
                    if ui.styled:
                        ui.end("项目存在预检阻塞项，未领取任务", tone="yellow")
                    return 1
                pid = info.id
                if not info.enabled:
                    ui.note(f"{pid} 的自动修复已暂停，本次按手动指定执行一轮。")
                ui.note(f"仅处理 {pid} 的修复队列，同时检查全部项目的待合入任务。")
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
                    _offer_run_log(results, ui)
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
            if args.cmd == "status":
                ui.write(_readiness_summary(_registration_readiness(info)))
                diagnostics._show_storage_hint(ui)
            if args.cmd == "open":
                _open_project(info, ui, entry=args.entry)
            if ui.styled:
                ui.end()
            if args.cmd == "resume" and not info.enabled:
                return 1
            if args.cmd == "status":
                scope.close()
                _project_followup(info, ui)
        return 0
    except (EOFError, KeyboardInterrupt):
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error_kind": "cancelled", "error": "已取消操作。"},
                    ensure_ascii=False,
                )
            )
        elif ui.styled:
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
    finally:
        scope.close()
    if as_json:
        print(
            json.dumps(
                {"ok": False, "error_kind": "operation", "error": message},
                ensure_ascii=False,
            )
        )
    else:
        ui.error(message, hint=_error_hint(message))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
