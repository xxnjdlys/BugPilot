"""Project registration and interactive setup, including explicit consent gates."""

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

from .. import agents, db, projects
from ..cli_ui import Option, UI, shorten_path
from ..models import Project
from .diagnostics import (
    _admin_hint,
    _doctor_report,
    _preview_hints,
    _registration_readiness,
    _services_ready,
    _show_registration,
    write_qr,
)


@dataclass(frozen=True)
class InitActions:
    """Bind interactive operations in the CLI entry point, never during import."""

    confirm: Callable[..., bool]
    service_command: Callable[[str], int]
    install_sdk: Callable[[str, dict[str, object], UI], bool]
    setup_external: Callable[..., bool]
    choose_toolchains: Callable[[Path, dict[str, str], UI], dict[str, str]]
    verify: Callable[[Project, Path, dict, UI], bool]
    previews: Callable[[Project, Path, dict, UI], list[str]]
    followup: Callable[..., None]


def _allow_mobile_build(platform: str, ui: UI) -> bool:
    if not ui.confirm(f"允许 {platform} 自动构建联网下载依赖？"):
        return False
    signing = (
        "本机签名密钥库及口令" if platform == "Android" else "本机签名钥匙串及描述文件"
    )
    return ui.confirm(f"允许 {platform} 自动构建读取{signing}？")


def _execute_sdk_install_action(
    manager: str, action: dict[str, object], ui: UI
) -> bool:
    """Execute one validated version-manager SDK install action after explicit user consent."""
    from .. import detect, host, inspect_env, runlog

    tool = str(action.get("tool") or "")
    version = str(action.get("version") or "")
    if (
        not tool
        or not version
        or manager not in inspect_env._MANAGER_INSTALL_CMDS
        or manager == "xcode"
    ):
        return False
    actions, _ = inspect_env._actions(manager, [(tool, version)])
    if action not in actions:
        return False
    home = Path.home().resolve()
    entry = inspect_env._manager_entry(manager, home)
    if not entry:
        ui.warn(f"未找到可信的 {manager} 入口，跳过自动安装。")
        return False
    # Resolve again after confirmation, without a second bare lookup in the caller's PATH.
    paths = [
        p for p in host.version_manager_bins(home) if host._safe_canonical_dir(Path(p))
    ]
    env = {**os.environ, "PATH": os.pathsep.join([*detect._SYSTEM, *paths])}
    env.pop("BASH_ENV", None)
    argv = actions[0]["argv"]
    if manager in ("sdkman", "gvm", "nvm"):
        root_var = {"sdkman": "SDKMAN_DIR", "gvm": "GVM_ROOT", "nvm": "NVM_DIR"}
        env[root_var[manager]] = str(home / ("." + manager))
        argv = [
            "/bin/bash",
            "-c",
            'source "$1" && shift && "$@"',
            "_",
            str(entry),
            *argv,
        ]
    else:
        argv = [str(entry), *argv[1:]]
        if manager == "n":
            env["N_PREFIX"] = str(home / ".n")
        elif (
            manager == "pyenv"
            and "PYENV_ROOT" in env
            and Path(env["PYENV_ROOT"]) != home / ".pyenv"
        ):
            ui.warn("PYENV_ROOT 与体检目录不一致，跳过自动安装。")
            return False

    with ui.spinner(f"正在通过 {manager} 安装 {tool} {version}…"):
        try:
            proc = subprocess.run(
                argv,
                cwd=home,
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
        lines = runlog.safe_line(proc.stderr or proc.stdout or "").strip().splitlines()
        ui.warn(f"{manager} 安装 {tool} {version} 未成功（exit {proc.returncode}）")
        for line in lines[-6:]:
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
    expected: str | None = None,
    manifests: tuple[str, ...] = (),
) -> tuple[str, bool]:
    """Return the command to keep and whether it actually passed in the sandbox."""
    from .. import guides

    cmd = initial_cmd.strip()
    while cmd:
        cmd = guides.validate_verify_command(cmd)
        if not ui.confirm(
            f"现在在隔离沙箱执行仓库 {repo_selector or pid} 的验证命令（{cmd}）？"
        ):
            return cmd, False
        fetch_deps = []
        if sys.platform == "linux":
            if not ui.confirm(
                "项目命令保持断网，是否允许写入缓存？下载依赖需另行确认。"
            ):
                return cmd, False
            for filename in manifests:
                registry = (
                    "registry.npmjs.org"
                    if filename.endswith("package-lock.json")
                    else "pypi.org、files.pythonhosted.org"
                )
                if ui.confirm(
                    f"仅本次允许按主分支 {filename} 向 {registry} 发送包名、版本并下载依赖？",
                    default=False,
                ):
                    fetch_deps.append(filename)
        elif not ui.confirm(
            "该沙箱可联网，是否允许本次验证访问网络、下载依赖并写入缓存？"
        ):
            return cmd, False
        with ui.spinner(f"正在隔离沙箱中实测自动化验证并预热依赖缓存：{cmd}"):
            try:
                res = guides.verify_in_sandbox(
                    pid,
                    cmd,
                    repo_selector=repo_selector,
                    timeout=300,
                    expected=expected,
                    fetch_deps=fetch_deps,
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
        if next_act is None:
            raise KeyboardInterrupt
        if next_act != "edit":
            return cmd, False
        cmd = ui.text_input("请输入新的单次非交互验证命令", allow_cancel=True)
        if cmd is None:
            raise KeyboardInterrupt
    return initial_cmd, False


def _installed_versions_for_ecosystem(eco: str, repo_root: Path) -> list[str]:
    """Return deduplicated trusted installed version strings for an ecosystem."""
    from .. import detect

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
    *,
    installed_versions: Callable[[str, Path], list[str]],
) -> dict[str, str]:
    """Ask user to confirm, pick another installed version, or skip fallback locking."""
    chosen: dict[str, str] = {}
    for eco, matched_ver in candidates.items():
        installed = installed_versions(eco, repo_root)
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
        if picked is None:
            raise KeyboardInterrupt
        if picked != "__none__":
            chosen[eco] = picked
    return chosen


def _inspect_init_target(cwd: Path, ui: UI, branch: str | None) -> dict:
    from ..inspect_env import inspect_project

    ui.step(1, 5, "环境与项目工具链体检")
    report = inspect_project(cwd, branch=branch)
    git_info = report.get("git") or {}
    git_blockers = list(git_info.get("blockers") or [])
    if git_blockers:
        for reason in git_blockers:
            ui.warn(reason)
        if not git_info.get("has_commits"):
            ui.note(
                "仓库尚无提交记录。首次提交前请检查需要纳入版本管理的文件，提交后再重新接入。"
            )
        elif git_info.get("reserved_branch_conflict"):
            ui.note("请先重命名与 bugpilot/ 冲突的本地分支后再运行 bugpilot init。")
        raise ValueError("；".join(git_blockers))
    return report


def _init_step_preflight(
    cwd: Path, ui: UI, branch: str | None, report: dict, actions: InitActions
) -> tuple[dict, dict[str, str], dict | None]:
    """Check services, admin code, Pi and SDKs only when configuring a project."""
    from ..inspect_env import inspect_project

    if not db.admin_initialized() and not db.has_admin():
        if ui.confirm("本机尚未创建管理员登录邀请码，是否现在生成并复制到剪贴板？"):
            new_code = db.admin_code(rotate=False)
            ui.ok(f"已创建管理员邀请码：{ui.bold(new_code)}")
            ui.copy_action("管理员邀请码", new_code)
            ui.note("请妥善保管；后续随时可在本机终端运行 bugpilot admin 查看。")

    doc: dict | None = None
    agent_err = ""
    try:
        doc = _doctor_report()
        svc_ok = _services_ready(doc)
        pi_ok = bool(doc["agent"]["pi_ready"])
        active_model = str(doc["agent"]["active"] or "")
        agent_err = str(doc["agent"].get("error") or "")
    except Exception:
        svc_ok, pi_ok, active_model = None, None, ""

    if svc_ok is False and (db.home() / ".installed-by-bugpilot").is_file():
        ui.kv("后台服务", ui.yellow("未运行或待恢复"), status="warn", label_width=12)
        if ui.confirm("是否现在启动 BugPilot 本机后台服务？"):
            if actions.service_command("start") == 0:
                doc = _doctor_report()
                svc_ok = _services_ready(doc)
                pi_ok = bool(doc["agent"]["pi_ready"])
                active_model = str(doc["agent"]["active"] or "")
                agent_err = str(doc["agent"].get("error") or "")
                if svc_ok:
                    ui.ok("已重新检查，后台服务正常")
                else:
                    ui.warn("已尝试启动，服务仍未通过检查，请运行 bugpilot doctor")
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
            default=False,
        ):
            installed_any = False
            for mgr, act, _ in installable:
                if actions.install_sdk(mgr, act, ui):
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
    from .. import guides, inspect_env

    ui.step(3, 5, "自动化测试配置与隔离沙箱验证")
    if not info.enabled or info.blockers:
        ui.warn("当前仓库存在阻塞项（如尚无初始提交），已跳过自动化测试预演。")
        return False

    g_items = guides.project_guides_report(info.id, for_wizard=True)["repositories"]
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
        if (
            g_info.get("path", repo_entry.path) != repo_entry.path
            or g_info.get("baseline_branch", repo_entry.branch) != repo_entry.branch
        ):
            raise ValueError("登记仓库或主分支已变化，请重新核对后再验证")
        expected = g_info.get("snapshot")
        stack_names = {str(item.get("stack") or "") for item in stacks}
        cmd_candidates = guides.detect_validation_commands(repo_path, stacks)
        manifests = ()
        if sys.platform == "linux":
            files = [
                "package-lock.json",
                "requirements.txt",
                "requirements.lock",
                "requirements-dev.txt",
            ]
            for item in stacks:
                subdir = str(item.get("subdir") or ".")
                if subdir not in ("", ".") and all(
                    part
                    and part not in (".", "..")
                    and part.replace("-", "").replace("_", "").isalnum()
                    for part in subdir.split("/")
                ):
                    files.append(f"{subdir}/package-lock.json")
            manifests = tuple(
                name
                for name in dict.fromkeys(files)
                if (repo_path / name).resolve() == repo_path / name
                and (repo_path / name).is_file()
            )

        if eff_src == "repository":
            files_txt = "、".join(g_info.get("baseline_files") or [])
            ui.ok(
                f"主分支已自带开发规范{repo_tag}（{files_txt}），Agent 修复时将直接遵循"
            )
        elif eff_src == "managed":
            ui.ok(f"已配置 BugPilot 内部托管开发规范{repo_tag}")
        if eff_src in ("repository", "managed"):
            if cmd_candidates:
                top_cmd = cmd_candidates[0][0]
                _, ok_now = _run_sandbox_verify_loop(
                    info.id,
                    top_cmd,
                    ui,
                    repo_selector=repo_sel,
                    expected=expected,
                    manifests=manifests,
                )
                any_verified = any_verified or ok_now
            continue

        chosen_cmd = ""
        custom = False
        if cmd_candidates:
            if len(cmd_candidates) == 1:
                ui.note(f"建议使用以下命令检查修复结果：{cmd_candidates[0][0]}")
            cmd_opts = [Option(c, c, h) for c, h in cmd_candidates] + [
                Option(
                    "__manual__",
                    "自定义输入单次自动化验证命令",
                    "例如 npm ci && npm test（须为非监听命令）",
                ),
                Option(
                    "__skip__",
                    "暂不指定固定测试命令",
                    "可另行选择是否保存基础规范",
                ),
            ]
            picked_cmd = ui.select(
                f"选择项目{repo_tag}的验证命令（执行与保存另行确认）",
                cmd_opts,
                default=len(cmd_opts) - 1,
                allow_cancel=True,
            )
            if picked_cmd is None:
                raise KeyboardInterrupt
            if picked_cmd == "__manual__":
                custom = True
                raw_cmd = ui.text_input("请输入单次非交互验证命令（留空跳过）：") or ""
                chosen_cmd = raw_cmd.strip()
            elif picked_cmd and picked_cmd != "__skip__":
                chosen_cmd = picked_cmd
        elif stack_names == {"static-html"}:
            ui.note(
                f"纯静态 HTML 项目{repo_tag}无需配置单元测试命令，可选保存精简托管开发规范。"
            )
        else:
            if ui.confirm(
                f"未自动识别到{repo_tag}测试脚本，是否手动指定一条自动化验证命令？",
                default=False,
            ):
                chosen_cmd = (ui.text_input("请输入单次非交互验证命令：") or "").strip()
                custom = True

        final_cmd = chosen_cmd
        ok_now = False
        if chosen_cmd:
            final_cmd, ok_now = _run_sandbox_verify_loop(
                info.id,
                chosen_cmd,
                ui,
                repo_selector=repo_sel,
                expected=expected,
                manifests=manifests,
            )
            any_verified = any_verified or ok_now

        if ok_now:
            ui.note(f"这条命令已在主分支沙箱通过，保存后将作为验证建议：{final_cmd}")
        elif final_cmd:
            ui.note("命令未验证通过，只保留候选说明，不会设为标准验证命令。")
        if not ui.confirm(
            f"是否生成并保存{repo_tag}内部托管开发规范，供后续修复使用？"
        ):
            continue
        draft = guides.generate_default_guide(
            repo_path,
            stacks,
            final_cmd,
            verified=ok_now,
            custom=custom or final_cmd != chosen_cmd,
        )
        guides.save_repo_guide(
            info.id, repo_selector=repo_sel, content=draft, expected=expected
        )
        ui.ok(f"已生成并保存{repo_tag}内部托管开发规范（业务仓库保持只读）")
    return any_verified


def _init_step_switches(
    pid: str,
    ui: UI,
    *,
    explicit_auto_merge: bool | None,
) -> Project:
    """Step 5/5 of guided `init`: enable only explicitly selected actions."""
    from ..previews import android, ios, static as static_preview, wechat
    from ..previews.shared import PreviewError

    ui.step(5, 5, "选择要开启的自动操作")

    def snapshot(conn, row):
        return (
            row["repos"],
            row["auto_merge"],
            wechat.config(conn, pid),
            android.config(conn, pid),
            ios.config(conn, pid),
            static_preview.config(conn, pid),
        )

    with db.connect() as conn:
        row = projects.find(conn, pid)
        expected = snapshot(conn, row)
        info = db.project(conn, row)

    if len(info.repos) == 1:
        switch_opts: list[Option] = []

        if info.wechat and info.wechat.configured:
            wx_can_enable = not info.wechat.reasons
            if wx_can_enable and not (info.wechat.enabled and info.wechat.auto_preview):
                switch_opts.append(
                    Option(
                        "wechat_auto",
                        "微信：修复后自动编译出码",
                        "启用预览并在构建后向微信发送测试包（可能经 COS）"
                        if not info.wechat.placeholder
                        else "当前为离线占位二维码模式",
                    )
                )

        if info.android and info.android.configured:
            if info.android.build_ready and not (
                info.android.enabled and info.android.auto_build
            ):
                switch_opts.append(
                    Option(
                        "android_auto",
                        "Android：修复后自动打包 APK",
                        "启用预览并执行仓库构建命令，可能联网下载依赖和读取签名口令",
                    )
                )
            elif (
                not info.android.build_ready
                and not info.android.enabled
                and not info.android.auto_build
            ):
                switch_opts.append(
                    Option(
                        "android_enable",
                        "Android：启用手动上传",
                        f"发布复测时上传已签名 APK，包名 {info.android.package_name}",
                    )
                )

        if info.ios and info.ios.configured:
            if info.ios.build_ready and not (info.ios.enabled and info.ios.auto_build):
                switch_opts.append(
                    Option(
                        "ios_auto",
                        "iOS：修复后自动打包 IPA",
                        "启用预览并执行仓库构建命令，可能联网下载依赖和读取签名钥匙串",
                    )
                )
            elif (
                not info.ios.build_ready
                and not info.ios.enabled
                and not info.ios.auto_build
            ):
                switch_opts.append(
                    Option(
                        "ios_enable",
                        "iOS：启用手动上传",
                        f"发布复测时上传已签名 IPA，Bundle ID {info.ios.bundle_id}",
                    )
                )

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
                        "网页：修复后自动构建预览",
                        f"模式 {info.static_preview.mode} · 产物 {info.static_preview.dist} · {access_desc}",
                    )
                )

        if explicit_auto_merge is None and not info.auto_merge:
            switch_opts.append(
                Option(
                    "auto_merge",
                    "复测确认关闭后自动合入",
                    f"仅将已验收的唯一修复提交合入本地 {info.repos[0].branch or '主分支'}，不推送",
                )
            )

        if switch_opts:
            for opt in switch_opts:
                ui.note(f"{opt.label}：{opt.hint}")
            picked = ui.multiselect(
                "仅开启勾选项，回车默认不变",
                switch_opts,
                allow_cancel=True,
            )
            if picked is None:
                raise KeyboardInterrupt
            if picked:
                chosen = set(picked)
                for key, platform in (("android_auto", "Android"), ("ios_auto", "iOS")):
                    if key in chosen and not _allow_mobile_build(platform, ui):
                        chosen.remove(key)
                if (
                    "wechat_auto" in chosen
                    and info.wechat
                    and not wechat.confirm_auto_preview(
                        ui, placeholder=info.wechat.placeholder
                    )
                ):
                    chosen.remove("wechat_auto")
                try:
                    with (
                        (
                            wechat._lock()
                            if "wechat_auto" in chosen
                            else nullcontext(True)
                        ) as held,
                        db.connect(write=True) as conn,
                    ):
                        if not held:
                            raise PreviewError("微信预览执行器正在运行，请稍后重试")
                        if snapshot(conn, projects.find(conn, pid)) != expected or (
                            "wechat_auto" in chosen
                            and info.wechat
                            and wechat.placeholder() != info.wechat.placeholder
                        ):
                            raise PreviewError(
                                "确认期间项目或预览配置已变化，请重新确认"
                            )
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
                    if chosen:
                        ui.ok("已启用所选自动化开关")
                except PreviewError as exc:
                    ui.warn(f"未启用所选开关：{exc}")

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
            "即可自动签发 Let's Encrypt 证书，手机与微信扫码无需安装自签根证书。"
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
    actions: InitActions,
) -> None:
    """Full 5-step one-stop interactive onboarding wizard for `bugpilot init` on real TTYs."""
    from .. import guides

    ui.banner("BugPilot 一站式项目接入向导", shorten_path(root))
    branch = getattr(args, "branch", None)
    reset_branch = bool(getattr(args, "default_branch", False))
    check_branch = branch
    if reset_branch:
        from .. import detect

        check_branch = detect.default_branch(detect._branches(root)) or None

    # Step 2/5: Consent, main branch & access registration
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
        existing_info = db.project(conn, row) if row and not added else None

    report = _inspect_init_target(cwd, ui, check_branch)
    if (
        existing_info
        and not any(
            (
                args.name is not None,
                branch is not None,
                reset_branch,
                auto_merge is not None,
            )
        )
        and all(location == repo_root for repo_root, location in targets)
    ):
        ui.note(
            f"已登记 {existing_info.id} · {existing_info.name} · {'已启用' if existing_info.enabled else '暂停或受阻'}"
        )
        for repo in existing_info.repos:
            ui.kv(repo.name, f"主分支 {repo.branch} · {shorten_path(repo.path)}")
        picked = ui.select(
            "项目已登记，是否需要调整设置？",
            [
                Option(
                    "status", "查看当前状态", "保留主分支、访问范围、开发规范与自动操作"
                ),
                Option(
                    "edit", "继续配置项目", "修改主分支、配置预览或补充未完成的设置"
                ),
            ],
            default=0,
            allow_cancel=True,
        )
        if picked is None:
            raise KeyboardInterrupt
        if picked == "status":
            _show_registration(
                existing_info, ui, _registration_readiness(existing_info)
            )
            ui.end("保留已有登记与设置。")
            return
    report, pending_fallbacks, cached_doc = _init_step_preflight(
        cwd, ui, check_branch, report, actions
    )
    ui.step(2, 5, "项目登记、主分支与访问范围")
    if shared and not allow_shared:
        for path, matches in shared.items():
            ids = "、".join(
                r["id"] + ("（已暂停）" if not r["enabled"] else "") for r in matches
            )
            ui.note(f"{path} 已关联 {ids}。可从所属主仓管理现有项目。")
        if not actions.confirm(
            "仍要让不同项目独立使用这些仓库？暂停状态不共享。", ui=ui
        ):
            raise KeyboardInterrupt
        allow_shared = True

    if added and not allow_model:
        for path in added:
            ui.note(f"新增仓库：{shorten_path(path)}")
        ui.note(
            f"自动修复会把项目源码片段、规范、问题、评论和截图发送给所选模型服务商（当前：{model or '尚未配置'}）。"
        )
        if not actions.confirm(
            "允许这些仓库用于自动修复并发送上述数据？", default=False, ui=ui
        ):
            raise KeyboardInterrupt
        allow_model = True

    git_info = report.get("git") or {}
    branches = list(git_info.get("branches") or [])
    all_roots = {r_root for r_root, _ in targets}
    if row:
        all_roots.update(Path(entry["path"]) for entry in json.loads(row["repos"]))
    if len(all_roots) > 1:
        from .. import detect as detect_mod

        common_sets = [set(detect_mod._branches(r_root)) for r_root in all_roots]
        common_set = set.intersection(*common_sets) if common_sets else set()
        branches = [b for b in branches if b in common_set]
    default_br = (
        str(git_info.get("default_main_branch") or "")
        if len(all_roots) == 1
        else (branches[0] if branches else "")
    )
    saved_explicit_br = str(row["main_branch"]) if row and row["main_branch"] else ""
    if (
        saved_explicit_br
        and saved_explicit_br not in branches
        and branch is None
        and not reset_branch
    ):
        raise ValueError(
            "已登记的主分支已不存在或并非所有关联仓库共有。请指定 --branch 或 --default-branch 后重试。"
        )
    if branch is None and not reset_branch and (len(branches) > 1 or saved_explicit_br):
        br_opts = (
            [
                Option(
                    "__auto__",
                    f"自动跟随默认主分支（当前解析为 {default_br}，推荐）",
                    "按 develop → master → main 顺序自动选用",
                )
            ]
            if len(all_roots) == 1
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
                    if len(all_roots) > 1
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
        if picked_br == "__auto__":
            reset_branch = bool(saved_explicit_br)
        else:
            branch = picked_br
    elif branch is None and default_br:
        shown_br = default_br if reset_branch else saved_explicit_br or default_br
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
        reset_branch=reset_branch,
        auto_merge=auto_merge,
        allow_model_data=allow_model,
        allow_shared_repo=allow_shared,
        expected=expected,
    )
    ui.ok(f"已保存项目登记 {info.id}。后续步骤可取消，已保存的设置会保留。")
    created = False
    if external and not current:
        with db.connect() as conn:
            registered = projects.find(conn, info.id)
            projects.check_sharing(conn, info.id, "both", registered["repos"])
            access_snapshot = projects.registration_snapshot(root, root, [registered])
        ui.note(f"已登记 {info.id}，外网开通前仅限局域网。")
        created = actions.setup_external(ui=ui)
        if created:
            info = projects.set_access(info.id, "both", expected=access_snapshot)

    ui.ok(f"项目已登记：{info.id} · {info.name}")
    if pending_fallbacks and info.repos:
        item = guides.project_guides_report(
            info.id, repo_selector=info.repos[0].name, for_wizard=True
        )["repositories"][0]
        if (
            item["path"] != info.repos[0].path
            or item["baseline_branch"] != info.repos[0].branch
        ):
            raise ValueError("登记仓库或主分支已变化，请重新核对工具链")
        pending_fallbacks = {
            eco: value
            for eco, value in pending_fallbacks.items()
            if eco not in item["toolchains"]
        }
        selected_fallbacks = actions.choose_toolchains(root, pending_fallbacks, ui)
        if selected_fallbacks:
            try:
                guides.save_repo_guide(
                    info.id,
                    repo_selector=info.repos[0].name,
                    toolchain_updates=selected_fallbacks,
                    expected=item["snapshot"],
                )
                tc_summary = "、".join(
                    f"{k}={v}" for k, v in sorted(selected_fallbacks.items())
                )
                ui.ok(f"已锁定沙箱兜底运行时（不改动业务仓库）：{tc_summary}")
            except ValueError as exc:
                ui.note(f"工具链兜底提示：{exc}")

    # Step 3/5: Automated testing & managed development guide
    actions.verify(info, root, report, ui)

    # Step 4/5: Tech-stack matched build preview wizards (Android / iOS / WeChat / Static)
    actions.previews(info, root, report, ui)

    # Step 5/5: Enable automation switches & render final readiness card
    info = _init_step_switches(info.id, ui, explicit_auto_merge=auto_merge)
    readiness = _registration_readiness(info, cached_doctor=cached_doc)
    _show_registration(info, ui, readiness)
    if info.access == "both":
        ui.warn(
            "成员邮箱需同时加入 Cloudflare Access 白名单和本项目邀请，否则收不到验证码或无法登录。"
        )
        if created or managed:
            ui.note("若隧道未运行，请在终端执行 bugpilot site --connect 并保持连接。")
        if created and actions.confirm(
            "现在前台连接隧道？此终端将持续运行，按 Ctrl+C 停止。", ui=ui
        ):
            from ..site import connect_site

            connect_site()
            return
    ui.end("项目一站式接入完成。请按接入检查结果确认各项能力。", tone="green")
    actions.followup(info, ui, after_init=True)


def init_project(args: argparse.Namespace, ui: UI | None, actions: InitActions) -> None:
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
    from ..detect import _git_root

    targets = [_git_root(path) for path in [cwd, *args.repo]]
    root = targets[0][0]
    extra = [r for r, _ in targets[1:]]
    if not no_input and not args.access and ui.raw_tty:
        _guided_init_wizard(
            args, ui, cwd=cwd, targets=targets, root=root, extra=extra, actions=actions
        )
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
        if not actions.confirm(
            "仍要让不同项目独立使用这些仓库？暂停状态不共享。", ui=ui
        ):
            raise KeyboardInterrupt
        allow_shared = True
    if added and not allow_model and can_confirm:
        for path in added:
            ui.note(f"新增仓库：{path}")
        ui.note(
            f"自动修复会把项目源码片段、规范、问题、评论和截图发送给所选模型服务商。当前模型为 {model or '尚未配置'}，以后可由管理员更换。"
        )
        if not actions.confirm(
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
        external = actions.confirm("为本项目开启外网访问？", default=enabled, ui=ui)
        if external and current:
            print(f"复用已配置的外网入口：https://{current.hostname}")

    mode = ("both" if external and current else "lan") if guided else args.access
    info = projects.register(
        cwd,
        args.repo,
        args.name,
        mode,
        main_branch=branch,
        reset_branch=bool(getattr(args, "default_branch", False)),
        auto_merge=auto_merge,
        allow_model_data=allow_model,
        allow_shared_repo=allow_shared,
        expected=expected,
    )
    created = False
    if external and not current:
        # Validate the project before provisioning. Never hold SQLite open during prompts.
        with db.connect() as conn:
            registered = projects.find(conn, info.id)
            projects.check_sharing(conn, info.id, "both", registered["repos"])
            access_snapshot = projects.registration_snapshot(root, root, [registered])
        if ui.styled and ui.raw_tty:
            ui.note(f"已登记 {info.id}，外网开通前仅限局域网。")
        else:
            print(f"已登记 {info.id}，外网开通前仅限局域网。")
        created = actions.setup_external(ui=ui)
        if created:
            info = projects.set_access(info.id, "both", expected=access_snapshot)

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
        if created and actions.confirm(
            "现在前台连接隧道？此终端将持续运行，按 Ctrl+C 停止。", ui=ui
        ):
            from ..site import connect_site

            connect_site()
            return
    if ui.styled and ui.raw_tty:
        ui.end("项目登记完成", tone="green")
        actions.followup(info, ui, after_init=True)
