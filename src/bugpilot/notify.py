"""Notification queue and delivery via local wecom-cli 1.3.x.

Two channels share one pipeline: Enterprise WeChat messages and enterprise mail
(``mail send``). Both are enqueued at the same lifecycle nodes and drained by the
same background worker.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from . import db, host
from .models import (
    MeWecomStatus,
    NotifyEventOption,
    NotifyStatus,
    WecomBindPoll,
    WecomBindResult,
    WecomBindStart,
    WecomSession,
    WecomUser,
)

# 全量 19 个流程通知节点：(事件代码, 中文名称, 默认接收对象角色)
EVENT_SPECS: tuple[tuple[str, str, str], ...] = (
    ("bug.created", "新 Bug 提报", "管理员"),
    ("repair.modified", "自动修复完成（待审核）", "管理员"),
    ("repair.manual", "自动修复失败 / 转人工", "管理员"),
    ("repair.more", "需要补充信息", "提报人"),
    ("bug.retry", "补充完成，重新排队", "管理员"),
    ("preview.qr_ready", "微信预览二维码就绪", "提报人"),
    ("preview.qr_failed", "微信预览构建或出码失败", "管理员"),
    ("preview.apk_ready", "Android 安装包就绪", "提报人"),
    ("preview.apk_failed", "Android 构建失败", "管理员"),
    ("preview.ipa_ready", "iOS 安装包就绪", "提报人"),
    ("preview.ipa_failed", "iOS 构建失败", "管理员"),
    ("preview.web_ready", "隔离 / 静态预览就绪", "提报人"),
    ("preview.web_failed", "隔离 / 静态预览启动失败", "管理员"),
    ("bug.released", "管理员发布复测", "提报人"),
    ("bug.reopened", "复测打回", "管理员"),
    ("bug.closed", "Bug 确认关闭", "管理员与提报人"),
    ("merge.waiting", "自动合入等待本地改动", "管理员"),
    ("merge.done", "自动合入基线完成", "管理员"),
    ("merge.manual", "自动合入冲突 / 转人工", "管理员"),
)
EVENT_MAP: dict[str, tuple[str, str]] = {
    code: (label, target) for code, label, target in EVENT_SPECS
}
ALL_EVENT_CODES: tuple[str, ...] = tuple(code for code, _, _ in EVENT_SPECS)

_WECOM_ID = re.compile(r"^[A-Za-z0-9._-]{1,256}\Z")
_MARKDOWN_MAX_BYTES = 20480
_CLI_TIMEOUT = 20
_MAX_ATTEMPTS = 3
_RETRY_DELAYS = (30, 120, 600)
_AUTH_RETRY_CODES = frozenset({850003, 853004})
_PERMISSION_FATAL_CODES = frozenset({853006})
_RATE_LIMIT_CODES = frozenset({45009, 45033})
_RATE_LIMIT_RE = re.compile(
    r"rate\s*limit|too\s*many|freq|频率|频控|超限|过于频繁", re.IGNORECASE
)
_AUTH_RETRY_DELAY = 900
_RATE_LIMIT_DELAY = 60
_CHANNEL_RETRY_TTL_SECONDS = 86400
_DRAIN_MAX_ROUNDS = 4
_SEND_PACING_SECONDS = 0.25
_SESSIONS_CACHE_TTL = 2.0
_PRIORITIES = {0: "P0 紧急", 1: "P1 高", 2: "P2 中", 3: "P3 低"}
_BIND_TTL_SECONDS = 180
_BIND_MAX_VERIFY_ATTEMPTS = 5
_BOT_QR_MAX_BYTES = 5 * 1024 * 1024

_sessions_cache_lock = threading.Lock()
_sessions_cache_at = 0.0
_sessions_cache_items: list[WecomSession] = []

# 邮件模板：沿用界面令牌与方块灯语（黄=待你处理、粉=需要人工、青绿=已完成、白=新提报或重新排队）
_MAIL_FONT = (
    "-apple-system,BlinkMacSystemFont,'PingFang SC','Hiragino Sans GB',"
    "'Microsoft YaHei',Arial,sans-serif"
)
_MAIL_MONO = "'SF Mono',Menlo,Consolas,'Courier New',monospace"
_MAIL_PAPER = "#FFF8E7"
_MAIL_INK = "#111111"
_MAIL_DIM = "#6B6B6B"
_MAIL_LINE = "#E5DFD2"
_MAIL_LAMPS: dict[str, tuple[str, str]] = {
    "bug.created": ("#FFFFFF", "新提报"),
    "repair.modified": ("#FFD60A", "待你处理"),
    "repair.manual": ("#FF5D8F", "需要人工"),
    "repair.more": ("#FFD60A", "待你处理"),
    "bug.retry": ("#FFFFFF", "重新排队"),
    "preview.qr_ready": ("#FFD60A", "待你处理"),
    "preview.qr_failed": ("#FF5D8F", "需要人工"),
    "preview.apk_ready": ("#FFD60A", "待你处理"),
    "preview.apk_failed": ("#FF5D8F", "需要人工"),
    "preview.ipa_ready": ("#FFD60A", "待你处理"),
    "preview.ipa_failed": ("#FF5D8F", "需要人工"),
    "preview.web_ready": ("#FFD60A", "待你处理"),
    "preview.web_failed": ("#FF5D8F", "需要人工"),
    "bug.released": ("#FFD60A", "待你处理"),
    "bug.reopened": ("#FF5D8F", "需要人工"),
    "bug.closed": ("#C6F432", "已完成"),
    "merge.waiting": ("#FFD60A", "待你处理"),
    "merge.done": ("#C6F432", "已完成"),
    "merge.manual": ("#FF5D8F", "需要人工"),
}
_MAIL_TEST_LAMP = ("#4CC9F0", "测试邮件")
_PRIORITY_BG = {0: "#FF5D8F", 1: "#FFD60A"}


class NotifyError(RuntimeError):
    """Raised when calling wecom-cli fails with a user-actionable reason."""

    def __init__(self, message: str, *, errcode: int | None = None) -> None:
        super().__init__(message)
        self.errcode = errcode


def event_options() -> list[NotifyEventOption]:
    return [
        NotifyEventOption(code=code, label=label, default_target=target)
        for code, label, target in EVENT_SPECS
    ]


def validate_events(events: list[str]) -> list[str]:
    cleaned: list[str] = []
    for item in events:
        if item not in EVENT_MAP:
            raise ValueError(f"不支持的通知事件：{item}")
        if item not in cleaned:
            cleaned.append(item)
    return cleaned


def is_enabled(conn: sqlite3.Connection) -> bool:
    return db.setting(conn, "notify_enabled") == "1"


def set_enabled(conn: sqlite3.Connection, enabled: bool) -> None:
    db.save_setting(conn, "notify_enabled", "1" if enabled else "0")
    if not enabled:
        conn.execute("DELETE FROM notifications WHERE status IN ('queued','sending')")


def mail_enabled(conn: sqlite3.Connection) -> bool:
    return db.setting(conn, "notify_mail_enabled") == "1"


def set_mail_enabled(conn: sqlite3.Connection, enabled: bool) -> None:
    db.save_setting(conn, "notify_mail_enabled", "1" if enabled else "0")
    if not enabled:
        conn.execute(
            "DELETE FROM mail_notifications WHERE status IN ('queued','sending')"
        )


def _trusted_cli_paths() -> list[Path]:
    home = Path.home().resolve()
    candidates: list[Path] = []
    n_prefix = os.getenv("N_PREFIX", "").strip()
    if n_prefix:
        prefix_path = Path(n_prefix).expanduser()
        if prefix_path in (home / ".n", Path("/usr/local"), Path("/opt/homebrew")):
            candidates.append(prefix_path / "bin" / "wecom-cli")
    for folder in host.version_manager_bins(home, include_host_bins=True):
        candidates.append(Path(folder) / "wecom-cli")
    return list(dict.fromkeys(candidates))


def cli_binary() -> Path | None:
    override = os.getenv("BUGPILOT_WECOM_CLI", "").strip()
    if override:
        path = Path(override)
        if path.is_file() and os.access(path, os.X_OK):
            return path
        return None
    for candidate in _trusted_cli_paths():
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved.is_file() and os.access(resolved, os.X_OK):
            return candidate
    return None


def _cli_env(binary: Path) -> dict[str, str]:
    env = dict(os.environ)
    home = Path.home().resolve()
    extra_bins = [
        str(binary.parent),
        *host.version_manager_bins(home, include_host_bins=True),
        "/usr/bin",
        "/bin",
    ]
    current = env.get("PATH", "")
    parts = [p for p in (*extra_bins, *current.split(":")) if p]
    env["PATH"] = ":".join(dict.fromkeys(parts))
    env.setdefault("LANG", "en_US.UTF-8")
    return env


def _parse_json(text: str) -> dict:
    raw = text.strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw, strict=False)
        return data if isinstance(data, dict) else {}
    except ValueError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(raw[start : end + 1], strict=False)
            return data if isinstance(data, dict) else {}
        except ValueError:
            pass
    return {}


def _format_cli_error(proc: subprocess.CompletedProcess[str], payload: dict) -> str:
    errcode = payload.get("errcode")
    errmsg = str(payload.get("errmsg") or "").strip()
    help_msg = str(payload.get("help_message") or "").strip()
    if errcode == 850003:
        detail = "机器人权限已过期（850003）"
        if help_msg:
            detail += "：" + help_msg.replace("\\n", "\n")[:600]
        return detail
    if errcode == 853004:
        return "企业微信授权已过期（853004），请运行 wecom-cli auth init 重新授权"
    if errcode == 853006:
        return "当前企业无权调用该 wecom-cli 接口（853006）"
    if errcode:
        msg = f"wecom-cli 返回错误 {errcode}"
        if errmsg:
            msg += f"：{errmsg[:240]}"
        if help_msg:
            msg += "；" + help_msg.replace("\\n", " ")[:400]
        return msg
    stderr = (proc.stderr or proc.stdout or "").strip()
    if stderr:
        return f"wecom-cli 执行失败（退出码 {proc.returncode}）：{stderr[-300:]}"
    return f"wecom-cli 执行失败（退出码 {proc.returncode}）"


def _run_cli(*args: str, timeout: int = _CLI_TIMEOUT) -> tuple[dict, str]:
    binary = cli_binary()
    if not binary:
        raise NotifyError("未找到本机 wecom-cli，请先安装 @wecom/cli 并完成授权")
    try:
        proc = subprocess.run(
            [str(binary), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_cli_env(binary),
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NotifyError(f"wecom-cli 调用超时（>{timeout}s）") from exc
    except OSError as exc:
        raise NotifyError(f"无法启动 wecom-cli：{exc}") from exc
    payload = _parse_json(proc.stdout)
    raw_code = payload.get("errcode")
    errcode = (
        raw_code
        if isinstance(raw_code, int) and not isinstance(raw_code, bool)
        else None
    )
    if errcode not in (None, 0):
        raise NotifyError(_format_cli_error(proc, payload), errcode=errcode)
    if proc.returncode != 0:
        raise NotifyError(_format_cli_error(proc, payload), errcode=errcode)
    return payload, (proc.stdout or "").strip()


def probe_cli() -> tuple[bool, str, bool, str]:
    """Return (cli_ready, version, auth_ready, auth_detail) without leaking secrets."""
    binary = cli_binary()
    if not binary:
        return False, "", False, "未检测到本机 wecom-cli"
    version = ""
    try:
        _, out = _run_cli("--version", timeout=5)
        version = out.splitlines()[0].strip()[:80] if out else ""
    except NotifyError as exc:
        return False, "", False, str(exc)
    try:
        _, auth_out = _run_cli("auth", "show", timeout=8)
    except NotifyError as exc:
        return True, version, False, str(exc)
    lines = [line.strip() for line in auth_out.splitlines() if line.strip()]
    authorized = any(
        line.lower().startswith("status:") and "authorized" in line.lower()
        for line in lines
    )
    safe_lines = [
        line for line in lines if line.lower().startswith(("status:", "bot id:"))
    ]
    detail = (
        "；".join(safe_lines) if safe_lines else ("已授权" if authorized else "未授权")
    )
    return True, version, authorized, detail


def search_users(keyword: str) -> list[WecomUser]:
    q = keyword.strip()
    if not q:
        return []
    req = json.dumps({"keywords": [q], "search_mode": "list"}, ensure_ascii=False)
    payload, _ = _run_cli("contact", "users", "search", "--json", req, timeout=15)
    raw_users = payload.get("users")
    if not isinstance(raw_users, list):
        return []
    result: list[WecomUser] = []
    for item in raw_users:
        if not isinstance(item, dict):
            continue
        uid = str(item.get("userid") or "").strip()
        if not uid or not _WECOM_ID.fullmatch(uid):
            continue
        depts = item.get("departments")
        result.append(
            WecomUser(
                userid=uid,
                name=str(item.get("name") or uid)[:128],
                alias=str(item.get("alias") or "")[:64],
                departments=[str(d) for d in depts] if isinstance(depts, list) else [],
                email=str(item.get("email") or "")[:128],
            )
        )
    return result


def list_sessions() -> list[WecomSession]:
    payload, _ = _run_cli(
        "message", "aibot", "sessions", "list", "--json", "{}", timeout=15
    )
    raw = payload.get("sessions")
    if not isinstance(raw, list):
        return []
    result: list[WecomSession] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("chat_id") or "").strip()
        if not cid or not _WECOM_ID.fullmatch(cid):
            continue
        result.append(
            WecomSession(
                chat_id=cid,
                chat_name=str(item.get("chat_name") or cid)[:128],
                chat_type=str(item.get("chat_type") or "")[:32],
                last_msg_time=str(item.get("last_msg_time") or "")[:64],
            )
        )
    return result


def _list_sessions_cached() -> list[WecomSession]:
    """Short in-process cache for bind polling to avoid hammering wecom-cli."""
    global _sessions_cache_at, _sessions_cache_items
    ttl = 0.0 if os.getenv("BUGPILOT_NOTIFY_NO_WAKE") else _SESSIONS_CACHE_TTL
    if ttl <= 0:
        return list_sessions()
    now = time.monotonic()
    with _sessions_cache_lock:
        if _sessions_cache_items and (now - _sessions_cache_at) < ttl:
            return list(_sessions_cache_items)
    fresh = list_sessions()
    with _sessions_cache_lock:
        _sessions_cache_at = time.monotonic()
        _sessions_cache_items = list(fresh)
    return fresh


def _truncate_utf8(text: str, limit: int = _MARKDOWN_MAX_BYTES) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    suffix = "\n…（内容过长已截断）"
    budget = limit - len(suffix.encode("utf-8"))
    cut = encoded[:budget].decode("utf-8", "ignore").rstrip()
    return cut + suffix


def _send_markdown(chat_id: str, content: str) -> None:
    req = json.dumps(
        {
            "chat_id": chat_id,
            "msg_type": "markdown",
            "markdown": {"content": _truncate_utf8(content)},
        },
        ensure_ascii=False,
    )
    payload, _ = _run_cli("message", "aibot", "send", "--json", req)
    if payload.get("success") is False:
        raise NotifyError("wecom-cli 返回发送未成功")


def _upload_image(path: Path) -> str:
    req = json.dumps(
        {"type": "image", "file_path": str(path)},
        ensure_ascii=False,
    )
    payload, _ = _run_cli("media", "upload", "--json", req, timeout=30)
    media_id = str(payload.get("media_id") or "").strip()
    if not media_id:
        raise NotifyError("wecom-cli 上传图片未返回 media_id")
    return media_id


def _send_image(chat_id: str, media_id: str) -> None:
    req = json.dumps(
        {
            "chat_id": chat_id,
            "msg_type": "image",
            "image": {"media_id": media_id},
        },
        ensure_ascii=False,
    )
    payload, _ = _run_cli("message", "aibot", "send", "--json", req)
    if payload.get("success") is False:
        raise NotifyError("wecom-cli 图片消息返回未成功")


def send_test(chat_id: str, label: str = "") -> str:
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise NotifyError("隔离预览副本禁止发送真实企业微信通知")
    if not _WECOM_ID.fullmatch(chat_id):
        raise NotifyError("无效的企业微信会话 ID")
    target = f"（{label}）" if label else ""
    content = (
        f"### BugPilot 通知测试{target}\n"
        "> 企业微信通知通道正常，后续将在 Bug 修复与复测节点自动推送消息。"
    )
    _send_markdown(chat_id, content)
    return "测试消息已发送"


def _bug_url(conn: sqlite3.Connection, project_row: sqlite3.Row, number: int) -> str:
    cf = db.cloud(conn) if project_row["access"] == "both" else None
    base = f"https://{cf.hostname}" if cf else db.lan_url()
    return f"{base}/p/{project_row['id']}/bugs/{number}"


def _project_notify(conn: sqlite3.Connection, pid: str) -> tuple[str, set[str]]:
    row = conn.execute(
        "SELECT wecom_chatid, notify_events FROM project_notify WHERE project_id=?",
        (pid,),
    ).fetchone()
    if not row:
        return "", set(ALL_EVENT_CODES)
    events = set(ALL_EVENT_CODES)
    if row["notify_events"]:
        events = set()
        try:
            parsed = json.loads(row["notify_events"])
            if isinstance(parsed, list):
                events = {
                    item
                    for item in parsed
                    if isinstance(item, str) and item in EVENT_MAP
                }
        except ValueError:
            pass
    return row["wecom_chatid"], events


def _safe_image_rel(image_path: Path | str | None) -> str:
    if not image_path:
        return ""
    home = db.home().resolve()
    wechat_root = (home / "wechat").resolve()
    raw = Path(image_path)
    full = raw if raw.is_absolute() else (home / raw)
    try:
        resolved = full.resolve(strict=True)
    except OSError:
        return ""
    if (
        full.is_symlink()
        or not resolved.is_file()
        or resolved.name != "qr.png"
        or wechat_root not in resolved.parents
    ):
        return ""
    return resolved.relative_to(home).as_posix()


def _resolve_image(rel: str) -> Path | None:
    if not rel or ".." in Path(rel).parts:
        return None
    home = db.home().resolve()
    wechat_root = (home / "wechat").resolve()
    candidate = home / rel
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if (
        candidate.is_symlink()
        or not resolved.is_file()
        or resolved.name != "qr.png"
        or wechat_root not in resolved.parents
    ):
        return None
    return resolved


def _admin_wecom(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT u.id, coalesce(w.wecom_userid,'') AS wecom_userid "
        "FROM users u LEFT JOIN user_wecom w ON w.user_id=u.id "
        "WHERE u.admin=1 ORDER BY u.id LIMIT 1"
    ).fetchone()


def _valid_wecom_id(value: object) -> str:
    text = str(value or "").strip()
    return text if text and _WECOM_ID.fullmatch(text) else ""


def _authorized_user(
    conn: sqlite3.Connection, pid: str, user_id: int
) -> sqlite3.Row | None:
    """历史提报人仍可留在 users 中，只有管理员及当前成员可以接收项目通知。"""
    return conn.execute(
        "SELECT u.id, w.wecom_userid FROM users u "
        "LEFT JOIN user_wecom w ON w.user_id=u.id "
        "WHERE u.id=? AND (u.admin=1 OR EXISTS "
        "(SELECT 1 FROM members WHERE project_id=? AND user_id=u.id))",
        (user_id, pid),
    ).fetchone()


def _resolve_person_targets(
    conn: sqlite3.Connection,
    event: str,
    bug_row: sqlite3.Row,
    actor_id: int | None,
) -> tuple[dict[str, int], bool]:
    """按事件的责任人规则取企业微信 userid 与本地用户 ID；不含项目群，也不通知操作者本人。
    当提报人应收但无有效企业微信绑定时，兜底转通知管理员（仍遵守操作者本人不收）。
    """
    admin_row = _admin_wecom(conn)
    reporter_row = _authorized_user(conn, bug_row["project_id"], bug_row["reporter_id"])

    want_admin = event in {
        "bug.created",
        "repair.modified",
        "repair.manual",
        "bug.retry",
        "preview.qr_failed",
        "preview.apk_failed",
        "preview.ipa_failed",
        "preview.web_failed",
        "bug.reopened",
        "bug.closed",
        "merge.waiting",
        "merge.done",
        "merge.manual",
    }
    want_reporter = event in {
        "repair.more",
        "preview.qr_ready",
        "preview.apk_ready",
        "preview.ipa_ready",
        "preview.web_ready",
        "bug.released",
        "bug.closed",
    }

    admin_uid = _valid_wecom_id(admin_row["wecom_userid"]) if admin_row else ""
    reporter_uid = _valid_wecom_id(reporter_row["wecom_userid"]) if reporter_row else ""
    admin_allowed = bool(
        admin_row and admin_uid and (actor_id is None or admin_row["id"] != actor_id)
    )
    reporter_needed = bool(
        want_reporter
        and reporter_row
        and (actor_id is None or reporter_row["id"] != actor_id)
    )

    targets: dict[str, int] = {}
    fallback = False
    if want_admin and admin_allowed:
        targets[admin_uid] = admin_row["id"]
    if reporter_needed:
        if reporter_uid:
            targets.setdefault(reporter_uid, reporter_row["id"])
        elif admin_allowed:
            targets[admin_uid] = admin_row["id"]
            fallback = True
    return targets, fallback


def _person_targets(
    conn: sqlite3.Connection,
    event: str,
    bug_row: sqlite3.Row,
    actor_id: int | None,
) -> list[str]:
    """按事件的责任人规则取管理员与提报人的企业微信 userid；不含项目群，也不通知操作者本人。"""
    targets, _ = _resolve_person_targets(conn, event, bug_row, actor_id)
    return list(targets)


def _render_markdown(
    event: str,
    project_row: sqlite3.Row,
    bug_row: sqlite3.Row,
    url: str,
    detail: str,
) -> str:
    label, _ = EVENT_MAP[event]
    desc = " ".join(str(bug_row["description"] or "").split())
    if len(desc) > 100:
        desc = desc[:100] + "…"
    priority = _PRIORITIES.get(int(bug_row["priority"]), "P2 中")
    lines = [
        f"### [{project_row['name']}] #{bug_row['number']} {label}",
        f"> **问题**：{desc}",
        f"> **提报人**：{bug_row['reporter']} · **优先级**：{priority}",
    ]
    if detail.strip():
        lines.append(f"> **说明**：{detail.strip()[:600]}")
    lines.append(f"[查看 Bug 详情]({url})")
    return _truncate_utf8("\n".join(lines))


def _clip(text: object, limit: int) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[:limit].rstrip() + "…"


def _mail_note(text: object, limit: int = 600) -> str:
    """说明文字转成安全 HTML：压缩多余空行、保留换行、转义标签，超长截断。"""
    value = re.sub(r"\n\s*\n\s*\n+", "\n\n", str(text or "").strip())
    if len(value) > limit:
        value = value[:limit].rstrip() + "…"
    return "<br>".join(escape(line) for line in value.split("\n"))


def _mail_html(
    *,
    subject: str,
    preheader: str,
    lamp: str,
    tag: str,
    meta_html: str,
    chip: str,
    chip_bg: str,
    heading: str,
    body: str,
    byline: str,
    note_html: str,
    button: str,
    url: str,
) -> str:
    """单列邮件：纸面底色上一张 3px 黑边白卡；表格布局加内联样式，不依赖外链资源。"""
    f, m, ink, dim = _MAIL_FONT, _MAIL_MONO, _MAIL_INK, _MAIL_DIM
    safe_url = escape(url, quote=True)
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    # 字标左侧三盏方块灯，呼应应用图标里的色块面板
    squares = "".join(
        f'<span style="display:inline-block;width:9px;height:9px;background:{color};'
        f'border:2px solid {ink};margin-right:3px;"></span>'
        for color in ("#FF5D8F", "#4CC9F0", "#C6F432")
    )
    chip_html = (
        f'<span style="display:inline-block;padding:1px 7px;background:{chip_bg};'
        f"border:2px solid {ink};border-radius:3px;font:800 13px/1.5 {f};color:{ink};"
        f'white-space:nowrap;">{escape(chip)}</span>'
        if chip
        else ""
    )
    byline_html = (
        f'<p style="margin:8px 0 0;font:400 13px/1.6 {f};color:{dim};">'
        f"{escape(byline)}</p>"
        if byline
        else ""
    )
    note_html = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="margin-top:16px;"><tr><td style="padding:12px 14px;background:{_MAIL_PAPER};'
        f"border:1px solid {_MAIL_LINE};border-radius:4px;font:400 14px/1.7 {f};color:{ink};"
        f'word-break:break-word;">'
        f'<span style="margin-right:8px;font:700 11px/1.7 {f};letter-spacing:.08em;'
        f'color:{dim};">说明</span>{note_html}</td></tr></table>'
        if note_html
        else ""
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<title>{escape(subject)}</title>
<style>
@media only screen and (max-width:480px) {{
  .btn-table {{ width:100% !important; }}
  .btn-link {{ display:block !important; text-align:center; }}
}}
</style>
</head>
<body style="margin:0;padding:0;background:{_MAIL_PAPER};">
<div style="display:none;max-height:0;overflow:hidden;color:transparent;">{escape(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:{_MAIL_PAPER};">
<tr>
<td align="center" style="padding:32px 16px 40px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:560px;">

<tr>
<td style="padding:0 5px 14px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
<tr>
<td style="font:800 18px/1 {f};color:{ink};white-space:nowrap;">{squares}<span style="margin-left:6px;vertical-align:2px;">BugPilot</span></td>
<td align="right" style="white-space:nowrap;"><span style="display:inline-block;padding:5px 9px;background:#FFFFFF;border:2px solid {ink};border-radius:4px;font:700 12px/1 {f};color:{ink};"><span style="display:inline-block;width:10px;height:10px;background:{lamp};border:2px solid {ink};margin-right:6px;vertical-align:-1px;"></span>{escape(tag)}</span></td>
</tr>
</table>
</td>
</tr>

<tr>
<td style="background:#FFFFFF;border:3px solid {ink};border-radius:6px;box-shadow:5px 5px 0 {ink};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
<tr>
<td style="padding:22px 24px 24px;">

<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
<tr>
<td style="font:400 13px/1.5 {f};color:{dim};">{meta_html}</td>
<td align="right" style="width:1%;white-space:nowrap;padding-left:12px;">{chip_html}</td>
</tr>
</table>

<h1 style="margin:10px 0 0;font:800 24px/1.3 {f};letter-spacing:-0.01em;color:{ink};">{escape(heading)}</h1>
<p style="margin:10px 0 0;font:400 15px/1.65 {f};color:{ink};word-break:break-word;">{escape(body)}</p>
{byline_html}
{note_html}

<table role="presentation" class="btn-table" cellpadding="0" cellspacing="0" border="0" style="margin-top:22px;">
<tr>
<td style="background:{ink};border-radius:4px;"><a href="{safe_url}" class="btn-link" style="display:inline-block;padding:11px 20px;font:700 15px/1.2 {f};color:{_MAIL_PAPER};text-decoration:none;">{escape(button)}</a></td>
</tr>
</table>
<p style="margin:14px 0 0;font:400 12px/1.5 {m};color:{dim};word-break:break-all;">{safe_url}</p>

</td>
</tr>
</table>
</td>
</tr>

<tr>
<td style="padding:16px 5px 0;font:400 12px/1.6 {f};color:{dim};">由 BugPilot 自动发送 · {stamp}</td>
</tr>

</table>
</td>
</tr>
</table>
</body>
</html>
"""


def _render_mail(
    event: str,
    project_row: sqlite3.Row,
    bug_row: sqlite3.Row,
    url: str,
    detail: str,
) -> tuple[str, str]:
    """Return (subject, html) of the mail twin of one Enterprise WeChat notification."""
    label, _ = EVENT_MAP[event]
    lamp, tag = _MAIL_LAMPS[event]
    subject = f"[{project_row['name']}] #{bug_row['number']} {label}"
    desc = _clip(bug_row["description"], 200)
    priority = int(bug_row["priority"])
    return subject, _mail_html(
        subject=subject,
        preheader=_clip(f"{label}：{desc}", 120),
        lamp=lamp,
        tag=tag,
        meta_html=(
            f"{escape(project_row['name'])}"
            f'<span style="margin-left:10px;color:{_MAIL_INK};'
            f'font:600 13px/1.5 {_MAIL_MONO};">#{int(bug_row["number"])}</span>'
        ),
        chip=_PRIORITIES.get(priority, "P2 中"),
        chip_bg=_PRIORITY_BG.get(priority, "#FFFFFF"),
        heading=label,
        body=desc,
        byline=f"{bug_row['reporter']} 提报",
        note_html=_mail_note(detail),
        button="查看详情",
        url=url,
    )


def _send_mail(recipients: list[str], subject: str, html: str) -> None:
    req = json.dumps(
        {
            "to": {"userids": recipients},
            "subject": subject,
            "content": html,
            "content_type": "html",
        },
        ensure_ascii=False,
    )
    _run_cli("mail", "send", "--json", req, timeout=30)


def send_mail_test(conn: sqlite3.Connection) -> str:
    """向管理员的企业邮箱发送一封样例邮件，用于确认通道与版式。"""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise NotifyError("隔离预览副本禁止发送真实邮件通知")
    admin_row = _admin_wecom(conn)
    if not admin_row or not admin_row["wecom_userid"]:
        raise NotifyError("管理员尚未绑定企业微信，无法确定测试邮件的收件人")
    cf = db.cloud(conn)
    url = f"https://{cf.hostname}" if cf else db.lan_url()
    subject = "BugPilot 企业邮箱通知测试"
    lamp, tag = _MAIL_TEST_LAMP
    html = _mail_html(
        subject=subject,
        preheader="这是一封测试邮件：开启后，Bug 修复与复测节点会同时通知你的企业邮箱。",
        lamp=lamp,
        tag=tag,
        meta_html="BugPilot",
        chip="",
        chip_bg="#FFFFFF",
        heading="企业邮箱通知通道正常",
        body=(
            "这是一封测试邮件。开启后，Bug 提报、修复进展与复测节点会在企业微信通知的"
            "同一时机发送到你的企业邮箱，版式与本邮件一致。"
        ),
        byline="",
        note_html="",
        button="打开 BugPilot",
        url=url,
    )
    _send_mail([admin_row["wecom_userid"]], subject, html)
    return "测试邮件已发送，请查看企业邮箱"


def enqueue(
    conn: sqlite3.Connection,
    event: str,
    pid: str,
    number: int,
    *,
    actor_id: int | None = None,
    detail: str = "",
    image_path: Path | str | None = None,
) -> int:
    """Inside caller's write transaction: enqueue notifications for enabled targets.
    Returns number of rows inserted across both channels."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return 0
    wecom_on, mail_on = is_enabled(conn), mail_enabled(conn)
    if event not in EVENT_MAP or not (wecom_on or mail_on):
        return 0
    project_row = conn.execute("SELECT * FROM projects WHERE id=?", (pid,)).fetchone()
    if not project_row:
        return 0
    group_chatid, allowed_events = _project_notify(conn, pid)
    if event not in allowed_events:
        return 0
    bug_row = conn.execute(
        "SELECT * FROM bugs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()
    if not bug_row:
        return 0
    persons, reporter_fallback = _resolve_person_targets(conn, event, bug_row, actor_id)
    targets = persons.copy()
    if wecom_on and _WECOM_ID.fullmatch(group_chatid):
        targets.setdefault(group_chatid, 0)
    if not targets:
        return 0
    if reporter_fallback:
        note = f"提报人 {bug_row['reporter']} 未绑定企业微信，已转通知管理员"
        detail = f"{detail.strip()}（{note}）" if detail.strip() else note
    url = _bug_url(conn, project_row, number)
    stamp = db.now()
    count = 0
    if wecom_on:
        content = _render_markdown(event, project_row, bug_row, url, detail)
        img_rel = _safe_image_rel(image_path)
        messages = [("markdown", content, "")]
        if img_rel:
            messages.append(("image", "", img_rel))
        for chat_id, uid in targets.items():
            evidence = json.dumps({chat_id: uid})
            for kind, body, image in messages:
                conn.execute(
                    "INSERT INTO notifications(project_id,number,event,chat_id,target_users,"
                    "msg_type,content,image_path,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (pid, number, event, chat_id, evidence, kind, body, image, stamp),
                )
                count += 1
    if mail_on and persons:
        # 邮件只发给责任人（管理员与提报人），项目群不抄送
        subject, html = _render_mail(event, project_row, bug_row, url, detail)
        conn.execute(
            "INSERT INTO mail_notifications(project_id,number,event,recipients,target_users,"
            "subject,html,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                pid,
                number,
                event,
                json.dumps(list(persons)),
                json.dumps(persons),
                subject,
                html,
                stamp,
            ),
        )
        count += 1
    return count


def _next_retry(attempts: int) -> str:
    idx = min(max(attempts - 1, 0), len(_RETRY_DELAYS) - 1)
    target = datetime.now(UTC) + timedelta(seconds=_RETRY_DELAYS[idx])
    return target.isoformat(timespec="milliseconds")


def _iso_after(seconds: int) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds"
    )


def _classify_delivery_error(exc: NotifyError) -> str:
    """Classify delivery failure: auth_retry | permission_fatal | rate_limit | normal."""
    code = exc.errcode
    if code in _AUTH_RETRY_CODES:
        return "auth_retry"
    if code in _PERMISSION_FATAL_CODES:
        return "permission_fatal"
    if code in _RATE_LIMIT_CODES or _RATE_LIMIT_RE.search(str(exc)):
        return "rate_limit"
    return "normal"


def _expired_24h(created_at: str, now_dt: datetime) -> bool:
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    return (now_dt - created) >= timedelta(seconds=_CHANNEL_RETRY_TTL_SECONDS)


def _validate_pending(
    conn: sqlite3.Connection,
    table: str,
    row: sqlite3.Row,
    *,
    changed_user: int | None = None,
) -> sqlite3.Row | None:
    """在写事务内只缩减原收件人，不按最新地址、同名绑定或兜底规则改投。"""
    mail = table == "mail_notifications"
    try:
        targets = json.loads(row["target_users"])
        addresses = json.loads(row["recipients"]) if mail else [row["chat_id"]]
        if not isinstance(targets, dict) or list(targets) != addresses:
            targets = {}
    except ValueError:
        targets = {}
    if targets and changed_user is not None and changed_user not in targets.values():
        return row

    allowed: dict[str, int] = {}
    pid = row["project_id"]
    group, events = _project_notify(conn, pid)
    enabled = mail_enabled(conn) if mail else is_enabled(conn)
    if enabled and row["event"] in events:
        for address, uid in targets.items():
            if type(uid) is not int or not _WECOM_ID.fullmatch(address):
                continue
            if uid == 0:
                if not mail and address == group:
                    allowed[address] = uid
            elif 0 < uid <= 2**63 - 1:
                user = _authorized_user(conn, pid, uid)
                if user and user["wecom_userid"] == address:
                    allowed[address] = uid

    if not allowed:
        conn.execute(f"DELETE FROM {table} WHERE id=?", (row["id"],))
        return None
    if mail and allowed != targets:
        conn.execute(
            "UPDATE mail_notifications SET recipients=?, target_users=? WHERE id=?",
            (json.dumps(list(allowed)), json.dumps(allowed), row["id"]),
        )
        return conn.execute(
            "SELECT * FROM mail_notifications WHERE id=?", (row["id"],)
        ).fetchone()
    return row


def recheck_pending(
    conn: sqlite3.Connection, *, pid: str | None = None, user_id: int | None = None
) -> None:
    """撤权、解绑或变更订阅时同事务取消，包括本批已认领但还没送出的记录。"""
    for table, column in (
        ("notifications", "chat_id"),
        ("mail_notifications", "recipients"),
    ):
        rows = conn.execute(
            f"SELECT id, project_id, event, target_users, {column} FROM {table} "
            "WHERE status IN ('queued','sending') AND (? IS NULL OR project_id=?)",
            (pid, pid),
        ).fetchall()
        for row in rows:
            _validate_pending(conn, table, row, changed_user=user_id)


def _sending_row(table: str, row_id: int) -> sqlite3.Row | None:
    # 每次外呼前重新读取；整批认领后可能已撤权或缩减了混合邮件的收件人。
    with db.connect(write=True) as conn:
        row = conn.execute(
            f"SELECT * FROM {table} WHERE id=? AND status='sending'", (row_id,)
        ).fetchone()
        return _validate_pending(conn, table, row) if row else None


def _deliver_wecom(row: sqlite3.Row, media_cache: dict[str, str]) -> None:
    if row["msg_type"] == "image":
        img = _resolve_image(row["image_path"])
        if not img:
            raise NotifyError("二维码文件已不存在或路径无效，跳过发图")
        media_id = media_cache.get(row["image_path"])
        if not media_id:
            media_id = _upload_image(img)
            media_cache[row["image_path"]] = media_id
            if not _sending_row("notifications", row["id"]):
                return
        _send_image(row["chat_id"], media_id)
    else:
        _send_markdown(row["chat_id"], row["content"])


def _deliver_mail(row: sqlite3.Row, _media_cache: dict[str, str]) -> None:
    try:
        recipients = json.loads(row["recipients"])
    except ValueError:
        recipients = []
    if not isinstance(recipients, list) or not recipients:
        raise NotifyError("邮件收件人已不存在，跳过发送")
    _send_mail([str(item) for item in recipients], row["subject"], row["html"])


# 两个渠道共用 notify.lock、重试节奏与状态机，只是表与投递函数不同
_QUEUES: tuple[tuple[str, Callable[[sqlite3.Row, dict[str, str]], None]], ...] = (
    ("notifications", _deliver_wecom),
    ("mail_notifications", _deliver_mail),
)


def _drain_table(
    table: str,
    deliver: Callable[[sqlite3.Row, dict[str, str]], None],
    *,
    limit: int,
    media_cache: dict[str, str],
    stale_iso: str,
    expire_iso: str,
    now_dt: datetime,
    pacing: float,
) -> tuple[int, int, bool]:
    now_iso = now_dt.isoformat(timespec="milliseconds")
    with db.connect(write=True) as conn:
        # 超过 24 小时的崩溃遗留 sending 直接标失败
        conn.execute(
            f"UPDATE {table} SET status='failed', "
            "error=CASE WHEN error='' THEN '派发中断且已超时' ELSE error END, "
            "next_retry_at='' "
            "WHERE status='sending' AND created_at < ?",
            (expire_iso,),
        )
        # 回收异常退出的 sending 记录（兼容 24h 通道级重试超过 _MAX_ATTEMPTS 的记录）
        conn.execute(
            f"UPDATE {table} SET status='queued', next_retry_at='' "
            "WHERE status='sending' AND created_at < ? "
            "AND (attempts < ? OR error LIKE '%850003%' OR error LIKE '%853004%' "
            "OR error LIKE '%45009%' OR error LIKE '%45033%' OR error LIKE '%频%')",
            (stale_iso, _MAX_ATTEMPTS),
        )
        # 已达普通上限的崩溃遗留 sending 置失败，避免永久滞留
        conn.execute(
            f"UPDATE {table} SET status='failed', "
            "error=CASE WHEN error='' THEN '派发中断' ELSE error END, "
            "next_retry_at='' "
            "WHERE status='sending' AND created_at < ? AND attempts >= ?",
            (stale_iso, _MAX_ATTEMPTS),
        )
        rows = conn.execute(
            f"SELECT id FROM {table} "
            "WHERE status='queued' AND (next_retry_at='' OR next_retry_at<=?) "
            "ORDER BY id LIMIT ?",
            (now_iso, limit),
        ).fetchall()
        if not rows:
            return 0, 0, True
        ids = [row["id"] for row in rows]
        marks = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE {table} SET status='sending', attempts=attempts+1 WHERE id IN ({marks})",
            ids,
        )
    sent = 0
    failed = 0
    circuit_broken = False
    for idx, row_id in enumerate(ids):
        if idx > 0 and pacing > 0:
            time.sleep(pacing)
        row = _sending_row(table, row_id)
        if not row:
            continue
        attempts = int(row["attempts"])
        try:
            deliver(row, media_cache)
        except NotifyError as exc:
            err = str(exc)[:800]
            kind = _classify_delivery_error(exc)
            cur_dt = datetime.now(UTC)
            defer_until = ""
            if kind == "auth_retry":
                terminal = _expired_24h(row["created_at"], cur_dt)
                defer_until = _iso_after(_AUTH_RETRY_DELAY)
                next_retry = "" if terminal else defer_until
            elif kind == "rate_limit":
                terminal = _expired_24h(row["created_at"], cur_dt)
                defer_until = _iso_after(_RATE_LIMIT_DELAY)
                next_retry = "" if terminal else defer_until
            elif kind == "permission_fatal":
                terminal = True
                defer_until = _iso_after(_AUTH_RETRY_DELAY)
                next_retry = ""
            else:
                terminal = attempts >= _MAX_ATTEMPTS or "已不存在" in err
                next_retry = "" if terminal else _next_retry(attempts)
            remaining_ids = ids[idx + 1 :]
            should_break = kind in {"auth_retry", "rate_limit", "permission_fatal"}
            with db.connect(write=True) as conn:
                failed += conn.execute(
                    f"UPDATE {table} SET status=?, error=?, next_retry_at=? "
                    "WHERE id=? AND status='sending'",
                    (
                        "failed" if terminal else "queued",
                        err,
                        next_retry,
                        row["id"],
                    ),
                ).rowcount
                if should_break and remaining_ids:
                    rem_marks = ",".join("?" for _ in remaining_ids)
                    conn.execute(
                        f"UPDATE {table} SET status='queued', "
                        "attempts=CASE WHEN attempts>0 THEN attempts-1 ELSE 0 END, "
                        f"next_retry_at=? WHERE id IN ({rem_marks}) AND status='sending'",
                        (defer_until, *remaining_ids),
                    )
            if should_break:
                circuit_broken = True
                break
            continue
        with db.connect(write=True) as conn:
            sent += conn.execute(
                f"UPDATE {table} SET status='sent', error='', sent_at=?, next_retry_at='' "
                "WHERE id=? AND status='sending'",
                (db.now(), row["id"]),
            ).rowcount
    return sent, failed, circuit_broken


def drain(*, limit: int = 50) -> dict[str, int]:
    """Deliver queued notifications of both channels under notify.lock; never raises on delivery failure."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return {"sent": 0, "failed": 0}
    lock_path = db.home() / "notify.lock"
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"sent": 0, "failed": 0}
        media_cache: dict[str, str] = {}
        pacing = 0.0 if os.getenv("BUGPILOT_NOTIFY_NO_WAKE") else _SEND_PACING_SECONDS
        sent = 0
        failed = 0
        for table, deliver in _QUEUES:
            for _ in range(_DRAIN_MAX_ROUNDS):
                now_dt = datetime.now(UTC)
                stale_iso = (now_dt - timedelta(seconds=120)).isoformat(
                    timespec="milliseconds"
                )
                expire_iso = (
                    now_dt - timedelta(seconds=_CHANNEL_RETRY_TTL_SECONDS)
                ).isoformat(timespec="milliseconds")
                sent_now, failed_now, stop = _drain_table(
                    table,
                    deliver,
                    limit=limit,
                    media_cache=media_cache,
                    stale_iso=stale_iso,
                    expire_iso=expire_iso,
                    now_dt=now_dt,
                    pacing=pacing,
                )
                sent += sent_now
                failed += failed_now
                if stop:
                    break
        return {"sent": sent, "failed": failed}


def wake() -> subprocess.Popen | None:
    """Spawn a detached notification drainer; failures are recovered by scheduled ticks."""
    if os.getenv("BUGPILOT_PREVIEW_ID") or os.getenv("BUGPILOT_NOTIFY_NO_WAKE"):
        return None
    log = db.home() / "logs" / "notify.log"
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with log.open("ab") as out:
            return subprocess.Popen(
                [sys.executable, "-P", "-m", "bugpilot", "notify", "--drain"],
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError:
        return None


def status(conn: sqlite3.Connection, *, probe: bool = True) -> NotifyStatus:
    cli_ready, version, auth_ready, auth_detail = (
        probe_cli() if probe else (cli_binary() is not None, "", False, "")
    )
    admin_row = conn.execute(
        "SELECT coalesce(w.wecom_userid,'') AS wecom_userid, "
        "coalesce(w.wecom_name,'') AS wecom_name "
        "FROM users u LEFT JOIN user_wecom w ON w.user_id=u.id "
        "WHERE u.admin=1 ORDER BY u.id LIMIT 1"
    ).fetchone()
    since = (datetime.now(UTC) - timedelta(hours=24)).isoformat(timespec="milliseconds")
    queued = conn.execute(
        "SELECT count(*) FROM notifications WHERE status IN ('queued','sending')"
    ).fetchone()[0]
    sent_24h = conn.execute(
        "SELECT count(*) FROM notifications WHERE status='sent' AND sent_at>=?",
        (since,),
    ).fetchone()[0]
    failed_24h = conn.execute(
        "SELECT count(*) FROM notifications WHERE status='failed' AND created_at>=?",
        (since,),
    ).fetchone()[0]
    last_err_row = conn.execute(
        "SELECT error FROM notifications WHERE error<>'' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    mail_queued = conn.execute(
        "SELECT count(*) FROM mail_notifications WHERE status IN ('queued','sending')"
    ).fetchone()[0]
    mail_sent_24h = conn.execute(
        "SELECT count(*) FROM mail_notifications WHERE status='sent' AND sent_at>=?",
        (since,),
    ).fetchone()[0]
    mail_failed_24h = conn.execute(
        "SELECT count(*) FROM mail_notifications WHERE status='failed' AND created_at>=?",
        (since,),
    ).fetchone()[0]
    mail_err_row = conn.execute(
        "SELECT error FROM mail_notifications WHERE error<>'' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return NotifyStatus(
        enabled=is_enabled(conn),
        cli_ready=cli_ready,
        cli_version=version,
        auth_ready=auth_ready,
        auth_detail=auth_detail,
        bot_qr_ready=bot_qr_path() is not None,
        admin_wecom_userid=admin_row["wecom_userid"] if admin_row else "",
        admin_wecom_name=admin_row["wecom_name"] if admin_row else "",
        events=event_options(),
        queued=queued,
        sent_24h=sent_24h,
        failed_24h=failed_24h,
        last_error=last_err_row["error"] if last_err_row else "",
        mail_enabled=mail_enabled(conn),
        mail_queued=mail_queued,
        mail_sent_24h=mail_sent_24h,
        mail_failed_24h=mail_failed_24h,
        mail_last_error=mail_err_row["error"] if mail_err_row else "",
    )


def _bot_qr_file() -> Path:
    return db.home() / "notify" / "bot-qr.png"


def bot_qr_path() -> Path | None:
    path = _bot_qr_file()
    if path.is_symlink() or not path.is_file():
        return None
    return path


def encode_bot_qr(raw: bytes) -> bytes:
    if not raw or len(raw) > _BOT_QR_MAX_BYTES:
        raise NotifyError("二维码图片不能为空且不能超过 5 MiB")
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            if img.width * img.height > 16_000_000:
                raise NotifyError("图片分辨率过大")
            out = io.BytesIO()
            img.convert("RGBA").save(out, format="PNG")
            return out.getvalue()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise NotifyError("仅支持有效的 PNG / JPEG / WebP 图片") from exc


def save_bot_qr(encoded: bytes) -> Path:
    """Publish an already validated PNG while holding the administrative write lock."""
    dest = _bot_qr_file()
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".bot-qr-", suffix=".png")
    info = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encoded)
        os.replace(tmp, dest)
    finally:
        db.unlink_owned(Path(tmp), info)
    return dest


def delete_bot_qr() -> None:
    _bot_qr_file().unlink(missing_ok=True)


def me_status(conn: sqlite3.Connection, user_id: int) -> MeWecomStatus:
    row = conn.execute(
        "SELECT wecom_userid, wecom_name FROM user_wecom WHERE user_id=?",
        (user_id,),
    ).fetchone()
    bound = bool(row and row["wecom_userid"])
    return MeWecomStatus(
        notify_enabled=is_enabled(conn),
        cli_ready=cli_binary() is not None,
        bound=bound,
        wecom_name=(row["wecom_name"] or row["wecom_userid"]) if bound else "",
        bot_qr_ready=bot_qr_path() is not None,
    )


def set_user_wecom(
    conn: sqlite3.Connection, user_id: int, wecom_userid: str, name: str
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
        (user_id, wecom_userid, name),
    )
    recheck_pending(conn, user_id=user_id)


def clear_user_wecom(conn: sqlite3.Connection, user_id: int) -> None:
    conn.execute("DELETE FROM user_wecom WHERE user_id=?", (user_id,))
    recheck_pending(conn, user_id=user_id)


def send_self_test(conn: sqlite3.Connection, user_id: int, user_name: str) -> str:
    row = conn.execute(
        "SELECT wecom_userid, wecom_name FROM user_wecom WHERE user_id=?",
        (user_id,),
    ).fetchone()
    if not row or not row["wecom_userid"]:
        raise NotifyError("你尚未绑定企业微信")
    return send_test(row["wecom_userid"], row["wecom_name"] or user_name)


def start_bind(user_id: int) -> WecomBindStart:
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise NotifyError("隔离预览副本不支持绑定企业微信")
    sessions = list_sessions()
    baseline = {s.chat_id: s.last_msg_time for s in sessions if s.chat_type == "single"}
    bind_id = secrets.token_urlsafe(18)
    now_dt = datetime.now(UTC)
    created_at = now_dt.isoformat(timespec="milliseconds")
    expires_at = (now_dt + timedelta(seconds=_BIND_TTL_SECONDS)).isoformat(
        timespec="milliseconds"
    )
    with db.connect(write=True) as conn:
        conn.execute(
            "UPDATE wecom_binds SET status='expired' WHERE user_id=? AND status IN ('waiting','code_sent')",
            (user_id,),
        )
        conn.execute(
            "INSERT INTO wecom_binds(id,user_id,baseline,status,created_at,expires_at) "
            "VALUES(?,?,?,'waiting',?,?)",
            (
                bind_id,
                user_id,
                json.dumps(baseline, ensure_ascii=False),
                created_at,
                expires_at,
            ),
        )
    return WecomBindStart(
        bind_id=bind_id,
        expires_at=expires_at,
        bot_qr_ready=bot_qr_path() is not None,
    )


def poll_bind(bind_id: str, user_id: int, user_name: str) -> WecomBindPoll:
    with db.connect(write=False) as conn:
        row = conn.execute(
            "SELECT * FROM wecom_binds WHERE id=? AND user_id=?", (bind_id, user_id)
        ).fetchone()
    if not row:
        raise NotifyError("绑定会话不存在，请重新发起")
    if row["status"] == "verified":
        return WecomBindPoll(
            status="verified",
            candidate_name=row["candidate_name"],
            detail="已完成绑定",
        )
    if row["status"] == "expired" or db.now() > row["expires_at"]:
        if row["status"] != "expired":
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE wecom_binds SET status='expired' "
                    "WHERE id=? AND status IN ('waiting','code_sent')",
                    (bind_id,),
                )
        return WecomBindPoll(status="expired", detail="绑定已超时，请重新发起")
    if row["status"] == "code_sent":
        return WecomBindPoll(
            status="code_sent",
            candidate_name=row["candidate_name"],
            detail="已向你的企业微信发送 6 位验证码，请输入确认",
        )
    if row["candidate_chat_id"]:
        return WecomBindPoll(
            status="waiting",
            detail="正在向你的企业微信发送验证码，请稍候…",
        )
    try:
        baseline = json.loads(row["baseline"])
        if not isinstance(baseline, dict):
            baseline = {}
    except ValueError:
        baseline = {}
    sessions = _list_sessions_cached()
    updated = [
        s
        for s in sessions
        if s.chat_type == "single" and baseline.get(s.chat_id, "") != s.last_msg_time
    ]
    if not updated:
        return WecomBindPoll(
            status="waiting",
            detail="等待你在企业微信向机器人发送任意一条消息…",
        )
    # 按最近消息时间倒序取最新一个活跃单聊会话
    updated.sort(key=lambda item: item.last_msg_time, reverse=True)
    candidate = updated[0]
    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = db.digest(code)
    # 短写事务用 candidate_chat_id='' 原子占位，释放锁后再调用 wecom-cli 发码
    with db.connect(write=True) as conn:
        claimed = conn.execute(
            "UPDATE wecom_binds SET candidate_chat_id=?, candidate_name=?, code_hash=? "
            "WHERE id=? AND user_id=? AND status='waiting' AND candidate_chat_id=''",
            (candidate.chat_id, candidate.chat_name, code_hash, bind_id, user_id),
        ).rowcount
        if not claimed:
            latest = conn.execute(
                "SELECT status, candidate_name FROM wecom_binds WHERE id=? AND user_id=?",
                (bind_id, user_id),
            ).fetchone()
            if latest and latest["status"] == "code_sent":
                return WecomBindPoll(
                    status="code_sent",
                    candidate_name=latest["candidate_name"],
                    detail="已向你的企业微信发送 6 位验证码，请输入确认",
                )
            if latest and latest["status"] == "verified":
                return WecomBindPoll(
                    status="verified",
                    candidate_name=latest["candidate_name"],
                    detail="已完成绑定",
                )
            return WecomBindPoll(
                status="waiting",
                detail="正在向你的企业微信发送验证码，请稍候…",
            )
    try:
        _send_markdown(
            candidate.chat_id,
            (
                f"### BugPilot 企业微信绑定验证码\n"
                f"> **验证码**：**{code}**（3 分钟内有效）\n"
                f"> **正在绑定 BugPilot 账号**：{user_name}\n"
                "> 如非本人操作请忽略本消息。"
            ),
        )
    except NotifyError:
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wecom_binds SET candidate_chat_id='', candidate_name='', code_hash='' "
                "WHERE id=? AND status='waiting' AND candidate_chat_id=? AND code_hash=?",
                (bind_id, candidate.chat_id, code_hash),
            )
        raise
    with db.connect(write=True) as conn:
        conn.execute(
            "UPDATE wecom_binds SET status='code_sent' "
            "WHERE id=? AND status='waiting' AND candidate_chat_id=? AND code_hash=?",
            (bind_id, candidate.chat_id, code_hash),
        )
    return WecomBindPoll(
        status="code_sent",
        candidate_name=candidate.chat_name,
        detail="已检测到你的消息并发送 6 位验证码，请在下方输入确认",
    )


def verify_bind(
    bind_id: str, user_id: int, user_name: str, code: str
) -> WecomBindResult:
    err_msg = ""
    candidate_chat_id = ""
    candidate_name = ""
    with db.connect(write=True) as conn:
        row = conn.execute(
            "SELECT * FROM wecom_binds WHERE id=? AND user_id=?", (bind_id, user_id)
        ).fetchone()
        if not row:
            err_msg = "绑定会话不存在，请重新发起"
        elif row["status"] == "expired" or db.now() > row["expires_at"]:
            conn.execute(
                "UPDATE wecom_binds SET status='expired' WHERE id=?", (bind_id,)
            )
            err_msg = "绑定会话已超时，请重新发起"
        elif row["status"] != "code_sent" or not row["candidate_chat_id"]:
            err_msg = "尚未收到验证码，请先在企业微信向机器人发送任意消息"
        elif int(row["attempts"]) >= _BIND_MAX_VERIFY_ATTEMPTS:
            conn.execute(
                "UPDATE wecom_binds SET status='expired' WHERE id=?", (bind_id,)
            )
            err_msg = "验证码错误次数过多，请重新发起绑定"
        elif db.digest(code.strip()) != row["code_hash"]:
            next_attempts = int(row["attempts"]) + 1
            next_status = (
                "expired" if next_attempts >= _BIND_MAX_VERIFY_ATTEMPTS else "code_sent"
            )
            conn.execute(
                "UPDATE wecom_binds SET attempts=?, status=? WHERE id=?",
                (next_attempts, next_status, bind_id),
            )
            err_msg = "验证码不正确，请核对企业微信收到的 6 位数字"
        else:
            candidate_chat_id = row["candidate_chat_id"]
            candidate_name = row["candidate_name"]
            set_user_wecom(conn, user_id, candidate_chat_id, candidate_name)
            conn.execute(
                "UPDATE wecom_binds SET status='verified' WHERE id=?", (bind_id,)
            )
    if err_msg:
        raise NotifyError(err_msg)
    try:
        _send_markdown(
            candidate_chat_id,
            f"### BugPilot 绑定成功\n> 已绑定账号 **{user_name}**，后续 Bug 状态更新与微信预览二维码将自动推送至此。",
        )
    except NotifyError:
        pass
    return WecomBindResult(
        bound=True,
        wecom_name=candidate_name or candidate_chat_id,
        detail="企业微信绑定成功",
    )
