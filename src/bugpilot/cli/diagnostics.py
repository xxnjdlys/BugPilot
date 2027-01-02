"""Project status, registration readiness, host diagnostics and cleanup reports."""

import argparse
import io
import json
import os
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from pathlib import Path

from .. import __version__, agents, db, domain, projects
from ..cli_ui import Option, UI, shorten_path
from ..models import Project

_LOOPBACK_HINT = "当前仅本机访问。若要开放局域网，请核对私有 IPv4 并确认后运行安装器 upgrade --lan-ip <本机私有 IPv4>，普通升级会保留仅本机设置。"
_NODE_HINT = "Pi 优先使用受信任的 Node 24.20.0 及以上的 24 系版本。BugPilot 自身预览要求此版本范围内的 Node 和配套 npm，业务项目按仓库声明匹配。"

# README 5.5: the tunnel job is scoped to the current login session.
TUNNEL_START = 'launchctl submit -l local.bugpilot.tunnel -- "$HOME/.local/bin/bugpilot" site --connect'

_SANDBOX_ALLOW_PROFILE = "(version 1)(allow default)"
_SANDBOX_SWEEP_PROBE_SCRIPT = """
import os, time
r, w = os.pipe()
m = os.fork()
if m == 0:
    os.close(r)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)
    g = os.fork()
    if g == 0:
        os.close(w)
        os._exit(0)
    os.setpgid(0, 0)
    os.waitid(os.P_PID, g, os.WEXITED | os.WNOWAIT)
    os.write(w, b"1")
    os.close(w)
    time.sleep(2)
    os._exit(0)
os.close(w)
os.read(r, 1)
os.close(r)
os._exit(0)
"""


def probe_sandbox_sweep() -> dict[str, object]:
    """Offline macOS Seatbelt process-group sweep probe (Path A, ~50ms).

    Prechecks whether `/usr/bin/sandbox-exec` accepts `(version 1)(allow default)`;
    when unavailable (non-Darwin, missing binary, or nested sandbox), marks skipped
    instead of falsely failing `doctor`.
    """
    from .. import isolation
    from ..previews import shared

    if sys.platform != "darwin":
        return {
            "status": "skipped",
            "ok": True,
            "detail": "仅 macOS 支持 Seatbelt 沙箱清扫探针，已跳过",
        }
    if not os.access(isolation.SANDBOX, os.X_OK):
        return {
            "status": "skipped",
            "ok": True,
            "detail": "缺少 /usr/bin/sandbox-exec，已跳过离线清扫探针",
        }
    try:
        precheck = subprocess.run(
            [isolation.SANDBOX, "-p", _SANDBOX_ALLOW_PROFILE, "/usr/bin/true"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {
            "status": "skipped",
            "ok": True,
            "detail": "当前环境无法运行 Seatbelt 预检，已跳过离线清扫探针",
        }
    if precheck.returncode != 0:
        return {
            "status": "skipped",
            "ok": True,
            "detail": "当前处于受限或嵌套沙箱环境，已跳过离线清扫探针",
        }
    try:
        with tempfile.TemporaryDirectory(prefix="bp-sandbox-probe-") as tmp:
            probe_dir = Path(tmp).resolve()
            with shared.RunLog(probe_dir / "probe.log") as log:
                rc, _leader = shared.run_logged(
                    [sys.executable, "-S", "-c", _SANDBOX_SWEEP_PROBE_SCRIPT],
                    cwd=probe_dir,
                    env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
                    profile=_SANDBOX_ALLOW_PROFILE,
                    log=log,
                    timeout=5,
                    cancel=lambda: False,
                )
    except (
        OSError,
        subprocess.SubprocessError,
        shared.PreviewError,
        shared.Cancelled,
    ) as exc:
        return {
            "status": "failed",
            "ok": False,
            "detail": f"Seatbelt 进程清扫探针异常（{type(exc).__name__}）",
        }
    if rc != 0:
        return {
            "status": "failed",
            "ok": False,
            "detail": f"Seatbelt 进程清扫探针异常退出（exit {rc}）",
        }
    return {
        "status": "passed",
        "ok": True,
        "detail": "已通过（同组僵尸与同会话进程清扫正常）",
    }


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
    if info.static_preview and info.static_preview.configured:
        flags = ["已启用" if info.static_preview.enabled else "未启用"]
        if info.static_preview.enabled and info.static_preview.auto_preview:
            flags.append("自动预览")
        if info.static_preview.watch:
            flags.append(f"监听 {len(info.static_preview.watch)} 项")
        parts.append(f"网页静态预览（{'·'.join(flags)}）")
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


def _show_preview_status(pid: str, ui: UI) -> int:
    """Read-only overview of a project's WeChat, Android & iOS preview registrations."""
    from ..previews import android as android_preview
    from ..previews import ios as ios_preview
    from ..previews import wechat as wechat_preview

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
    from .. import guides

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

    if preview_line := _preview_status_summary(info):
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


def _preview_hints(info: Project) -> list[str]:
    """Concise CLI registration hints for single-repo projects (open-source generic)."""
    if len(info.repos) != 1:
        return []
    from ..preview import is_bugpilot_source
    from ..previews import static as static_preview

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
    if (db.home() / "bugpilot.sqlite3").is_file():
        if db.admin_initialized():
            return "请在本机终端运行 bugpilot admin 查看管理员邀请码。"
        if db.has_admin():
            return "旧版未保留管理员码。在本机运行 bugpilot admin-code 可重新生成，确认换码后已有管理员会话将退出。"
    return "首次使用，请在本机终端运行 bugpilot admin-code 创建管理员邀请码。"


def _services_ready(report: dict) -> bool:
    return not report["lan"]["binding_stale"] and all(
        item["healthy"] for item in report["services"].values()
    )


def _repair_tools(system):
    if system == "linux":
        return ("git", "bwrap", "fd", "rg")
    return ("git", "sandbox-exec", "fd")


def _project_readiness(
    info: Project, report: dict | None, repositories: list[dict]
) -> dict:
    """Local prerequisites only. No tests or preview builds are run by these checks."""
    project_ready = bool(info.repos) and not info.blockers
    services_ready = _services_ready(report) if report else None
    pi_ready = report["agent"]["pi_ready"] if report else None
    sandbox_ready = bool(
        report
        and report["host"]["supported"]
        and report["sqlite"]["quick_check"] == "ok"
        and all(
            report["tools"].get(tool)
            for tool in _repair_tools(report["host"].get("os_name"))
        )
    )
    sdks_ready = bool(repositories) and all(repo["sdks_ready"] for repo in repositories)
    previews = {}
    for kind, preview in (
        ("static", info.static_preview),
        ("wechat", info.wechat),
        ("android", info.android),
        ("ios", info.ios),
    ):
        enabled = bool(preview and preview.configured and preview.enabled)
        previews[kind] = {
            "configured": bool(preview and preview.configured),
            "enabled": enabled,
            "ready": bool(
                enabled
                and preview
                and not preview.reasons
                and getattr(preview, "build_ready", True)
            ),
        }
    return {
        "services_ready": services_ready,
        "pi_ready": pi_ready,
        "project_ready": project_ready,
        "repair_ready": bool(
            project_ready and info.enabled and pi_ready and sandbox_ready
        ),
        "all_sdks_ready": sdks_ready,
        "verification_ready": project_ready and sandbox_ready and sdks_ready,
        "previews": previews,
    }


def _readiness_summary(readiness: dict) -> str:
    states = [
        f"{label}{'就绪' if readiness[key] else '待核对'}"
        for label, key in (
            ("服务", "services_ready"),
            ("项目", "project_ready"),
            ("修复", "repair_ready"),
            ("验证环境", "verification_ready"),
        )
    ]
    for kind, label in (
        ("static", "网页静态预览"),
        ("wechat", "微信"),
        ("android", "Android"),
        ("ios", "iOS"),
    ):
        preview = readiness["previews"][kind]
        if preview["configured"]:
            status = (
                "就绪"
                if preview["ready"]
                else "待核对"
                if preview["enabled"]
                else "未启用"
            )
            states.append(label + status)
    if not any(p["configured"] for p in readiness["previews"].values()):
        states.append("预览未配置")
    return " · ".join(states)


def _registration_readiness(
    info: Project, *, cached_doctor: dict | None = None
) -> dict:
    from .. import guides
    from ..inspect_env import registration_sdks

    # A post-registration diagnostic must not turn a committed registration into a retry.
    report = None
    try:
        report = cached_doctor if cached_doctor is not None else _doctor_report()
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
                "guide_status": item["guide_status"],
                "baseline_files": item["baseline_files"],
                "uncommitted_files": item["uncommitted_files"],
            }
            for item in g_report["repositories"]
        ]
        guides_ready = bool(guide_repos) and all(item["ready"] for item in guide_repos)
    except (OSError, ValueError, sqlite3.Error):
        pass
    return {
        **_project_readiness(info, report, repositories),
        "guides_ready": guides_ready,
        "guide_repositories": guide_repos,
        "repositories": repositories,
    }


def _show_registration(info: Project, ui: UI, readiness: dict) -> None:
    show(info, qr=True, ui=ui)
    ui.write("接入检查")
    ui.write("  " + _readiness_summary(readiness))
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
    from .. import tunnel

    try:
        return tunnel.ready(recover=recover)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"外网隧道检查失败：{exc}", file=sys.stderr)
        return False


def tunnel_available(
    *, recover: bool = False, probe: Callable[[], bool] = tunnel_running
) -> bool:
    with db.connect() as conn:
        managed = managed_tunnel(conn)
    return managed_tunnel_ready(recover=recover) if managed else probe()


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
    from ..previews import android, ios, wechat

    agent = report["agent"]
    print(f"BugPilot {__version__} · {db.home()}")
    print("Python：", report["python"], " · Agent：", agent["active"])
    print(_NODE_HINT)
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
    sweep = report.get("sandbox_sweep") or {}
    if sweep:
        sweep_status = sweep.get("status")
        sweep_label = (
            "通过"
            if sweep_status == "passed"
            else "跳过"
            if sweep_status == "skipped"
            else "失败"
        )
        detail = sweep.get("detail") or ""
        print(f"Seatbelt 进程清扫：{sweep_label}" + (f"（{detail}）" if detail else ""))
    print("SQLite：", report["sqlite"]["quick_check"], report["sqlite"]["journal_mode"])
    _show_storage(report["storage"], UI(plain=True))
    external = report["external"]
    print("Access：", "已配置" if external["configured"] else "未配置，外网拒绝访问")
    for info in report["projects"]:
        print(
            info["id"],
            info["name"],
            "；".join(info["blockers"]) or ("启用" if info["enabled"] else "暂停"),
            _readiness_summary(info["readiness"]),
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
    if report["sqlite"]["quick_check"] != "未初始化":
        print(*wechat.doctor(), sep="\n")
        print(*android.doctor(), sep="\n")
        print(*ios.doctor(), sep="\n")
    for item in report["services"].values():
        print(item["url"], "正常" if item["healthy"] else "检查失败：" + item["error"])
    return 0 if report["ok"] else 1


@db.read_only()
def _doctor_report(
    *, check_projects: bool = False, tunnel_probe: Callable[[], bool] = tunnel_running
) -> dict:
    import httpx
    import ssl
    from .. import host as host_mod

    host_status = host_mod.probe_host(check_desktop=True)
    cert = db.home() / "caddy/data/caddy/pki/authorities/local/root.crt"
    exists = (db.home() / "bugpilot.sqlite3").is_file()
    with db.connect() if exists else nullcontext(None) as conn:
        config = agents.config(conn)
        quick = conn.execute("PRAGMA quick_check").fetchone()[0] if conn else "未初始化"
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0] if conn else ""
        cloud = db.cloud(conn) if conn else None
        project_rows = (
            [
                db.project(conn, row)
                for row in conn.execute("SELECT * FROM projects ORDER BY id")
            ]
            if conn
            else []
        )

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
    for tool in (*_repair_tools(sys.platform), "caddy", "cloudflared"):
        found = shutil.which(tool)
        tools[tool] = found
        if tool != "cloudflared":
            ok = ok and bool(found)

    sandbox_sweep = probe_sandbox_sweep()
    if not sandbox_sweep["ok"]:
        ok = False

    stale = binding_stale()
    if stale:
        ok = False

    has_external = any(info.url != (info.lan_url or "") for info in project_rows)
    tunnel_up: bool | None = None
    if has_external:
        tunnel_up = tunnel_available(probe=tunnel_probe)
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

    from .. import guides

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
    report = {
        "version": __version__,
        "data_home": str(db.home()),
        "python": sys.version.split()[0],
        "admin_initialized": exists and db.admin_initialized(),
        "host": host_status.to_dict(),
        "agent": agent_payload,
        "tools": tools,
        "sandbox_sweep": sandbox_sweep,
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
    if check_projects:
        from ..inspect_env import registration_sdks

        report["storage"] = _storage_report()
        for item, info in zip(report["projects"], project_rows):
            item["readiness"] = _project_readiness(
                info, report, registration_sdks(info.repos, pid=info.id)
            )
    return report


def _run_inspect_command(args: argparse.Namespace, ui: UI) -> int:
    from ..inspect_env import inspect_project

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
    ui: UI | None = None,
    *,
    verbose: bool = False,
    as_json: bool = False,
    allow_repair: bool = True,
    report_fn: Callable[..., dict],
    service_command: Callable[[str], int],
) -> int:
    ui = ui or UI()
    if as_json or not ui.styled:
        report = report_fn(check_projects=True)
        if as_json:
            if not report["ok"]:
                report["error_kind"] = "unavailable"
            report["projects"] = [
                {
                    k: item[k]
                    for k in (
                        "id",
                        "enabled",
                        "access",
                        "auto_merge",
                        "repo_count",
                        "readiness",
                    )
                }
                for item in report["projects"]
            ]
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0 if report["ok"] else 1
        return _doctor_plain(report)
    ui.banner("BugPilot 系统体检", f"v{__version__}")
    ui.kv("数据根", shorten_path(db.home()), label_width=10)
    with ui.spinner("正在检测运行环境、服务商与本地服务…"):
        report = report_fn(check_projects=True)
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
        f"{ui.bold(agent['active'])}  {ui.dim(f'（每 {agent["interval_minutes"]} 分钟自动扫描）')}",
        status="info",
        label_width=12,
    )
    ui.note(_NODE_HINT)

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
    sweep = report.get("sandbox_sweep") or {}
    if sweep:
        sweep_status = sweep.get("status")
        detail = str(sweep.get("detail") or "")
        if sweep_status == "passed":
            ui.kv(
                "沙箱清扫",
                ui.green(detail or "已通过"),
                status="ok",
                label_width=12,
            )
        elif sweep_status == "skipped":
            ui.kv(
                "沙箱清扫",
                ui.yellow(detail or "已跳过"),
                status="warn",
                label_width=12,
            )
        else:
            issues += 1
            ui.kv(
                "沙箱清扫",
                ui.red(detail or "失败"),
                status="err",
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
        ui.bar(_readiness_summary(info["readiness"]))

    _show_storage(report["storage"], ui)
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
    from ..previews import wechat

    wx_lines = list(wechat.doctor()) if quick != "未初始化" else []
    if wx_lines:
        ui.section("微信预览离线预检", "不影响退出码")
        for line in wx_lines:
            ui.bar(ui.dim(line))

    # Android 与 iOS 安装包同样只做本机离线预检。
    from ..previews import android, ios

    apk_lines = list(android.doctor()) if quick != "未初始化" else []
    if apk_lines:
        ui.section("Android 预览离线预检", "不影响退出码")
        for line in apk_lines:
            ui.bar(ui.dim(line))

    ipa_lines = list(ios.doctor()) if quick != "未初始化" else []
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
    if allow_repair and ui.raw_tty and (service_down or stale_binding):
        repair_opts = [
            Option(
                "restart",
                "立即运行 bugpilot restart",
                "重启网页服务并重绑局域网地址",
            ),
            Option("start", "立即运行 bugpilot start", "启动后台服务并检查隧道"),
            Option("exit", "稍后手动处理", "直接退出"),
        ]
        choice = ui.select(
            "是否尝试自动恢复服务？", repair_opts, default=2, allow_cancel=True
        )
        if choice in ("restart", "start"):
            result = service_command(choice)
            if result:
                return result
            ui.note("已执行恢复命令，正在重新检查服务。")
            return doctor(
                ui,
                verbose=verbose,
                allow_repair=False,
                report_fn=report_fn,
                service_command=service_command,
            )
    return 1


_STORAGE_ENTRIES = 2048
_STORAGE_DEPTH = 16
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
_STORAGE_LABELS = {
    "database": "SQLite 与日志文件",
    "attachments": "附件",
    "logs": "运行与服务日志",
    "backups": "升级备份",
    "certificates": "证书与密钥",
    "configuration": "接入与服务配置",
    "artifacts": "安装包与二维码",
    "cache": "依赖缓存",
    "previews": "预览",
    "worktrees": "隔离工作树",
}
_STORAGE_HINTS = (
    "升级备份仅含数据库及受管 Caddy 配置。请另行安全备份附件、证书、密钥和其他配置。",
    "恢复前保留当前数据，在隔离副本核对版本、快照摘要和数据库完整性，勿直接覆盖现库。详见 docs/INSTALL.md。",
    "可运行 bugpilot clean --dry-run 预演清理历史工作树。占用量不代表可释放空间。",
)
_CLEAN_HINT = "此命令仅处理符合条件的历史工作树和明确指定的已合入分支。请另行备份重要数据，运行 bugpilot doctor 查看占用和恢复提示。"


@contextmanager
def _storage_directory(path: Path):
    """Open each component without following user-controlled links."""
    path = path.absolute()
    if ".." in path.parts or len(path.parts) < 2:
        raise OSError("无效统计目录")
    # Darwin exposes temporary directories through these system aliases.
    if sys.platform == "darwin" and path.parts[1] in {"tmp", "var"}:
        path = Path("/private", *path.parts[1:])
    fd = os.open(path.anchor, _DIRECTORY_FLAGS)
    try:
        for name in path.parts[1:]:
            child = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _free_bytes() -> int | None:
    try:
        with _storage_directory(db.home()) as fd:
            info = os.fstatvfs(fd)
            return info.f_bavail * info.f_frsize
    except OSError:
        return None


def _storage_usage(
    *folders: Path, files: tuple[Path, ...] = (), backups: bool = False
) -> dict:
    """Bound work per category. Only inspect metadata, never open individual files."""
    remaining = _STORAGE_ENTRIES
    size = snapshots = 0
    partial = False

    def record(info: os.stat_result, snapshot: bool = False) -> None:
        nonlocal size, snapshots, partial
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            partial = True
            return
        size += info.st_size
        if snapshot:
            snapshots += 1

    def visit(fd: int, depth: int) -> None:
        nonlocal remaining, partial
        with os.scandir(fd) as entries:
            for item in entries:
                if not remaining:
                    partial = True
                    return
                remaining -= 1
                try:
                    info = item.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode) and depth < _STORAGE_DEPTH:
                        child = os.open(item.name, _DIRECTORY_FLAGS, dir_fd=fd)
                        try:
                            visit(child, depth + 1)
                        finally:
                            os.close(child)
                    else:
                        record(
                            info,
                            backups and depth == 2 and item.name == "bugpilot.sqlite3",
                        )
                except OSError:
                    partial = True

    for path in files:
        try:
            with _storage_directory(path.parent) as parent:
                record(os.stat(path.name, dir_fd=parent, follow_symlinks=False))
        except FileNotFoundError:
            pass
        except OSError:
            partial = True
    for path in folders:
        try:
            with _storage_directory(path) as fd:
                visit(fd, 1)
        except FileNotFoundError:
            pass
        except OSError:
            partial = True

    result = {"bytes": size, "partial": partial}
    if backups:
        result["database_snapshots"] = snapshots
    return result


def _storage_report() -> dict:
    home = db.home()
    database = tuple(
        home / f"bugpilot.sqlite3{suffix}"
        for suffix in ("", "-wal", "-shm", "-journal")
    )
    config = tuple(
        home / name
        for name in (
            "site.toml",
            "site.token",
            "site.pending",
            "domain.toml",
            "caddy/Caddyfile",
        )
    )
    usage = {
        "database": _storage_usage(files=database),
        "attachments": _storage_usage(home / "attachments"),
        "logs": _storage_usage(home / "logs"),
        "backups": _storage_usage(home / "backups", backups=True),
        "certificates": _storage_usage(
            home / "certs", home / "caddy/data", home / "wechat"
        ),
        "configuration": _storage_usage(home / "caddy/config", files=config),
        "artifacts": _storage_usage(
            home / "apks", home / "ipas", home / "qr", home / "notify"
        ),
    }
    # Keep the configured path intact: resolve() would silently dereference links.
    for name in ("cache", "previews", "worktrees"):
        configured = os.environ.get(f"BUGPILOT_{name.upper()}")
        try:
            location = (
                Path(configured).expanduser()
                if configured
                else Path.home() / ".bugpilot" / name
            )
        except RuntimeError:
            usage[name] = {"bytes": 0, "partial": True}
        else:
            usage[name] = _storage_usage(location)
    return {"free_bytes": _free_bytes(), "usage": usage, "hints": list(_STORAGE_HINTS)}


def _free_space_summary(free: int | None) -> str:
    return "数据盘可用空间" + ("未知" if free is None else " " + _format_bytes(free))


def _show_storage_hint(ui: UI) -> None:
    ui.write(
        f"{_free_space_summary(_free_bytes())} · 占用与备份见 bugpilot doctor · 清理预演用 bugpilot clean --dry-run"
    )


def _show_storage(storage: dict, ui: UI) -> None:
    if ui.styled:
        ui.section("本机存储占用", _free_space_summary(storage["free_bytes"]))
    else:
        ui.write("本机存储占用 · " + _free_space_summary(storage["free_bytes"]))
    usage = storage["usage"]
    for key, label in _STORAGE_LABELS.items():
        item = usage[key]
        text = _format_bytes(item["bytes"])
        if key == "backups":
            text += f" · 数据库快照文件 {item['database_snapshots']} 个（未校验）"
        if item["partial"]:
            text += "（仅部分统计）"
        if ui.styled:
            ui.kv(label, text, label_width=18)
        else:
            ui.write(f"  {label}：{text}")
    for hint in storage["hints"]:
        ui.note(hint)


def _format_bytes(size: int) -> str:
    if size >= 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024 * 1024):.2f} GiB"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MiB"
    if size >= 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size} B"


def _make_clean_progress_callback(prog):
    last_phase = ""

    def _on_progress(event) -> None:
        nonlocal last_phase
        phase = str(event.phase)
        force = phase != last_phase
        last_phase = phase
        if phase == "scan":
            prog.update(
                f"正在扫描历史隔离工作树（{event.item or '全部项目'}）…",
                current=None,
                total=None,
                force=force,
            )
        elif phase == "size":
            prog.update(
                f"统计占盘空间：{event.item} · 累计 {_format_bytes(int(event.bytes_done))}",
                current=int(event.current),
                total=int(event.total),
                force=force,
            )
        elif phase == "branches":
            prog.update(
                f"检查已合入修复分支：{event.item}",
                current=int(event.current),
                total=int(event.total),
                force=force,
            )
        elif phase == "remove":
            prog.update(
                f"清理工作树：{event.item} · 已释放 {_format_bytes(int(event.bytes_done))} / {_format_bytes(int(event.bytes_total))}",
                current=int(event.current),
                total=int(event.total),
                force=force,
            )
        elif phase == "prune":
            prog.update(
                f"清理 Git worktree 元数据：{event.item}",
                current=int(event.current),
                total=int(event.total),
                force=force,
            )
        elif phase == "delete_branches":
            prog.update(
                f"删除已合入分支：{event.item}",
                current=int(event.current),
                total=int(event.total),
                force=force,
            )
        elif phase == "cancelling":
            prog.update(
                f"收到中断信号，正在完成当前目录 {event.item} 并收尾（再次 Ctrl+C 强制退出）…",
                current=int(event.current),
                total=int(event.total),
                force=True,
            )

    return _on_progress


def _clean_worktrees_command(args: argparse.Namespace, ui: UI) -> int:
    from .. import repair

    as_json = bool(getattr(args, "as_json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    confirmed = bool(getattr(args, "yes", False))
    include_branches = bool(getattr(args, "branches", False))
    requested_pid = (getattr(args, "project", None) or "").strip() or None
    scope = requested_pid or "全部项目"

    with ui.progress(
        f"正在扫描历史隔离工作树（{scope}）…",
        enabled=not as_json,
    ) as prog:
        preview = repair.clean_worktrees(
            project_id=requested_pid,
            include_branches=include_branches,
            dry_run=True,
            on_progress=_make_clean_progress_callback(prog),
        )
    candidates = list(preview["candidates"])  # type: ignore[arg-type]
    merged_branches = list(preview["merged_branches"])  # type: ignore[arg-type]
    planned_bytes = int(preview["planned_bytes"])  # type: ignore[arg-type]
    planned_skipped = len(preview["skipped"])  # type: ignore[arg-type]

    if dry_run or (not candidates and not merged_branches):
        if as_json:
            print(json.dumps(preview, ensure_ascii=False, indent=2))
            return 0
        title = "历史隔离工作树检查（预览）" if dry_run else "历史隔离工作树清理"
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
            ui.note(_CLEAN_HINT)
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
            print(_CLEAN_HINT)
        return 0

    if not confirmed and (as_json or not ui.can_confirm):
        raise ValueError(
            "清理历史工作树需在交互终端确认，或显式传入 --yes（仅预览请传 --dry-run）"
        )

    if not confirmed:
        if ui.styled:
            ui.banner("确认清理历史隔离工作树", scope)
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

    with ui.progress(
        f"正在清理 {len(candidates)} 个历史隔离工作树…",
        enabled=not as_json,
    ) as prog:
        executed = repair.clean_worktrees(
            project_id=requested_pid,
            include_branches=include_branches,
            dry_run=False,
            plan=preview,
            on_progress=_make_clean_progress_callback(prog),
        )
    if as_json:
        print(json.dumps(executed, ensure_ascii=False, indent=2))
        return 130 if executed.get("interrupted") else 0
    removed_cnt = len(executed["removed_worktrees"])  # type: ignore[arg-type]
    reclaimed_str = _format_bytes(int(executed["reclaimed_bytes"]))  # type: ignore[arg-type]
    deleted_br = list(executed["deleted_branches"])  # type: ignore[arg-type]
    remaining_cnt = len(executed.get("remaining_worktrees") or [])  # type: ignore[arg-type]
    extra_skipped = max(0, len(executed["skipped"]) - planned_skipped)  # type: ignore[arg-type]
    if executed.get("interrupted"):
        if ui.styled:
            ui.banner("已中断历史工作树清理", scope)
            ui.warn("收到中断信号，已安全停止并完成已删仓库的 worktree 元数据清理。")
            ui.ok(
                f"已移除 {removed_cnt}/{len(candidates)} 个历史工作树，释放空间 {reclaimed_str}，剩余 {remaining_cnt} 个未处理。"
            )
            if include_branches and deleted_br:
                ui.ok(f"已删除 {len(deleted_br)} 条已合入主分支的本地修复分支。")
            ui.end()
        else:
            print(
                f"已中断清理：已移除 {removed_cnt}/{len(candidates)} 个历史工作树，释放 {reclaimed_str}，剩余 {remaining_cnt} 个未处理。"
            )
        return 130
    if ui.styled:
        ui.banner("已完成历史工作树清理", scope)
        ui.ok(f"已移除 {removed_cnt} 个历史工作树，释放空间 {reclaimed_str}。")
        if extra_skipped:
            ui.warn(f"清理前复核发现 {extra_skipped} 个工作树状态已变化，已自动跳过。")
        if include_branches:
            ui.ok(f"已删除 {len(deleted_br)} 条已合入主分支的本地修复分支。")
        ui.end()
    else:
        print(f"已移除 {removed_cnt} 个历史工作树，释放 {reclaimed_str}。")
        if extra_skipped:
            print(f"清理前复核跳过 {extra_skipped} 个状态已变化的工作树。")
    return 0
