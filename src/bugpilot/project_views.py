"""Read models shared by the HTTP and MCP entry points."""

from __future__ import annotations

import json
import os
import sqlite3
from typing import TYPE_CHECKING

from fastapi import HTTPException

from . import db, lists, preview, runlog, schedule, worker
from .models import (
    ConflictProgress,
    Detail,
    Event,
    Project,
    ProjectPreview,
    Repo,
    ScanSchedule,
)

if TYPE_CHECKING:
    from .operations import Context


def project(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    admin: bool = True,
    prefetched: dict | None = None,
) -> Project:
    repos = [Repo.model_validate(r) for r in json.loads(row["repos"])]
    agent_mode = any(r.verify == "agent" for r in repos)
    blockers = [f"{r.name}: {msg}" for r in repos for msg in r.blockers]
    unverified = [f"{r.name}: {msg}" for r in repos for msg in r.unverified]
    if row["fault"]:
        blockers.append(row["fault"])
    if not admin:
        repos = []
        blockers = ["自动修复需管理员检查"] if blockers else []
        unverified = (
            ["此项目由 Agent 自行验证，BugPilot 不做独立验证"] if agent_mode else []
        )
    if prefetched is not None:
        counts = dict(prefetched["counts"].get(row["id"], {}))
        cf = prefetched["cloud"] if row["access"] == "both" else None
        lan_base = prefetched["lan_url"]
    else:
        counts = dict(
            conn.execute(
                "SELECT status,count(*) FROM bugs WHERE project_id=? GROUP BY status",
                (row["id"],),
            )
        )
        cf = db.cloud(conn) if row["access"] == "both" else None
        lan_base = db.lan_url() if (admin or not cf) else ""
    local = f"{lan_base}/p/{row['id']}" if (admin or not cf) else ""
    wechat = None
    android = None
    ios = None
    static_preview = None
    recommended_previews: list[str] = []
    if admin:
        from .previews import android as android_preview
        from .previews import ios as ios_preview
        from .previews import static as static_preview_mod
        from .previews import wechat as wechat_preview

        wechat = wechat_preview.project_info(conn, row, repos)
        android = android_preview.project_info(conn, row, repos)
        ios = ios_preview.project_info(conn, row, repos)
        static_preview = static_preview_mod.project_info(conn, row, repos)
        recommended_previews = preview.recommended_previews(repos)
    wecom_chatid = ""
    wecom_chat_name = ""
    notify_events: list[str] | None = None
    if admin:
        if prefetched is not None:
            pn = prefetched["notify"].get(row["id"])
        else:
            pn = conn.execute(
                "SELECT wecom_chatid, wecom_chat_name, notify_events FROM project_notify WHERE project_id=?",
                (row["id"],),
            ).fetchone()
        if pn:
            wecom_chatid = pn["wecom_chatid"]
            wecom_chat_name = pn["wecom_chat_name"]
            if pn["notify_events"]:
                try:
                    parsed = json.loads(pn["notify_events"])
                    if isinstance(parsed, list):
                        notify_events = [str(item) for item in parsed]
                except ValueError:
                    notify_events = None
    return Project(
        id=row["id"],
        name=row["name"],
        access=row["access"],
        enabled=bool(row["enabled"]) and not blockers,
        blockers=blockers,
        unverified=unverified,
        repos=repos,
        counts=counts,
        url=f"https://{cf.hostname}/p/{row['id']}" if cf else local,
        lan_url=local if admin else None,
        auto_merge=bool(row["auto_merge"]),
        main_branch=row["main_branch"] if admin else "",
        wechat=wechat,
        android=android,
        ios=ios,
        static_preview=static_preview,
        recommended_previews=recommended_previews,
        wecom_chatid=wecom_chatid,
        wecom_chat_name=wecom_chat_name,
        notify_events=notify_events,
    )


def list_projects(ctx: Context) -> list[Project]:
    rows = list(ctx.visible())
    if not rows:
        return []
    ids = [r["id"] for r in rows]
    marks = ",".join("?" for _ in ids)
    counts_by_pid: dict[str, dict[str, int]] = {}
    for pid, status, cnt in ctx.conn.execute(
        f"SELECT project_id, status, count(*) FROM bugs WHERE project_id IN ({marks}) "
        "GROUP BY project_id, status",
        ids,
    ):
        counts_by_pid.setdefault(pid, {})[status] = cnt
    notify_by_pid: dict[str, sqlite3.Row] = {}
    if ctx.user.admin:
        for pn in ctx.conn.execute(
            f"SELECT project_id, wecom_chatid, wecom_chat_name, notify_events "
            f"FROM project_notify WHERE project_id IN ({marks})",
            ids,
        ):
            notify_by_pid[pn["project_id"]] = pn
    need_cloud = any(r["access"] == "both" for r in rows)
    cf = db.cloud(ctx.conn) if need_cloud else None
    need_lan = ctx.user.admin or cf is None
    prefetched = {
        "counts": counts_by_pid,
        "notify": notify_by_pid,
        "cloud": cf,
        "lan_url": db.lan_url() if need_lan else "",
    }
    return [
        project(ctx.conn, r, admin=ctx.user.admin, prefetched=prefetched) for r in rows
    ]


def scan_schedule(ctx: Context) -> ScanSchedule:
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise HTTPException(409, "隔离预览副本内不能读取扫描计划")
    running = bool(
        ctx.conn.execute(
            "SELECT 1 FROM runs WHERE result='running' AND stage!='merge' LIMIT 1"
        ).fetchone()
    )
    return ScanSchedule(
        next_scan_at=schedule.next_scan_at(ctx.conn, schedule.saved_interval(ctx.conn)),
        server_time=schedule.now_iso(),
        running=running,
    )


def detail(pid: str, number: int, ctx: Context) -> Detail:
    bug = ctx.bug(pid, number)
    events = ctx.conn.execute(
        "SELECT * FROM events WHERE project_id=? AND number=? ORDER BY id",
        (pid, number),
    )
    runs = ctx.conn.execute(
        "SELECT r.*, b.platform, a.run_id IS NOT NULL AND a.removed_at='' AS apk, "
        "i.run_id IS NOT NULL AND i.removed_at='' AS ipa "
        "FROM runs r LEFT JOIN build_runs b ON b.run_id=r.id "
        "LEFT JOIN apks a ON a.run_id=r.id "
        "LEFT JOIN ipas i ON i.run_id=r.id "
        "WHERE r.project_id=? AND r.number=? ORDER BY r.id DESC",
        (pid, number),
    )
    hint = lists.merge_hints(ctx.conn, [bug]).get((pid, number))
    source = (
        worker.conflict_source(ctx.conn, pid, number)
        if ctx.user.admin and hint == "manual"
        else None
    )
    state = db.merge_repair(ctx.conn, pid, number)
    return Detail(
        merge_hint=hint,
        conflict_run_id=source["id"] if source else None,
        conflict_progress=ConflictProgress(
            branch=state["original_branch"],
            merge_id=state["merge_id"],
            written=bool(state["written"] and state["written"] == state["candidate"]),
        )
        if state
        else None,
        bug=bug,
        events=[Event.model_validate(dict(r)) for r in events],
        runs=[db.run_view(r) for r in runs],
        preview=preview.view(ctx.conn, pid, number, ctx.user.id, admin=ctx.user.admin),
        repair_risk=(
            worker.repair_risk(ctx.conn, pid, number)
            if ctx.user.admin and bug.status == "manual"
            else None
        ),
    )


def project_preview(
    pid: str, ctx: Context, *, include_progress: bool = False
) -> ProjectPreview:
    return preview.project_view(
        ctx.conn,
        ctx.require(pid),
        admin=ctx.user.admin,
        include_progress=include_progress,
    )


def run_log(pid: str, run_id: int, ctx: Context) -> dict[str, str | None]:
    """Only the current shared project run can supply a member's log summary."""
    project = ctx.require(pid)
    row = ctx.conn.execute(
        "SELECT id,stage,number,started_at,finished_at FROM runs WHERE id=? AND project_id=? "
        "AND stage IN ('wechat','build','preview')",
        (run_id, pid),
    ).fetchone()
    if not ctx.user.admin:
        if row and row["number"] is None:
            current = preview.project_view(
                ctx.conn, project, admin=False, include_progress=True
            )
            for item in current.platforms:
                if item.run_id == run_id and item.can_view_log:
                    return {"text": runlog.project_summary(row, item)}
        raise HTTPException(403, "只能查看当前项目预览的脱敏日志")
    if not row:
        raise HTTPException(404, "运行不存在或没有可查看的日志")
    return {"text": runlog.tail(row["stage"], run_id)}
