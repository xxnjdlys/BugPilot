from datetime import UTC, datetime, timedelta
import sqlite3

from . import db
from .models import AgentConfig

KEY = "next_scan_at"


def _now() -> datetime:
    return datetime.now(UTC)


def now_iso() -> str:
    return _now().isoformat()


def _due(conn, minutes, now, *, reset=False):
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("扫描间隔必须是 1–1440 的整数分钟")
    if not reset and (stored := db.setting(conn, KEY)):
        return datetime.fromisoformat(stored)
    base = now.replace(second=0, microsecond=0)
    if minutes != 30:
        # Align to whole minutes so launchd's :00 minute tick catches the due time immediately.
        return base + timedelta(minutes=minutes)
    # Follow local :00/:30, including clock changes. A newly installed job can
    # run in the current boundary minute, but a settings change starts a new cycle.
    due = base
    if reset:
        due += timedelta(minutes=1)
    while due.astimezone().minute % 30:
        due += timedelta(minutes=1)
    return due


def reset(conn: sqlite3.Connection, minutes: int) -> None:
    db.save_setting(conn, KEY, _due(conn, minutes, _now(), reset=True).isoformat())


def saved_interval(conn: sqlite3.Connection) -> int:
    """The saved Agents scan interval, or the default 30, without invoking Pi."""
    value = db.setting(conn, "agents")
    if not value:
        return 30
    try:
        return AgentConfig.model_validate_json(value).interval_minutes
    except ValueError:
        return 30


def next_scan_at(conn: sqlite3.Connection, minutes: int) -> str:
    return _due(conn, minutes, _now()).isoformat()


def take_turn(conn: sqlite3.Connection, minutes: int) -> bool:
    now = _now()
    due = _due(conn, minutes, now)
    if now < due:
        if not db.setting(conn, KEY):
            db.save_setting(conn, KEY, due.isoformat())
        return False
    if minutes == 30:
        due = _due(conn, minutes, now, reset=True)
    else:
        due = due.replace(second=0, microsecond=0)
        period = timedelta(minutes=minutes)
        due += period * ((now - due) // period + 1)
    db.save_setting(conn, KEY, due.isoformat())
    return True
