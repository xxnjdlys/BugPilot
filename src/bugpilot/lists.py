"""问题与运行列表。游标只定位排序边界，权限与统计每次均在当前读事务内重算。"""

from __future__ import annotations

import base64
import sqlite3
from typing import TYPE_CHECKING, Annotated

from fastapi import HTTPException
from pydantic import Field, TypeAdapter

from . import db
from .models import BugListItem, BugPage, Run, RunPage, StatusFilter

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


def bugs(
    ctx: Context,
    *,
    project_id: str | None,
    status: StatusFilter,
    limit: int,
    cursor: str,
    priority: int | None = None,
    reporter_id: int | None = None,
    q: str = "",
    include_reporters: bool = True,
) -> BugPage:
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
    # 先分页，再按项目和问题取最新合入。只在取到最新记录后筛结果，避免旧异常重现。
    order = "ORDER BY b.updated_at DESC, b.number DESC, b.project_id"
    rows = ctx.conn.execute(
        f"""
        WITH page AS (
            SELECT b.* FROM {source} WHERE {where} {order} LIMIT ?
        ), latest_merge AS (
            SELECT project_id, number, max(id) AS run_id FROM runs
            WHERE stage='merge' AND (project_id, number) IN (
                SELECT project_id, number FROM page WHERE status='closed'
            )
            AND NOT EXISTS (
                SELECT 1 FROM merge_repairs c WHERE c.project_id=runs.project_id
                AND c.number=runs.number AND c.merge_id IS NOT runs.id
            )
            GROUP BY project_id, number
        )
        SELECT b.*, r.result AS merge_hint FROM page b
        LEFT JOIN latest_merge USING (project_id, number)
        LEFT JOIN runs r ON r.id=latest_merge.run_id AND r.result IN ('manual','waiting')
        {order}
        """,
        [*params, limit + 1],
    ).fetchall()
    items = [BugListItem.model_validate(dict(row)) for row in rows[:limit]]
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
    return RunPage(
        runs=rows[:limit],
        total=total,
        running_count=running,
        next_before=rows[limit - 1].id if len(rows) > limit else None,
    )
