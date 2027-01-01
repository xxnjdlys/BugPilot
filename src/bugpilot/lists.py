"""问题与运行列表。游标只定位排序边界，权限与统计每次均在当前读事务内重算。"""

from __future__ import annotations

import base64
from collections.abc import Sequence
import json
import os
import sqlite3
from itertools import groupby
from typing import TYPE_CHECKING, Annotated

from fastapi import HTTPException
from pydantic import Field, TypeAdapter

from . import db, mergeback, preview, repair
from .models import (
    Bug,
    BugListItem,
    BugPage,
    MergeHint,
    PreviewHint,
    Run,
    RunPage,
    StatusFilter,
)
from .previews import shared

if TYPE_CHECKING:
    from .operations import Context

_CURSOR = TypeAdapter(tuple[str, Annotated[int, Field(ge=1, le=2**63 - 1)], str])


def _after(cursor: str) -> tuple[str, int, str]:
    try:
        data = base64.b64decode(cursor, altchars=b"-_", validate=True)
        return _CURSOR.validate_json(data, strict=True)
    except ValueError as exc:
        raise HTTPException(422, "无效的问题列表游标") from exc


def _scope(ctx: Context, project_id: str | None) -> tuple[str, list[str]]:
    projects = [ctx.require(project_id)] if project_id is not None else ctx.visible()
    ids = [p["id"] for p in projects]
    # 仅拼接绑定占位符。无可见项目时子句恒假。
    return ("project_id IN (" + ",".join("?" for _ in ids) + ")" if ids else "0"), ids


def merge_hints(
    conn: sqlite3.Connection, visible: Sequence[Bug]
) -> dict[tuple[str, int], MergeHint]:
    """Derive display state for the visible page or detail, without touching run history."""
    return _merge_hints(
        conn,
        {
            (bug.project_id, bug.number): None
            for bug in visible
            if bug.status == "closed"
        },
    )


def _merge_hints(
    conn: sqlite3.Connection, targets: dict[tuple[str, int], int | None]
) -> dict[tuple[str, int], MergeHint]:
    """An optional run ID restricts a hint to that exact merge, even on an older page."""
    if not targets:
        return {}
    # Select the latest run before filtering by outcome. A conflict candidate
    # supersedes the original failed merge, even if it has no merge run yet.
    rows = conn.execute(
        f"""
        WITH requested(project_id, number, expected_id) AS (
            VALUES {",".join("(?,?,?)" for _ in targets)}
        ), latest AS (
            SELECT project_id, number,
                   max(id) FILTER (WHERE stage='merge') AS merge_id,
                   max(id) FILTER (WHERE result='modified') AS fix_id
            FROM runs WHERE (project_id, number) IN (SELECT project_id, number FROM requested)
            AND (stage='merge' OR result='modified')
            GROUP BY project_id, number
        )
        SELECT l.*, p.repos, m.result, m.commits AS merge_commits, f.commits,
               a.repository, a.target_branch, a.repair_id, c.run_id, c.candidate
        FROM latest l JOIN requested q USING (project_id, number)
        JOIN bugs b USING (project_id, number)
        JOIN projects p ON p.id=l.project_id
        LEFT JOIN merge_repairs c USING (project_id, number)
        LEFT JOIN runs m ON m.id=l.merge_id AND (c.source_id IS NULL OR c.merge_id=m.id)
        LEFT JOIN merge_authorizations a ON a.run_id=m.id
        LEFT JOIN runs f ON f.id=l.fix_id
        WHERE b.status='closed' AND (q.expected_id IS NULL OR q.expected_id=m.id)
          AND (m.id IS NULL OR m.result IN ('manual','waiting'))
        ORDER BY l.project_id
        """,
        [value for key, run_id in targets.items() for value in (*key, run_id)],
    )
    hints: dict[tuple[str, int], MergeHint] = {}
    for pid, group in groupby(rows, key=lambda r: r["project_id"]):
        records = list(group)
        for row in records:
            if row["result"]:
                hints[pid, row["number"]] = row["result"]
        if os.getenv("BUGPILOT_PREVIEW_ID") or not any(
            row["fix_id"] for row in records
        ):
            continue
        repos = json.loads(records[0]["repos"])
        if len(repos) != 1:
            continue
        item = repos[0]
        identity = preview.repository_identity(item)
        if not identity:
            continue
        candidates = {}
        for row in records:
            if row["repository"] is not None and (
                row["repository"] != identity
                or row["target_branch"] != item["branch"]
                or row["repair_id"] != row["fix_id"]
            ):
                continue
            if not row["fix_id"] or not (fix := shared.repair_fix(row, item["name"])):
                continue
            if row["merge_commits"] is not None:
                merged = json.loads(row["merge_commits"])
                if (
                    len(merged) != 1
                    or repair.commit_oid(merged[0], item["name"]) != fix
                ):
                    continue
            if row["candidate"] is not None and (
                row["run_id"] != row["fix_id"] or row["candidate"] != fix
            ):
                continue
            candidates[row["number"]] = fix
        if not candidates:
            continue
        try:
            repo = shared.project_head(repos)
        except (OSError, shared.PreviewError):
            continue
        merged_fixes = mergeback.merged_fixes(repo, set(candidates.values()))
        for number, fix in candidates.items():
            if fix in merged_fixes:
                hints[pid, number] = "manually_merged"
    return hints


def preview_hints(
    conn: sqlite3.Connection, visible: Sequence[Bug]
) -> dict[tuple[str, int], PreviewHint]:
    """Derive current-round preview/build display state for visible modified bugs."""
    modified = [
        (bug.project_id, bug.number) for bug in visible if bug.status == "modified"
    ]
    if not modified:
        return {}
    # 先定位本轮最新修复提交，再按各预览端取该轮之后的最新一次运行，最后按结果筛选，
    # 避免旧轮次修复或重试前的历史失败在列表中重新冒出。
    rows = conn.execute(
        f"""
        WITH requested(project_id, number) AS (
            VALUES {",".join("(?,?)" for _ in modified)}
        ), latest_fix AS (
            SELECT project_id, number,
                   max(id) FILTER (WHERE result='modified') AS fix_id
            FROM runs
            WHERE (project_id, number) IN (SELECT project_id, number FROM requested)
              AND result='modified'
            GROUP BY project_id, number
        ), valid_fix AS (
            SELECT l.project_id, l.number, l.fix_id, f.commits,
                   c.source_id AS conflict_source_id, c.run_id AS conflict_run_id,
                   c.candidate
            FROM latest_fix l
            JOIN runs f ON f.id=l.fix_id
            LEFT JOIN merge_repairs c USING (project_id, number)
        ), latest_channel AS (
            SELECT r.project_id, r.number,
                   CASE
                       WHEN r.stage='build' THEN b.platform
                       ELSE r.stage
                   END AS channel,
                   max(r.id) AS run_id
            FROM valid_fix vf
            JOIN runs r ON r.project_id=vf.project_id AND r.number=vf.number
            LEFT JOIN build_runs b ON b.run_id=r.id
            WHERE r.id > vf.fix_id
              AND (
                  r.stage IN ('preview', 'wechat')
                  OR (r.stage='build' AND b.platform IN ('android', 'ios'))
              )
            GROUP BY r.project_id, r.number, channel
        )
        SELECT lc.project_id, lc.number, lc.channel, r.result,
               vf.fix_id, vf.commits, vf.conflict_source_id, vf.conflict_run_id, vf.candidate
        FROM latest_channel lc
        JOIN valid_fix vf USING (project_id, number)
        JOIN runs r ON r.id=lc.run_id
        WHERE r.result IN ('failed', 'queued', 'starting', 'building', 'uploading')
        ORDER BY lc.project_id, lc.number, lc.run_id DESC
        """,
        [value for key in modified for value in key],
    )
    hints: dict[tuple[str, int], PreviewHint] = {}
    for key, group in groupby(rows, key=lambda r: (r["project_id"], r["number"])):
        entries = []
        for row in group:
            if row["conflict_source_id"] is not None and (
                row["fix_id"] != row["conflict_run_id"]
                or not row["candidate"]
                or shared.repair_fix(row) != row["candidate"]
            ):
                continue
            entries.append((row["channel"], row["result"]))
        if not entries:
            continue
        failed = [channel for channel, state in entries if state == "failed"]
        if failed:
            hints[key] = (
                PreviewHint(state="failed", channel=failed[0])
                if len(failed) == 1
                else PreviewHint(state="failed", channel="multi", count=len(failed))
            )
            continue
        active = [
            (channel, state)
            for channel, state in entries
            if state in ("uploading", "building", "starting")
        ]
        if active:
            hints[key] = (
                PreviewHint(state=active[0][1], channel=active[0][0])
                if len(active) == 1
                else PreviewHint(state="building", channel="multi", count=len(active))
            )
            continue
        queued = [channel for channel, state in entries if state == "queued"]
        if queued:
            hints[key] = (
                PreviewHint(state="queued", channel=queued[0])
                if len(queued) == 1
                else PreviewHint(state="queued", channel="multi", count=len(queued))
            )
    return hints


def bugs(
    ctx: Context,
    *,
    project_id: str | None,
    status: StatusFilter,
    limit: int,
    cursor: str = "",
    page: int = 1,
    priority: int | None = None,
    reporter_id: int | None = None,
    q: str = "",
    include_reporters: bool = True,
) -> BugPage:
    if page < 1:
        raise HTTPException(422, "无效的问题列表页码")
    if cursor and page != 1:
        raise HTTPException(422, "游标与页码不能同时使用")
    scope, ids = _scope(ctx, project_id)
    where = scope
    params: list[str | int] = list(ids)
    if status == "open":
        where += " AND status!='closed'"
    elif status:
        where += " AND status=?"
        params.append(status)
    if priority is not None:
        where += " AND priority=?"
        params.append(priority)
    if reporter_id is not None:
        where += " AND reporter_id=?"
        params.append(reporter_id)
    source = "bugs b"
    if q.strip():
        # SQLite 内置 lower 仅转换 ASCII；保留原列表的大小写、跨字段及字面量匹配。
        ctx.conn.create_function("unicode_lower", 1, str.lower, deterministic=True)
        text = "'#'||number||' '||description||' '||reporter||' '||module||' '||version"
        if project_id is None:
            source += " JOIN projects p ON p.id=b.project_id"
            text += "||' '||p.name"
        where += f" AND instr(unicode_lower({text}),?)>0"
        params.append(q.strip().lower())
    total = ctx.conn.execute(
        f"SELECT count(*) FROM {source} WHERE {where}", params
    ).fetchone()[0]
    available = total
    if where != scope:
        available = ctx.conn.execute(
            f"SELECT count(*) FROM bugs WHERE {scope}", ids
        ).fetchone()[0]
    if cursor:
        stamp, number, pid = _after(cursor)
        where += " AND ((updated_at,number)<(?,?) OR ((updated_at,number)=(?,?) AND project_id>?))"
        params.extend((stamp, number, stamp, number, pid))
    order = "ORDER BY b.updated_at DESC, b.number DESC, b.project_id"
    if not cursor and page > 1:
        rows = ctx.conn.execute(
            f"SELECT b.* FROM {source} WHERE {where} {order} LIMIT ? OFFSET ?",
            [*params, limit + 1, (page - 1) * limit],
        ).fetchall()
    else:
        rows = ctx.conn.execute(
            f"SELECT b.* FROM {source} WHERE {where} {order} LIMIT ?",
            [*params, limit + 1],
        ).fetchall()
    items = [BugListItem.model_validate(dict(row)) for row in rows[:limit]]
    hints = merge_hints(ctx.conn, items)
    p_hints = preview_hints(ctx.conn, items)
    for item in items:
        key = (item.project_id, item.number)
        item.merge_hint = hints.get(key)
        item.preview_hint = p_hints.get(key)
    next_cursor = ""
    if len(rows) > limit:
        last = items[-1]
        data = _CURSOR.dump_json((last.updated_at, last.number, last.project_id))
        next_cursor = base64.urlsafe_b64encode(data).decode()
    # 成员选项覆盖整个可见范围，沿用每人最新的非空提报名，不读取账号通讯录。
    reporters = {}
    if include_reporters:
        reporters = dict(
            ctx.conn.execute(
                "SELECT reporter_id,reporter FROM ("
                "SELECT reporter_id,reporter,row_number() OVER (PARTITION BY reporter_id "
                "ORDER BY trim(reporter)='',updated_at DESC,number DESC,project_id) AS rank "
                f"FROM bugs WHERE {scope}) WHERE rank=1",
                ids,
            )
        )
    return BugPage(
        bugs=items,
        total=total,
        available=available,
        reporters=reporters,
        next_cursor=next_cursor,
    )


def _runs(
    conn: sqlite3.Connection,
    scope: str,
    ids: list[str],
    *,
    before: int | None = None,
    limit: int | None = None,
) -> list[Run]:
    sql = (
        "SELECT r.*, b.platform, a.run_id IS NOT NULL AND a.removed_at='' AS apk, "
        "i.run_id IS NOT NULL AND i.removed_at='' AS ipa "
        "FROM runs r LEFT JOIN build_runs b ON b.run_id=r.id "
        "LEFT JOIN apks a ON a.run_id=r.id "
        "LEFT JOIN ipas i ON i.run_id=r.id "
        f"WHERE {scope}"
    )
    params: list[str | int] = list(ids)
    if before is not None:
        sql += " AND r.id<?"
        params.append(before)
    sql += " ORDER BY r.id DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [db.run_view(row) for row in conn.execute(sql, params)]


def history(ctx: Context) -> list[Run]:
    return _runs(ctx.conn, *_scope(ctx, None))


def runs(
    ctx: Context, *, project_id: str | None, before: int | None, limit: int
) -> RunPage:
    scope, ids = _scope(ctx, project_id)
    total, running = ctx.conn.execute(
        f"SELECT count(*), count(*) FILTER (WHERE result='running') FROM runs WHERE {scope}",
        ids,
    ).fetchone()
    rows = _runs(ctx.conn, scope, ids, before=before, limit=limit + 1)
    items = rows[:limit]
    # Rows are newest first. Waiting runs still need their retry status.
    manual = {}
    for run in items:
        if run.stage == "merge" and run.result == "manual" and run.number is not None:
            manual.setdefault((run.project_id, run.number), run)
    hints = _merge_hints(ctx.conn, {key: run.id for key, run in manual.items()})
    for key, hint in hints.items():
        if hint == "manually_merged":
            manual[key].merge_hint = hint
    return RunPage(
        runs=items,
        total=total,
        running_count=running,
        next_before=rows[limit - 1].id if len(rows) > limit else None,
    )
