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
import stat
import subprocess
import sys
import tempfile
import threading
import time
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
_RETRY_DELAYS = (30, 120)
_AUTH_RETRY_CODES = frozenset({850003, 853004})
_PERMISSION_FATAL_CODES = frozenset({853006})
_RATE_LIMIT_CODES = frozenset({45009, 45033})
_AUTH_RETRY_DELAY = 900
_RATE_LIMIT_DELAY = 60
_DAILY_LIMIT_DELAY = 6 * 3600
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

    def __init__(
        self,
        message: str,
        *,
        errcode: int | None = None,
        unknown: bool = False,
        daily_limit: bool = False,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.errcode = errcode
        self.unknown = unknown
        self.daily_limit = daily_limit
        self.retry_after = retry_after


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


# 跳过 ANSI 颜色和 [时间戳] 等独立标记。包含对象的数组要整体读取，避免子对象被当作回执。
_JSON_START = re.compile(r"\{|(?<!\x1b)\[(?![^\[\]{}\n]*\])")


def _cli_objects(text: str, *, sending: bool) -> tuple[dict, list[dict]]:
    """按完整对象读取多行输出。仅独占一个输出流的对象可作为发送回执。"""

    def unique(pairs: list[tuple[str, object]]) -> dict:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate CLI response key")
        return obj

    def reject_constant(_: str) -> None:
        raise ValueError("invalid JSON constant")

    decoder = json.JSONDecoder(
        strict=sending, object_pairs_hook=unique, parse_constant=reject_constant
    )
    raw = text.strip()
    items = []
    pos = 0
    while match := _JSON_START.search(raw, pos):
        try:
            data, pos = decoder.raw_decode(raw, match.start())
        except (ValueError, RecursionError):
            # 不在破损对象内继续找花括号，以免把请求正文或嵌套字段误当回执。
            if sending:
                raise _unknown_delivery() from None
            return {}, items
        if isinstance(data, dict):
            items.append(data)
            if match.start() == 0 and pos == len(raw):
                return data, items
    return (items[0] if not sending and len(items) == 1 else {}), items


def _format_cli_error(errcode: int, *, daily_limit: bool = False) -> str:
    # errmsg、help_message 等可能包含授权链接、收件人或原请求，一律不回显。
    if errcode == 850003:
        return "机器人权限已过期（850003），请管理员核对机器人授权"
    if errcode == 853004:
        return "企业微信授权已过期（853004），请运行 wecom-cli auth init 重新授权"
    if errcode == 853006:
        return "当前企业无权调用该 wecom-cli 接口（853006）"
    if errcode == 93001:
        return "会话拒绝接收（93001），若为项目群请核对或解除群聊绑定"
    if errcode == 45009 and daily_limit:
        return "每日发送额度已用尽（45009）"
    if errcode in _RATE_LIMIT_CODES:
        return f"企业微信触发频控（{errcode}）"
    return f"wecom-cli 返回错误 {errcode}"


def _cli_number(value: object) -> int | None:
    if type(value) is int and abs(value) < 10**9:
        return value
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,9}", value.strip()):
        return int(value)
    return None


def _cli_error(responses: list[dict]) -> NotifyError | None:
    codes = []
    details = []
    retry_after = 0
    for payload in responses:
        nested = payload.get("error")
        error = nested if isinstance(nested, dict) else {}
        pair = (_cli_number(error.get("code")), _cli_number(payload.get("errcode")))
        codes.extend(code for code in pair if code)
        for source in (payload, error):
            details.extend(
                value
                for key in ("errmsg", "message", "help_message")
                if isinstance(value := source.get(key), str)
            )
            delay = _cli_number(source.get("retry_after"))
            if delay and retry_after < delay <= _CHANNEL_RETRY_TTL_SECONDS:
                retry_after = delay
    if not codes:
        return None
    # 外层通用失败码不能覆盖业务码，日限额证据和重试时间可能分散在两路输出。
    known = _AUTH_RETRY_CODES | _PERMISSION_FATAL_CODES | _RATE_LIMIT_CODES | {93001}
    business_codes = known.intersection(codes)
    if len(business_codes) > 1:
        return _unknown_delivery()
    code = next(iter(business_codes), codes[0])
    daily = code == 45009 and bool(
        re.search(
            r"(?:每天|日)[^\s/@]{0,16}(?:次数|限额|配额|额度|上限|超限|用尽|限制)|"
            r"\b(?:daily|day|today)\b[ -]+(?:\w+[ -]+){0,3}(?:quota|limit|cap)\b|"
            r"\b(?:quota|limit)\b.{0,24}\b(?:per[ -]?day|today)\b",
            " ".join(details).replace("_", " "),
            re.I,
        )
    )
    return NotifyError(
        _format_cli_error(code, daily_limit=daily),
        errcode=code,
        daily_limit=daily,
        retry_after=retry_after if code == 45009 and retry_after else None,
    )


def _unknown_delivery(errcode: int | None = None) -> NotifyError:
    return NotifyError(
        "发送结果未知，请核对送达情况，未自动重发", errcode=errcode, unknown=True
    )


def _cli_text_error(
    stdout: str, stderr: str, responses: list[dict]
) -> NotifyError | None:
    # 只识别明确错误前缀，不在可能含有正文或链接的任意位置查找关键字。
    messages = [stdout, stderr]
    for item in responses:
        messages.extend((item.get("errmsg"), item.get("message")))
        if isinstance(nested := item.get("error"), dict):
            messages.extend((nested.get("message"), nested.get("code")))
    for message in messages:
        if not isinstance(message, str):
            continue
        text = message.strip().lower().removeprefix("error:").lstrip()
        if re.match(
            r"(?:dns (?:error|lookup failed)|dns\s*解析失败|failed to lookup address|"
            r"(?:getaddrinfo )?(?:enotfound|eai_again)|nodename nor servname|"
            r"name or service not known|temporary failure in name resolution)\b",
            text,
        ):
            return NotifyError("DNS 解析失败，无法连接企业微信")
        if re.match(
            r"(?:connection refused|network is unreachable|econnrefused)\b", text
        ):
            return NotifyError("未能建立企业微信网络连接")
        if text in (
            "too many requests",
            "api freq out of limit",
            "rate limit exceeded",
            "频率超限",
        ):
            return NotifyError("企业微信触发频控")
    return None


def _run_cli(*args: str, timeout: int = _CLI_TIMEOUT) -> tuple[dict, str]:
    sending = args[:3] == ("message", "aibot", "send") or args[:2] == ("mail", "send")
    if os.getenv("BUGPILOT_PREVIEW_ID") and (
        sending or args[:2] == ("media", "upload")
    ):
        raise NotifyError("隔离预览副本禁止发送通知或上传媒体")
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
    except subprocess.TimeoutExpired:
        if sending:
            raise _unknown_delivery() from None
        raise NotifyError(f"wecom-cli 调用超时（>{timeout}s）") from None
    except OSError:
        raise NotifyError("无法启动 wecom-cli") from None
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    payload, responses = _cli_objects(stdout, sending=sending)
    err_payload, errors = _cli_objects(stderr, sending=sending)
    responses.extend(errors)
    error = _cli_error(responses)
    if not error and (sending or proc.returncode):
        error = _cli_text_error(stdout, stderr, responses)
    # 错误码优先于正常退出码，矛盾的成功信号不能触发重发或暂停群绑定。
    rejected = any(item.get("success") is False for item in responses)
    invalid = any(
        item.get("error")
        or _cli_number(item.get("errcode", 0)) is None
        or ("success" in item and not isinstance(item["success"], bool))
        or ("mail_id" in item and item["mail_id"] != payload.get("mail_id"))
        for item in responses
    )
    accepted = any(
        item.get("success") is True or item.get("mail_id") for item in responses
    )
    conflict = accepted and (
        not payload or error or rejected or invalid or proc.returncode
    )
    if sending and (proc.returncode < 0 or conflict):
        raise _unknown_delivery(error.errcode if error else None)
    if error:
        raise error
    if sending:
        if rejected and not invalid:
            if payload.get("success") is False or err_payload.get("success") is False:
                raise NotifyError("企业微信返回发送失败")
        if proc.returncode or not payload or rejected or invalid:
            raise _unknown_delivery()
    elif proc.returncode or rejected or invalid:
        raise NotifyError("wecom-cli 执行失败")
    if args[:2] == ("auth", "show"):
        stdout += "\n" + stderr
    return payload, stdout.strip()


def probe_cli() -> tuple[bool, str, bool, str]:
    """Return (cli_ready, version, auth_ready, auth_detail) without leaking secrets."""
    binary = cli_binary()
    if not binary:
        return False, "", False, "未检测到本机 wecom-cli"
    version = ""
    try:
        _, out = _run_cli("--version", timeout=5)
        match = re.match(
            r"(?:wecom-cli\s+)?v?([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4})\b", out, re.I
        )
        version = match[1] if match else ""
    except NotifyError as exc:
        return False, "", False, str(exc)
    try:
        _, auth_out = _run_cli("auth", "show", timeout=8)
    except NotifyError as exc:
        return True, version, False, str(exc)
    statuses = re.findall(r"^[ \t]*status[ \t]*:(.*)$", auth_out, re.I | re.M)
    authorized = len(statuses) == 1 and statuses[0].strip().lower() == "authorized"
    return True, version, authorized, "本机已授权" if authorized else "未确认本机授权"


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
    invalid = "无法确认企业微信会话列表，请重试"
    if not isinstance(raw, list):
        raise NotifyError(invalid)
    result: list[WecomSession] = []
    for item in raw:
        if not isinstance(item, dict):
            raise NotifyError(invalid)
        cid = item.get("chat_id")
        kind = item.get("chat_type")
        raw_time = item.get("last_msg_time")
        stamp = str(raw_time or "").strip() if type(raw_time) in (str, int) else ""
        if (
            not isinstance(cid, str)
            or not _WECOM_ID.fullmatch(cid)
            or not isinstance(kind, str)
            or not kind.strip()
            or (kind == "single" and not stamp)
        ):
            raise NotifyError(invalid)
        result.append(
            WecomSession(
                chat_id=cid,
                chat_name=str(item.get("chat_name") or cid)[:128],
                chat_type=kind[:32],
                last_msg_time=stamp[:64],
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


def _send_message(req: str) -> None:
    payload, _ = _run_cli("message", "aibot", "send", "--json", req)
    if payload.get("success") is not True:
        raise _unknown_delivery()


def _send_markdown(chat_id: str, content: str) -> None:
    req = json.dumps(
        {
            "chat_id": chat_id,
            "msg_type": "markdown",
            "markdown": {"content": _truncate_utf8(content)},
        },
        ensure_ascii=False,
    )
    _send_message(req)


def _upload_image(path: Path) -> str:
    req = json.dumps(
        {"type": "image", "file_path": str(path)},
        ensure_ascii=False,
    )
    payload, _ = _run_cli("media", "upload", "--json", req, timeout=30)
    media_id = payload.get("media_id")
    if not isinstance(media_id, str) or not media_id.strip():
        raise NotifyError("wecom-cli 上传图片未返回 media_id")
    return media_id.strip()


def _send_image(chat_id: str, media_id: str) -> None:
    req = json.dumps(
        {
            "chat_id": chat_id,
            "msg_type": "image",
            "image": {"media_id": media_id},
        },
        ensure_ascii=False,
    )
    _send_message(req)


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


def _project_notify(conn: sqlite3.Connection, pid: str) -> tuple[str, set[str], bool]:
    row = conn.execute(
        "SELECT wecom_chatid, notify_events, group_rejected FROM project_notify WHERE project_id=?",
        (pid,),
    ).fetchone()
    if not row:
        return "", set(ALL_EVENT_CODES), False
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
    return row["wecom_chatid"], events, bool(row["group_rejected"])


def set_project_notify(
    conn: sqlite3.Connection,
    pid: str,
    chat_id: str,
    name: str,
    events: str | None = None,
) -> None:
    # 仅变更群目标可清除原群的拒收状态，重存名称或事件不恢复派发。
    conn.execute(
        "INSERT INTO project_notify(project_id,wecom_chatid,wecom_chat_name,notify_events) "
        "VALUES(?,?,?,coalesce(?,'')) ON CONFLICT(project_id) DO UPDATE SET "
        "group_rejected=CASE WHEN wecom_chatid=excluded.wecom_chatid THEN group_rejected ELSE 0 END, "
        "wecom_chatid=excluded.wecom_chatid, wecom_chat_name=excluded.wecom_chat_name, "
        "notify_events=coalesce(?,notify_events)",
        (pid, chat_id, name, events, events),
    )
    recheck_pending(conn, pid=pid)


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
    payload, _ = _run_cli("mail", "send", "--json", req, timeout=30)
    mail_id = payload.get("mail_id")
    if not isinstance(mail_id, str) or not mail_id.strip():
        raise _unknown_delivery()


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
    group_chatid, allowed_events, rejected = _project_notify(conn, pid)
    if event not in allowed_events:
        return 0
    bug_row = conn.execute(
        "SELECT * FROM bugs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()
    if not bug_row:
        return 0
    persons, reporter_fallback = _resolve_person_targets(conn, event, bug_row, actor_id)
    targets = persons.copy()
    if wecom_on and not rejected and _WECOM_ID.fullmatch(group_chatid):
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


def _classify_delivery_error(exc: NotifyError) -> str:
    if exc.unknown:
        return "unknown"
    code = exc.errcode
    if code in _AUTH_RETRY_CODES:
        return "auth_retry"
    if code in _PERMISSION_FATAL_CODES:
        return "permission_fatal"
    if code == 93001:
        return "rejected"
    if code == 45009 and exc.daily_limit:
        return "daily_limit"
    if code in _RATE_LIMIT_CODES or str(exc) == "企业微信触发频控":
        return "rate_limit"
    return "normal"


def _delivery_reason(exc: NotifyError, kind: str) -> str:
    # 只持久化固定分类或数值错误码。旧 error、CLI 原文和调用参数不用于展示。
    if kind == "unknown":
        return str(_unknown_delivery())
    if exc.errcode:
        return _format_cli_error(exc.errcode, daily_limit=exc.daily_limit)
    if kind == "rate_limit":
        return "企业微信触发频控"
    if "DNS" in str(exc):
        return "DNS 解析失败，无法连接企业微信"
    if str(exc) in (
        "企业微信返回发送失败",
        "未能建立企业微信网络连接",
        "无法启动 wecom-cli",
    ):
        return str(exc)
    if "未找到本机" in str(exc):
        return "未找到本机 wecom-cli"
    return "企业微信派发失败，请检查网络与本机 wecom-cli"


def _channel_backoff(exc: NotifyError, kind: str) -> tuple[int, str]:
    if kind in ("auth_retry", "permission_fatal"):
        return _AUTH_RETRY_DELAY, "权限异常，暂停 15 分钟"
    if kind in ("daily_limit", "rate_limit"):
        if exc.retry_after and 0 < exc.retry_after <= _CHANNEL_RETRY_TTL_SECONDS:
            label = "每日额度已用尽" if kind == "daily_limit" else "短时频控"
            return exc.retry_after, f"{label}，按服务端提示等待 {exc.retry_after} 秒"
        if kind == "daily_limit":
            return _DAILY_LIMIT_DELAY, "每日额度已用尽，未提供恢复时间，本地暂停 6 小时"
        return _RATE_LIMIT_DELAY, "短时频控，暂停 60 秒"
    return 0, ""


def _expired_24h(created_at: str, now_dt: datetime) -> bool:
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return True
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
    group, events, rejected = _project_notify(conn, pid)
    enabled = mail_enabled(conn) if mail else is_enabled(conn)
    if enabled and row["event"] in events:
        for address, uid in targets.items():
            if type(uid) is not int or not _WECOM_ID.fullmatch(address):
                continue
            if uid == 0:
                if not mail and not rejected and address == group:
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


_EXPIRED = "通知已满 24 小时或创建时间无效，停止派发"


def _note_failure(
    conn: sqlite3.Connection, table: str, stamp: str, reason: str
) -> None:
    db.save_setting(conn, f"{table}:last_failure_at", stamp)
    db.save_setting(conn, f"{table}:last_error", reason)


def _stop_pending(
    conn: sqlite3.Connection, table: str, reason: str, where: str, params: tuple = ()
) -> int:
    stamp = db.now()
    count = conn.execute(
        f"UPDATE {table} SET status='failed', error=?, failed_at=?, next_retry_at='' "
        f"WHERE status IN ('queued','sending') AND ({where})",
        (reason, stamp, *params),
    ).rowcount
    if count:
        _note_failure(conn, table, stamp, reason)
    return count


def _delivery_row(
    conn: sqlite3.Connection, table: str, row_id: int, status: str
) -> sqlite3.Row | None:
    row = conn.execute(
        f"SELECT * FROM {table} WHERE id=? AND status=? AND next_retry_at<=?",
        (row_id, status, db.now()),
    ).fetchone()
    return _validate_pending(conn, table, row) if row else None


def _record_failure(
    conn: sqlite3.Connection,
    table: str,
    row: sqlite3.Row,
    exc: NotifyError,
    *,
    uploading: bool,
) -> tuple[int, bool]:
    kind = _classify_delivery_error(exc)
    reason = _delivery_reason(exc, kind)
    if kind == "rejected" and uploading:
        # 上传时尚未指定会话，不能据上传错误判定某个群拒收。
        reason = "二维码上传被拒绝（93001）"
    pause, basis = _channel_backoff(exc, kind)
    now = datetime.now(UTC)
    stamp = now.isoformat(timespec="milliseconds")
    failures = row["normal_failures"] + int(kind == "normal")
    terminal = (
        kind in ("unknown", "permission_fatal", "rejected")
        or (kind == "normal" and failures > len(_RETRY_DELAYS))
        or _expired_24h(row["created_at"], now)
    )
    retry_at = ""
    if pause:
        retry_at = (now + timedelta(seconds=pause)).isoformat(timespec="milliseconds")
        db.save_setting(conn, f"{table}:cooldown_until", retry_at)
        db.save_setting(conn, f"{table}:cooldown_reason", basis)
        # 保留已入队记录原有的更晚期限。跨批次和新入队由渠道冷却统一拦截。
        conn.execute(
            f"UPDATE {table} SET next_retry_at=? WHERE status='queued' AND next_retry_at<?",
            (retry_at, retry_at),
        )
    elif not terminal:
        retry_at = (now + timedelta(seconds=_RETRY_DELAYS[failures - 1])).isoformat(
            timespec="milliseconds"
        )
    _note_failure(conn, table, stamp, reason)
    changed = conn.execute(
        f"UPDATE {table} SET status=?, error=?, normal_failures=?, failed_at=?, next_retry_at=? "
        "WHERE id=? AND status='sending'",
        (
            "failed" if terminal else "queued",
            reason,
            failures,
            stamp if terminal else "",
            "" if terminal else retry_at,
            row["id"],
        ),
    ).rowcount
    if (
        kind == "rejected"
        and not uploading
        and table == "notifications"
        and json.loads(row["target_users"]) == {row["chat_id"]: 0}
    ):
        # 在途取消事件可能删掉原行。仍按原群处理，不影响同名个人或已换绑的项目。
        conn.execute(
            "UPDATE project_notify SET group_rejected=1 WHERE wecom_chatid=?",
            (row["chat_id"],),
        )
        changed += _stop_pending(
            conn,
            table,
            reason,
            "chat_id=? AND target_users=?",
            (row["chat_id"], row["target_users"]),
        )
    return changed, bool(pause)


def _drain_table(
    table: str,
    *,
    limit: int,
    media_cache: dict[str, str],
    pacing: float,
) -> tuple[int, int, bool]:
    with db.connect(write=True) as conn:
        stamp = db.now()
        # 淘汰过期记录不等渠道冷却或行级退避结束。
        failed = _stop_pending(
            conn,
            table,
            _EXPIRED,
            "julianday(created_at) IS NULL OR julianday(created_at)<=julianday(?, '-1 day')",
            (stamp,),
        )
        # 持有独占 notify.lock。遗留的 sending 可能已被上游接受，不能自动重发。
        failed += _stop_pending(
            conn, table, str(_unknown_delivery()), "status='sending'"
        )
        if db.setting(conn, f"{table}:cooldown_until") > stamp:
            return 0, failed, True
        last_attempt = db.setting(conn, f"{table}:last_attempt_at")
        ids = [
            row["id"]
            for row in conn.execute(
                f"SELECT id FROM {table} WHERE status='queued' AND next_retry_at<=? "
                "ORDER BY id LIMIT ?",
                (stamp, limit),
            )
        ]
    sent = 0
    for idx, row_id in enumerate(ids):
        if idx and pacing > 0:
            time.sleep(pacing)
        # 逐条复核并认领。中断时其余候选仍是 queued，不增加尝试次数。
        with db.connect(write=True) as conn:
            row = _delivery_row(conn, table, row_id, "queued")
            if not row:
                continue
            img = None
            if table == "notifications" and row["msg_type"] == "image":
                img = _resolve_image(row["image_path"])
                if not img:
                    failed += _stop_pending(
                        conn,
                        table,
                        "二维码文件已不存在或路径无效，跳过发图",
                        "id=?",
                        (row_id,),
                    )
                    continue
            if _expired_24h(row["created_at"], datetime.now(UTC)):
                failed += _stop_pending(conn, table, _EXPIRED, "id=?", (row_id,))
                continue
            conn.execute(
                f"UPDATE {table} SET status='sending', attempts=attempts+1 WHERE id=?",
                (row_id,),
            )
            attempted = db.now()
            db.save_setting(conn, f"{table}:last_attempt_at", attempted)

        # 认领提交后可能已撤权、缩减了混合邮件的收件人，或刚好跨过有效期。
        with db.connect(write=True) as conn:
            row = _delivery_row(conn, table, row_id, "sending")
            if not row or _expired_24h(row["created_at"], datetime.now(UTC)):
                # 仍持有 notify.lock，确认没有外呼时撤销本次尝试计数。
                db.save_setting(conn, f"{table}:last_attempt_at", last_attempt)
                if row:
                    conn.execute(
                        f"UPDATE {table} SET attempts=attempts-1 WHERE id=?", (row_id,)
                    )
                    failed += _stop_pending(conn, table, _EXPIRED, "id=?", (row_id,))
                continue
        last_attempt = attempted

        media_id = None
        try:
            if img:
                media_id = media_cache.get(row["image_path"])
                if not media_id:
                    media_id = _upload_image(img)
                    media_cache[row["image_path"]] = media_id
                with db.connect() as conn:
                    row = _delivery_row(conn, table, row_id, "sending")
                if not row:
                    continue
                if _expired_24h(row["created_at"], datetime.now(UTC)):
                    with db.connect(write=True) as conn:
                        failed += _stop_pending(
                            conn, table, _EXPIRED, "id=?", (row_id,)
                        )
                    continue
                _send_image(row["chat_id"], media_id)
            elif table == "notifications":
                _send_markdown(row["chat_id"], row["content"])
            else:
                _send_mail(json.loads(row["recipients"]), row["subject"], row["html"])
        except NotifyError as exc:
            with db.connect(write=True) as conn:
                count, stop = _record_failure(
                    conn,
                    table,
                    row,
                    exc,
                    uploading=img is not None and media_id is None,
                )
            failed += count
            if stop:
                return sent, failed, True
            continue
        with db.connect(write=True) as conn:
            stamp = db.now()
            db.save_setting(conn, f"{table}:last_success_at", stamp)
            sent += conn.execute(
                f"UPDATE {table} SET status='sent', error='', sent_at=?, next_retry_at='' "
                "WHERE id=? AND status='sending'",
                (stamp, row_id),
            ).rowcount
    return sent, failed, not ids


_RETENTION_INTERVAL_SECONDS = 3600
_RETENTION_DAYS = 30
_BIND_RETENTION_HOURS = 24
_LOG_CHANNELS = ("agent", "wechat", "android", "ios", "static")


def prune_history(
    conn: sqlite3.Connection,
    *,
    days: int = _RETENTION_DAYS,
    bind_hours: int = _BIND_RETENTION_HOURS,
    now: datetime | None = None,
) -> dict[str, int]:
    """Prune terminal notifications, expired bind sessions, and old inactive run logs."""
    current = now or datetime.now(UTC)
    cutoff = (current - timedelta(days=days)).isoformat(timespec="milliseconds")
    bind_cutoff = (current - timedelta(hours=bind_hours)).isoformat(
        timespec="milliseconds"
    )
    removed_notify = conn.execute(
        "DELETE FROM notifications WHERE status IN ('sent','failed') AND created_at < ?",
        (cutoff,),
    ).rowcount
    removed_mail = conn.execute(
        "DELETE FROM mail_notifications WHERE status IN ('sent','failed') AND created_at < ?",
        (cutoff,),
    ).rowcount
    removed_binds = conn.execute(
        "DELETE FROM wecom_binds WHERE expires_at < ?",
        (bind_cutoff,),
    ).rowcount
    active_ids = {
        row[0]
        for row in conn.execute(
            "SELECT id FROM runs WHERE result IN ('running','queued','starting','building','uploading','waiting')"
        )
    }
    removed_logs = 0
    logs_root = db.home() / "logs"
    mtime_cutoff = current.timestamp() - days * 86400
    for channel in _LOG_CHANNELS:
        folder = logs_root / channel
        if folder.is_symlink() or not folder.is_dir():
            continue
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if not entry.name.startswith("run-") or not entry.name.endswith(".log"):
                continue
            stem = entry.name[4:-4]
            if not stem.isdecimal() or int(stem) in active_ids:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_mtime >= mtime_cutoff:
                    continue
                Path(entry.path).unlink()
                removed_logs += 1
            except OSError:
                continue
    return {
        "notifications": removed_notify,
        "mail_notifications": removed_mail,
        "wecom_binds": removed_binds,
        "logs": removed_logs,
    }


def _maybe_prune_history() -> None:
    now_ts = int(time.time())
    try:
        with db.connect() as conn:
            last_raw = db.setting(conn, "history_pruned_at")
        last_ts = int(last_raw) if last_raw.isdecimal() else 0
        if now_ts - last_ts < _RETENTION_INTERVAL_SECONDS:
            return
        with db.connect(write=True) as conn:
            prune_history(conn)
            db.save_setting(conn, "history_pruned_at", str(now_ts))
    except Exception:
        return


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
        for table in ("notifications", "mail_notifications"):
            for _ in range(_DRAIN_MAX_ROUNDS):
                sent_now, failed_now, stop = _drain_table(
                    table,
                    limit=limit,
                    media_cache=media_cache,
                    pacing=pacing,
                )
                sent += sent_now
                failed += failed_now
                if stop:
                    break
        _maybe_prune_history()
        return {"sent": sent, "failed": failed}


def has_pending() -> bool:
    """Return True when either notification queue has rows ready to deliver or recover."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return False
    try:
        stamp = db.now()
        with db.connect() as conn:
            for table in ("notifications", "mail_notifications"):
                if conn.execute(
                    f"SELECT 1 FROM {table} WHERE status='sending' "
                    "OR (status='queued' AND next_retry_at<=?) LIMIT 1",
                    (stamp,),
                ).fetchone():
                    return True
    except Exception:
        return False
    return False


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


def _channel_status(
    conn: sqlite3.Connection, table: str, prefix: str, now: datetime
) -> dict[str, str | int | bool]:
    stamp = now.isoformat(timespec="milliseconds")
    since = (now - timedelta(hours=24)).isoformat(timespec="milliseconds")
    enabled = mail_enabled(conn) if table == "mail_notifications" else is_enabled(conn)
    cooldown = db.setting(conn, f"{table}:cooldown_until")
    cooling = enabled and cooldown > stamp
    # notify status 也可在尚未迁移的旧库上只读运行，不回显旧版 error 原文。
    columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    failed_at = (
        "coalesce(nullif(failed_at,''),created_at)"
        if "failed_at" in columns
        else "created_at"
    )
    counts = conn.execute(
        "SELECT count(*) FILTER (WHERE status IN ('queued','sending')) AS queued, "
        "count(*) FILTER (WHERE status='sent' AND julianday(sent_at)>=julianday(?)) AS sent, "
        f"count(*) FILTER (WHERE status='failed' AND {failed_at}>=?) AS failed, "
        "max(sent_at) FILTER (WHERE status='sent' AND julianday(sent_at) IS NOT NULL) AS last_sent, "
        "min(next_retry_at) FILTER (WHERE status='queued' AND "
        "(julianday(next_retry_at)>julianday(?) OR (? AND next_retry_at=''))) "
        f"AS retry FROM {table}",
        (since, since, stamp, cooling),
    ).fetchone()
    # 冷却期间新入队的记录没有行级退避，到期即可派发。
    retry = max(cooldown, counts["retry"] or "")
    return {
        prefix + "enabled": enabled,
        prefix + "queued": counts["queued"],
        prefix + "sent_24h": counts["sent"],
        prefix + "failed_24h": counts["failed"],
        prefix + "last_attempt_at": db.setting(conn, f"{table}:last_attempt_at"),
        prefix + "last_success_at": db.setting(conn, f"{table}:last_success_at")
        or counts["last_sent"]
        or "",
        prefix + "last_failure_at": db.setting(conn, f"{table}:last_failure_at"),
        prefix + "last_error": db.setting(conn, f"{table}:last_error"),
        prefix + "next_retry_at": retry if enabled and retry > stamp else "",
        prefix + "cooldown_reason": db.setting(conn, f"{table}:cooldown_reason")
        if cooling
        else "",
    }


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
    rejected = 0
    if "group_rejected" in {
        r[1] for r in conn.execute("PRAGMA table_info(project_notify)")
    }:
        rejected = conn.execute(
            "SELECT count(DISTINCT wecom_chatid) FROM project_notify WHERE group_rejected=1"
        ).fetchone()[0]
    now = datetime.now(UTC)
    return NotifyStatus(
        cli_ready=cli_ready,
        cli_version=version,
        auth_ready=auth_ready,
        auth_detail=auth_detail,
        bot_qr_ready=bot_qr_path() is not None,
        admin_wecom_userid=admin_row["wecom_userid"] if admin_row else "",
        admin_wecom_name=admin_row["wecom_name"] if admin_row else "",
        events=event_options(),
        group_warning=(
            f"{rejected} 个项目群拒收消息（93001），已暂停向这些群发送。请在项目设置中核对或解除绑定。"
            if rejected
            else ""
        ),
        **_channel_status(conn, "notifications", "", now),
        **_channel_status(conn, "mail_notifications", "mail_", now),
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
    from PIL import ImageOps

    try:
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as img:
            if img.width * img.height > 16_000_000 or getattr(
                img, "is_animated", False
            ):
                raise NotifyError("仅支持不超过 1600 万像素的静态图片")
            oriented = ImageOps.exif_transpose(img)
            clean = oriented.convert("RGBA")
            clean.info.clear()
            out = io.BytesIO()
            clean.save(out, format="PNG", optimize=True)
            encoded = out.getvalue()
            if len(encoded) > _BOT_QR_MAX_BYTES:
                raise NotifyError("解码后二维码图片过大，请压缩后重试")
            return encoded
    except NotifyError:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
    ) as exc:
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
    baseline: dict[str, str] = {}
    for session in list_sessions():
        if session.chat_type == "single":
            baseline[session.chat_id] = max(
                baseline.get(session.chat_id, ""), session.last_msg_time
            )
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
    if row["status"] == "expired" or db.now() >= row["expires_at"]:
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
            detail="请填写企业微信收到的 6 位验证码，未收到请重新发起绑定",
        )
    if row["candidate_chat_id"]:
        return WecomBindPoll(
            status="waiting",
            detail="正在向你的企业微信发送验证码，请稍候…",
        )
    try:
        baseline = json.loads(row["baseline"])
    except ValueError:
        baseline = None
    if not isinstance(baseline, dict) or not all(
        isinstance(stamp, str) and stamp.strip() for stamp in baseline.values()
    ):
        return WecomBindPoll(status="expired", detail="无法核对原会话，请重新发起绑定")
    sessions = _list_sessions_cached()
    updated = [
        s
        for s in sessions
        if s.chat_type == "single" and s.last_msg_time > baseline.get(s.chat_id, "")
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
        if db.now() >= row["expires_at"]:
            conn.execute(
                "UPDATE wecom_binds SET status='expired' WHERE id=? AND status='waiting'",
                (bind_id,),
            )
            return WecomBindPoll(status="expired", detail="绑定已超时，请重新发起")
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
                    detail="请填写企业微信收到的 6 位验证码，未收到请重新发起绑定",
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
    detail = "验证码已发送，请填写企业微信收到的 6 位验证码"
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
    except NotifyError as exc:
        if not exc.unknown:
            # 前端会轮询 waiting 会话，权限、限流或拒收不能每隔几秒重新发码。
            stop = _classify_delivery_error(exc) != "normal"
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE wecom_binds SET status=?, candidate_chat_id='', candidate_name='', code_hash='' "
                    "WHERE id=? AND status='waiting' AND candidate_chat_id=? AND code_hash=?",
                    (
                        "expired" if stop else "waiting",
                        bind_id,
                        candidate.chat_id,
                        code_hash,
                    ),
                )
            if stop:
                return WecomBindPoll(
                    status="expired",
                    detail="暂时无法发送验证码，请稍后重新发起绑定",
                )
            raise
        # 送达未知时保留原验证码，避免下一次自动轮询再次发码。
        detail = "未确认验证码是否送达，如已收到请输入 6 位验证码，未收到请重新发起绑定"
    with db.connect(write=True) as conn:
        conn.execute(
            "UPDATE wecom_binds SET status='code_sent' "
            "WHERE id=? AND status='waiting' AND candidate_chat_id=? AND code_hash=?",
            (bind_id, candidate.chat_id, code_hash),
        )
    return WecomBindPoll(
        status="code_sent",
        candidate_name=candidate.chat_name,
        detail=detail,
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
        elif row["status"] == "expired" or db.now() >= row["expires_at"]:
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
