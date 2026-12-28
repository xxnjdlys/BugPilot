"""Read one run's private log as a readable activity stream.

`bugpilot log` turns the JSONL events that pi_agent streams into
logs/agent/run-<id>.log into short lines: what the model said and every tool
call, oldest first. `-f` keeps following the file while the Worker runs. A
preview run (`runs.stage` of `wechat` or `build`) routes to the log its
executor wrote under logs/<platform>/ instead, which is printed as escaped
plain text.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import time

from . import db
from .cli_ui import Option, RUN_RESULT_META, RUN_STAGE_LABELS, UI

_TOOL_LIMIT = 160
_TEXT_LIMIT = 200
_FOLLOW_SECONDS = 1.0
_RECENT_LIMIT = 10
# What the web shows of a preview log; the whole file stays on the Mac.
_TAIL_BYTES = 64 * 1024


def log_path(stage: str, run_id: int, *, platform: str = "") -> Path:
    """Where an executor wrote a WeChat, Android, iOS or static preview run's log."""
    if stage == "wechat":
        folder = "wechat"
    elif stage == "preview":
        folder = "static"
    elif platform in ("android", "ios"):
        folder = platform
    else:
        folder = "android"
        try:
            with db.connect() as conn:
                row = conn.execute(
                    "SELECT platform FROM build_runs WHERE run_id=?", (run_id,)
                ).fetchone()
                if row and row["platform"] in ("android", "ios"):
                    folder = row["platform"]
        except Exception:
            pass
    return db.home() / "logs" / folder / f"run-{run_id}.log"


def tail(stage: str, run_id: int, limit: int = _TAIL_BYTES) -> str | None:
    """The last `limit` bytes of a preview log, control characters escaped so it cannot
    forge a prompt or a QR. None while the executor has not created the file."""
    path = log_path(stage, run_id)
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            if size > limit:
                handle.seek(size - limit)
                handle.readline()
            data = handle.read(limit)
    except OSError:
        return None
    return _escape(data.decode("utf-8", "replace"))


def _short(text, limit):
    return " ".join(str(text).split())[:limit]


def _text_of(message):
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    return ""


def _tool_line(name, args):
    args = args if isinstance(args, dict) else {}
    if name == "bash":
        line = f"▶ bash {_short(args.get('command', ''), _TOOL_LIMIT)}"
    elif name in ("read", "write", "edit", "ls"):
        line = f"▶ {name} {_short(args.get('path', ''), _TOOL_LIMIT)}"
    elif name in ("grep", "find"):
        line = f"▶ {name} {_short(args.get('pattern', ''), _TOOL_LIMIT)}"
    elif name == "bugpilot_report":
        line = f"▶ 报告 {args.get('status', '')}"
    else:
        line = f"▶ {name}"
    return line.rstrip()


def _format(line):
    """One printable line per event; a non-JSON line (old stderr tail) passes through."""
    try:
        event = json.loads(line)
    except ValueError:
        return line
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind == "tool_execution_start":
        return _tool_line(event.get("toolName") or "?", event.get("args"))
    if kind == "message_end":
        message = event.get("message") or {}
        if message.get("role") != "assistant":
            return None
        text = _short(_text_of(message), _TEXT_LIMIT)
        return f"● {text}" if text else None
    return None


def _style_event(line: str, ui: UI | None) -> str:
    if ui is None or not ui.styled:
        return line
    rail = ui.dim("│")
    if line.startswith("▶ "):
        body = line[2:]
        tool, _, detail = body.partition(" ")
        tool_colored = ui.yellow(tool) if tool == "报告" else ui.cyan(tool)
        if detail:
            return f"{rail}  {ui.cyan('▶')} {ui.bold(tool_colored)} {detail}"
        return f"{rail}  {ui.cyan('▶')} {ui.bold(tool_colored)}"
    if line.startswith("● "):
        return f"{rail}  {ui.green('●')} {line[2:]}"
    return f"{rail}  {ui.yellow(line)}"


def _emit(handle, state, ui: UI | None = None):
    """Print every complete new line; keep a trailing partial line buffered."""
    chunk = handle.read()
    if not chunk:
        return
    pending = state["pending"] + chunk.decode("utf-8", "replace")
    lines = pending.splitlines(keepends=True)
    for line in lines:
        if not line.endswith("\n"):
            break
        state["pending"] = ""
        out = _format(line.strip())
        if out:
            print(_style_event(out, ui), flush=True)
    state["pending"] = lines[-1] if lines and not lines[-1].endswith("\n") else ""


def _plain(handle, state, ui: UI | None = None):
    """A preview log is build and code output written by the trusted parent: shown line
    by line, with control characters escaped so it cannot forge a prompt or a QR."""
    chunk = handle.read()
    if not chunk:
        return
    pending = state["pending"] + chunk.decode("utf-8", "replace")
    lines = pending.splitlines(keepends=True)
    for line in lines:
        if not line.endswith("\n"):
            break
        state["pending"] = ""
        escaped = _escape(line.rstrip("\n"))
        if ui is not None and ui.styled:
            print(f"{ui.dim('│')}  {escaped}", flush=True)
        else:
            print(escaped, flush=True)
    state["pending"] = lines[-1] if lines and not lines[-1].endswith("\n") else ""


_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


def _escape(text: str) -> str:
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):04x}", text)


def _stage_label(row) -> str:
    """A build run names its platform: `Android 预览`."""
    if row["stage"] == "build" and row["platform"]:
        return f"{'Android' if row['platform'] == 'android' else 'iOS'} 预览"
    return RUN_STAGE_LABELS.get(row["stage"], row["stage"])


def _pick(conn, run_id, follow):
    sql = (
        "SELECT r.id, r.project_id, r.number, r.stage, r.result, r.started_at,"
        " p.name AS project, b.platform FROM runs r JOIN projects p ON p.id=r.project_id"
        " LEFT JOIN build_runs b ON b.run_id=r.id"
    )
    if run_id is not None:
        return conn.execute(sql + " WHERE r.id=?", (run_id,)).fetchone()
    if follow:
        row = conn.execute(
            sql
            + " WHERE r.result='running' AND r.stage!='merge' ORDER BY r.id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            return row
    return conn.execute(sql + " ORDER BY r.id DESC LIMIT 1").fetchone()


def recent_runs(conn, limit: int = _RECENT_LIMIT):
    sql = (
        "SELECT r.id, r.project_id, r.number, r.stage, r.result, r.started_at,"
        " p.name AS project, b.platform FROM runs r JOIN projects p ON p.id=r.project_id"
        " LEFT JOIN build_runs b ON b.run_id=r.id"
        " ORDER BY r.id DESC LIMIT ?"
    )
    return conn.execute(sql, (limit,)).fetchall()


def _format_time(raw: str) -> str:
    if not raw:
        return ""
    return raw.replace("T", " ")[:19]


def _subject(row) -> str:
    scope = "主分支预览" if row["number"] is None else f"Bug #{row['number']}"
    return f"{row['project']} · {scope}"


def pick_run_interactive(conn, ui: UI):
    rows = recent_runs(conn)
    if not rows:
        return None
    options: list[Option] = []
    for row in rows:
        stage_cn = _stage_label(row)
        result_cn, tone = RUN_RESULT_META.get(row["result"], (row["result"], "dim"))
        label = f"#{row['id']}  {_subject(row)}"
        lamp = ui.lamp(result_cn, tone)
        hint = f"{stage_cn} · {lamp} · {_format_time(row['started_at'])}"
        options.append(Option(str(row["id"]), label, hint))
    picked = ui.select("选择要查看的运行记录", options, allow_cancel=True)
    if picked is None:
        return None
    return _pick(conn, int(picked), False)


def _render_header(row, ui: UI) -> None:
    if not ui.styled:
        print(
            f"运行 #{row['id']} · {_subject(row)}"
            f" · 阶段 {row['stage']} · {row['result']} · 开始 {row['started_at']}",
            flush=True,
        )
        return
    stage_cn = _stage_label(row)
    result_cn, tone = RUN_RESULT_META.get(row["result"], (row["result"], "dim"))
    ui.banner(
        f"运行 #{row['id']}",
        _subject(row),
    )
    ui.bar(
        f"{ui.dim('阶段')} {ui.bold(stage_cn)} {ui.dim(f'({row['stage']})')}"
        f"  {ui.dim('·')}  {ui.lamp(result_cn, tone)}"
        f"  {ui.dim('·')}  {ui.dim(_format_time(row['started_at']))}"
    )
    ui.bar()


def _stream_run(row, *, follow: bool, ui: UI) -> int:
    _render_header(row, ui)
    # WeChat, Android, iOS and static preview logs come from executors; repair logs from Pi.
    preview = row["stage"] in ("wechat", "build", "preview")
    log = (
        log_path(row["stage"], row["id"])
        if preview
        else db.home() / "logs" / "agent" / f"run-{row['id']}.log"
    )
    if not log.exists():
        if preview:
            msg = f"这次{_stage_label(row)}运行还没有日志文件，执行器认领后才会创建。"
            if ui.styled:
                ui.note(msg)
                ui.end()
            else:
                print(msg)
            return 0
        if not (follow and row["result"] == "running"):
            msg = "这次运行还没有日志文件，Agent 开始执行后才会创建。"
            if ui.styled:
                ui.note(msg)
                ui.end()
            else:
                print(msg)
            return 0
        wait_msg = "等待日志文件创建……（Ctrl+C 退出）"
        if ui.styled:
            ui.note(wait_msg)
        else:
            print(wait_msg, flush=True)
        while not log.exists():
            time.sleep(_FOLLOW_SECONDS)
    with log.open("rb") as handle:
        state = {"pending": ""}
        emitter = _plain if preview else _emit
        emitter(handle, state, ui)
        if not follow:
            if ui.styled:
                ui.end()
            return 0
        follow_banner = "—— 跟随中，Ctrl+C 退出 ——"
        if ui.styled:
            ui.bar()
            ui.bar(ui.cyan(follow_banner))
        else:
            print(follow_banner, flush=True)
        while True:
            time.sleep(_FOLLOW_SECONDS)
            emitter(handle, state, ui)


def run_log(args, ui: UI | None = None) -> int:
    ui = ui or UI()
    pick_mode = bool(getattr(args, "pick", False))
    follow = bool(getattr(args, "follow", False))
    run_id = getattr(args, "run", None)

    with db.connect() as conn:
        if pick_mode and run_id is None and ui.interactive:
            row = pick_run_interactive(conn, ui)
            if row is None:
                has_any = conn.execute("SELECT 1 FROM runs LIMIT 1").fetchone()
                if not has_any:
                    if ui.styled:
                        ui.warn("还没有运行记录。")
                    else:
                        print("还没有运行记录。")
                    return 1
                return 0
        else:
            row = _pick(conn, run_id, follow)
            if row is None:
                msg = "没有找到这次运行。" if run_id is not None else "还没有运行记录。"
                if ui.styled:
                    ui.warn(msg)
                else:
                    print(msg)
                return 1

    while True:
        code = _stream_run(row, follow=follow, ui=ui)
        if code != 0 or follow or not ui.interactive or not ui.raw_tty:
            return code
        options: list[Option] = []
        if row["result"] == "running":
            options.append(
                Option("follow", "实时跟随本次运行 (-f)", "持续输出新增事件")
            )
        with db.connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        if total > 1:
            options.append(
                Option(
                    "pick",
                    "查看其他运行记录",
                    f"最近共 {min(total, _RECENT_LIMIT)} 条可选",
                )
            )
        if not options:
            return 0
        options.append(Option("exit", "退出", "返回终端"))
        action = ui.select("下一步操作", options, allow_cancel=True)
        if action == "follow":
            follow = True
            continue
        if action == "pick":
            with db.connect() as conn:
                next_row = pick_run_interactive(conn, ui)
            if next_row is None:
                return 0
            row = next_row
            continue
        return 0
