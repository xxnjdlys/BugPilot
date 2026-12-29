import asyncio
import base64
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlparse

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageOps, UnidentifiedImageError
from starlette.concurrency import run_in_threadpool

from . import (
    __version__,
    agents,
    cert,
    db,
    detect,
    notify,
    preview,
    projects,
    repair,
    runlog,
    schedule,
    security,
    worker,
)
from .models import (
    AgentPluginInfo,
    AgentSettings,
    AgentUpdate,
    ApkUpload,
    Bug,
    BuildPreview,
    Cloudflare,
    Comment,
    Detail,
    Event,
    Invite,
    InviteResult,
    InstallLink,
    InstallLinkRequest,
    IpaOtaLink,
    IpaUpload,
    LanCertInfo,
    Login,
    MainBranch,
    ManualRun,
    MemberNotifyUpdate,
    MeWecomStatus,
    NotifyStatus,
    NotifyTestRequest,
    NotifyTestResult,
    NotifyUpdate,
    Preview,
    ProfileUpdate,
    Project,
    ProjectPreview,
    ProjectPreviewAction,
    Repo,
    Run,
    ScanSchedule,
    Settings,
    Submission,
    TeamGrants,
    TeamInvite,
    TeamMember,
    Transition,
    User,
    WecomBindPoll,
    WecomBindResult,
    WecomBindStart,
    WecomBindVerify,
    WecomSession,
    WecomUser,
)
from .previews import android, install_page, ios, static, wechat
from .previews.shared import PreviewError

router = APIRouter(prefix="/api")


class Context:
    def __init__(
        self,
        conn: sqlite3.Connection,
        request: Request,
        *,
        user_row: sqlite3.Row | None = None,
    ):
        self.conn = conn
        row = user_row if user_row is not None else security.authenticate(conn, request)
        self.user = User.model_validate(dict(row))
        self.external = request.app.state.external

    def require_admin(self) -> None:
        if not self.user.admin:
            raise HTTPException(403, "仅管理员可操作")

    def visible(self, pid: str | None = None) -> list[sqlite3.Row]:
        return self.conn.execute(
            "SELECT p.* FROM projects p WHERE (? IS NULL OR p.id=?) AND (?=0 OR access='both') "
            "AND (?=1 OR EXISTS (SELECT 1 FROM members m WHERE m.project_id=p.id AND m.user_id=?)) "
            "ORDER BY p.id",
            (pid, pid, self.external, self.user.admin, self.user.id),
        ).fetchall()

    def require(self, pid: str) -> sqlite3.Row:
        rows = self.visible(pid)
        if not rows:
            raise HTTPException(404, "项目不存在或未获邀请")
        return rows[0]

    def bug(self, pid: str, number: int) -> Bug:
        self.require(pid)
        row = self.conn.execute(
            "SELECT * FROM bugs WHERE project_id=? AND number=?", (pid, number)
        ).fetchone()
        if not row:
            raise HTTPException(404, "找不到这条 Bug")
        return Bug.model_validate(dict(row))

    def event(
        self, pid: str, number: int, kind: str, text: str, aid: int | None = None
    ) -> None:
        db.event(self.conn, pid, number, kind, self.user.name, text, aid)


def context(request: Request) -> Iterator[Context]:
    with db.connect(write=request.method != "GET") as conn:
        yield Context(conn, request)


def read_context(request: Request) -> Iterator[Context]:
    with db.connect(write=False) as conn:
        yield Context(conn, request)


Ctx = Annotated[Context, Depends(context, scope="function")]
ReadCtx = Annotated[Context, Depends(read_context, scope="function")]


@router.post("/login")
def login(data: Login, request: Request, response: Response) -> User:
    token = secrets.token_urlsafe(32)
    entry = "external" if request.app.state.external else "lan"
    lifetime = 14 * 86400
    with db.connect(write=True) as conn:
        row = conn.execute(
            "SELECT * FROM users u WHERE code_hash=? AND (admin=1 OR EXISTS ("
            "SELECT 1 FROM members m JOIN projects p ON p.id=m.project_id "
            "WHERE m.user_id=u.id AND (?='lan' OR p.access='both')))",
            (db.digest(data.code), entry),
        ).fetchone()
        if not row:
            raise HTTPException(401, "邀请码无效或不适用于当前入口")
        user = User.model_validate(dict(row)).model_copy(
            update={
                "preview": bool(os.getenv("BUGPILOT_PREVIEW_ID")),
                "entry": entry,
            }
        )
        security.require_identity(request, user.email, user.admin)
        conn.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
        conn.execute(
            "INSERT INTO sessions VALUES(?,?,?,?)",
            (db.digest(token), user.id, entry, int(time.time()) + lifetime),
        )
    cookie_domain = security.session_cookie_domain(request)
    response.set_cookie(
        security.session_cookie(),
        token,
        max_age=lifetime,
        httponly=True,
        samesite="lax",
        secure=entry == "external"
        or request.url.hostname not in {"localhost", "127.0.0.1", "::1"},
        domain=cookie_domain,
    )
    return user


@router.post("/logout")
def logout(request: Request, response: Response) -> None:
    name = security.session_cookie()
    with db.connect(write=True) as conn:
        conn.execute(
            "DELETE FROM sessions WHERE key=?",
            (db.digest(request.cookies.get(name, "")),),
        )
    response.delete_cookie(name)
    cookie_domain = security.session_cookie_domain(request)
    if cookie_domain:
        response.delete_cookie(name, domain=cookie_domain)


def _is_loopback_request(request: Request) -> bool:
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}
    if (
        request.url.hostname not in loopback_hosts
        or not request.client
        or request.client.host not in {"127.0.0.1", "::1"}
    ):
        return False
    forwarded_for = request.headers.get("x-forwarded-for", "")
    if forwarded_for:
        hops = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        if not hops or any(hop not in {"127.0.0.1", "::1"} for hop in hops):
            return False
    forwarded_host = request.headers.get("x-forwarded-host", "").strip()
    if forwarded_host:
        host_only = forwarded_host.split(",", 1)[0].strip()
        if host_only.startswith("["):
            host_only = host_only[1:].partition("]")[0]
        else:
            host_only = host_only.partition(":")[0]
        if host_only.lower() not in loopback_hosts:
            return False
    return True


@router.get(
    "/me",
    responses={
        200: {
            "headers": {
                "X-BugPilot-First-Run": {
                    "description": "仅本机首次创建管理员时返回",
                    "schema": {"type": "string"},
                }
            }
        }
    },
)
def me(request: Request, response: Response) -> User | None:
    if (
        not request.app.state.external
        and not request.app.state.preview_id
        and _is_loopback_request(request)
        and not db.has_admin()
    ):
        response.headers["X-BugPilot-First-Run"] = "1"
        return None
    if not request.cookies.get(security.session_cookie()):
        return None
    with db.connect() as conn:
        user = Context(conn, request).user
        return user.model_copy(
            update={
                "preview": bool(os.getenv("BUGPILOT_PREVIEW_ID")),
                "entry": "external" if request.app.state.external else "lan",
            }
        )


@router.patch("/me")
def update_me(data: ProfileUpdate, request: Request, ctx: Ctx) -> User:
    if any(not ch.isprintable() for ch in data.name):
        raise HTTPException(422, "别名不能包含控制字符")
    ctx.conn.execute("UPDATE users SET name=? WHERE id=?", (data.name, ctx.user.id))
    return ctx.user.model_copy(
        update={
            "name": data.name,
            "preview": bool(os.getenv("BUGPILOT_PREVIEW_ID")),
            "entry": "external" if request.app.state.external else "lan",
        }
    )


@router.get("/projects")
def list_projects(ctx: Ctx) -> list[Project]:
    return [db.project(ctx.conn, r, admin=ctx.user.admin) for r in ctx.visible()]


@router.get("/projects/{pid}")
def get_project(pid: str, ctx: Ctx) -> Project:
    return db.project(ctx.conn, ctx.require(pid), admin=ctx.user.admin)


@router.get("/projects/{pid}/branches")
def project_branches(pid: str, ctx: Ctx) -> MainBranch:
    ctx.require_admin()
    try:
        names = detect.branches(Path(ctx.require(pid)["root"]))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return MainBranch(branches=names, default=detect.default_branch(names))


@router.get("/agents")
def agent_settings(ctx: Ctx, refresh: int = 0) -> AgentSettings:
    ctx.require_admin()
    try:
        return agents.settings(ctx.conn, refresh=bool(refresh))
    except agents.Unavailable as exc:
        raise HTTPException(409, str(exc)) from exc


@router.patch("/agents")
def update_agents(data: AgentUpdate, ctx: Ctx) -> AgentSettings:
    ctx.require_admin()
    try:
        return agents.settings(ctx.conn, data)
    except ValueError as exc:
        raise HTTPException(422, "请选择有效的 Agent 组合和扫描间隔") from exc
    except agents.Unavailable as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/scan-schedule")
def scan_schedule(ctx: Ctx) -> ScanSchedule:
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


@router.get("/notify/status")
def notify_status(ctx: Ctx) -> NotifyStatus:
    ctx.require_admin()
    return notify.status(ctx.conn, probe=True)


@router.patch("/notify")
def update_notify(data: NotifyUpdate, ctx: Ctx) -> NotifyStatus:
    ctx.require_admin()
    if data.enabled is not None:
        notify.set_enabled(ctx.conn, data.enabled)
    if data.mail_enabled is not None:
        notify.set_mail_enabled(ctx.conn, data.mail_enabled)
    if data.admin_wecom_userid is not None or data.admin_wecom_name is not None:
        row = ctx.conn.execute(
            "SELECT u.id, coalesce(w.wecom_userid,'') AS wecom_userid, "
            "coalesce(w.wecom_name,'') AS wecom_name "
            "FROM users u LEFT JOIN user_wecom w ON w.user_id=u.id "
            "WHERE u.admin=1 ORDER BY u.id LIMIT 1"
        ).fetchone()
        if row:
            uid = (
                data.admin_wecom_userid
                if data.admin_wecom_userid is not None
                else row["wecom_userid"]
            )
            name = (
                ""
                if not uid
                else (
                    data.admin_wecom_name
                    if data.admin_wecom_name is not None
                    else row["wecom_name"]
                )
            )
            ctx.conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
                (row["id"], uid, name),
            )
    return notify.status(ctx.conn, probe=False)


@router.get("/notify/wecom/users")
def search_wecom_users(q: str, ctx: Ctx) -> list[WecomUser]:
    ctx.require_admin()
    try:
        return notify.search_users(q)
    except notify.NotifyError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/notify/wecom/sessions")
def wecom_sessions(ctx: Ctx) -> list[WecomSession]:
    ctx.require_admin()
    try:
        return notify.list_sessions()
    except notify.NotifyError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.post("/notify/wecom/test")
def test_wecom_notify(data: NotifyTestRequest, ctx: ReadCtx) -> NotifyTestResult:
    ctx.require_admin()
    try:
        detail = notify.send_test(data.chat_id, data.label)
        return NotifyTestResult(ok=True, detail=detail)
    except notify.NotifyError as exc:
        return NotifyTestResult(ok=False, detail=str(exc))


@router.post("/notify/mail/test")
def test_mail_notify(ctx: ReadCtx) -> NotifyTestResult:
    ctx.require_admin()
    try:
        return NotifyTestResult(ok=True, detail=notify.send_mail_test(ctx.conn))
    except notify.NotifyError as exc:
        return NotifyTestResult(ok=False, detail=str(exc))


@router.put("/notify/bot-qr")
async def upload_bot_qr(file: UploadFile, ctx: Ctx) -> NotifyStatus:
    ctx.require_admin()
    raw = await file.read(notify._BOT_QR_MAX_BYTES + 1)
    try:
        notify.save_bot_qr(raw)
    except notify.NotifyError as exc:
        raise HTTPException(400, str(exc)) from exc
    return notify.status(ctx.conn, probe=False)


@router.delete("/notify/bot-qr")
def remove_bot_qr(ctx: Ctx) -> NotifyStatus:
    ctx.require_admin()
    notify.delete_bot_qr()
    return notify.status(ctx.conn, probe=False)


@router.get("/me/wecom")
def me_wecom(ctx: Ctx) -> MeWecomStatus:
    return notify.me_status(ctx.conn, ctx.user.id)


@router.get("/me/wecom/bot-qr", response_class=FileResponse)
def me_bot_qr(ctx: Ctx) -> FileResponse:
    _ = ctx.user
    path = notify.bot_qr_path()
    if not path:
        raise HTTPException(404, "管理员尚未上传企业微信机器人二维码")
    return FileResponse(
        path,
        media_type="image/png",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/me/wecom/bind/start")
def start_me_wecom_bind(ctx: ReadCtx) -> WecomBindStart:
    try:
        return notify.start_bind(ctx.user.id)
    except notify.NotifyError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/me/wecom/bind/{bind_id}/poll")
def poll_me_wecom_bind(bind_id: str, ctx: ReadCtx) -> WecomBindPoll:
    try:
        return notify.poll_bind(bind_id, ctx.user.id, ctx.user.name)
    except notify.NotifyError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/me/wecom/bind/{bind_id}/verify")
def verify_me_wecom_bind(
    bind_id: str, data: WecomBindVerify, ctx: ReadCtx
) -> WecomBindResult:
    try:
        return notify.verify_bind(bind_id, ctx.user.id, ctx.user.name, data.code)
    except notify.NotifyError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/me/wecom/test")
def test_me_wecom(ctx: ReadCtx) -> NotifyTestResult:
    try:
        detail = notify.send_self_test(ctx.conn, ctx.user.id, ctx.user.name)
        return NotifyTestResult(ok=True, detail=detail)
    except notify.NotifyError as exc:
        return NotifyTestResult(ok=False, detail=str(exc))


@router.delete("/me/wecom")
def unbind_me_wecom(ctx: Ctx) -> MeWecomStatus:
    notify.clear_user_wecom(ctx.conn, ctx.user.id)
    return notify.me_status(ctx.conn, ctx.user.id)


@router.get("/repos")
def repos(ctx: Ctx) -> list[Repo]:
    ctx.require_admin()
    known = {r["path"]: r for row in ctx.visible() for r in json.loads(row["repos"])}
    return [Repo.model_validate(r) for r in known.values()]


@router.patch("/projects/{pid}")
def update_project(
    pid: str, data: Settings, ctx: Ctx, background_tasks: BackgroundTasks
) -> Project:
    ctx.require_admin()
    row = ctx.require(pid)
    try:
        if data.access is not None:
            projects.check_access(ctx.conn, data.access)
        payload = row["repos"]
        merge = row["auto_merge"]
        branch = row["main_branch"] if data.main_branch is None else data.main_branch
        access = data.access or row["access"]
        if data.repo_paths is not None or data.main_branch is not None:
            projects.ensure_idle(ctx.conn, pid)
        if (
            data.repo_paths is not None
            or data.main_branch is not None
            or data.auto_merge is not None
            or data.wechat_enabled
            or data.android_enabled
            or data.ios_enabled
            or data.static_preview_enabled
        ):
            current = json.loads(payload)
            if data.repo_paths is not None:
                known = {r.path: r.model_dump() for r in repos(ctx)}
                known.update({r["path"]: r for r in current})
                if (
                    row["root"] not in data.repo_paths
                    or not set(data.repo_paths) <= known.keys()
                ):
                    raise ValueError("必须保留主仓库，只能关联已登记的仓库")
                current = [
                    known[row["root"]],
                    *(known[p] for p in data.repo_paths if p != row["root"]),
                ]
            payload, merge = projects.repository_settings(
                ctx.conn,
                pid,
                row,
                current,
                branch,
                data.auto_merge,
                access,
                model_paths=set(data.model_data_paths or []),
                shared_repos={
                    p: sorted(ids) for p, ids in (data.shared_repos or {}).items()
                },
                reset_branch=data.main_branch is not None
                or data.repo_paths is not None,
                enabling_preview=bool(
                    data.wechat_enabled
                    or data.android_enabled
                    or data.ios_enabled
                    or data.static_preview_enabled
                ),
                disabling_wechat=data.wechat_enabled is False,
                disabling_android=data.android_enabled is False,
                disabling_ios=data.ios_enabled is False,
                disabling_static=data.static_preview_enabled is False,
            )
        else:
            projects.check_sharing(ctx.conn, pid, access, payload)
        enabled = data.enabled if data.enabled is not None else row["enabled"]
        if data.enabled and (
            row["fault"] or any(r["blockers"] for r in json.loads(payload))
        ):
            raise ValueError(
                "存在预检阻塞项，自动修复暂不能启用；处理阻塞项后运行 bugpilot resume"
            )
        if data.wechat_enabled is False:
            wechat.set_enabled(ctx.conn, pid, False, ctx.user.name)
        if data.android_enabled is False:
            android.set_enabled(ctx.conn, pid, False, ctx.user.name)
        if data.ios_enabled is False:
            ios.set_enabled(ctx.conn, pid, False, ctx.user.name)
        if data.static_preview_enabled is False:
            static.set_enabled(ctx.conn, pid, False, ctx.user.name)
        pn = ctx.conn.execute(
            "SELECT wecom_chatid, wecom_chat_name, notify_events FROM project_notify WHERE project_id=?",
            (pid,),
        ).fetchone()
        notify_events_json = pn["notify_events"] if pn else ""
        if data.notify_events is not None:
            validated = notify.validate_events(data.notify_events)
            notify_events_json = json.dumps(validated, ensure_ascii=False)
        wecom_chatid = (
            (pn["wecom_chatid"] if pn else "")
            if data.wecom_chatid is None
            else data.wecom_chatid
        )
        wecom_chat_name = (
            ""
            if not wecom_chatid
            else (
                (pn["wecom_chat_name"] if pn else "")
                if data.wecom_chat_name is None
                else data.wecom_chat_name
            )
        )
        if data.name is not None:
            raw_name = data.name.strip()
            if not raw_name:
                title = Path(row["root"]).name
            else:
                if len(raw_name) > 100 or not raw_name.isprintable():
                    raise ValueError("项目名称须为 1 至 100 个可打印字符")
                title = raw_name
        else:
            title = row["name"]
        ctx.conn.execute(
            "UPDATE projects SET name=?, access=?, enabled=?, repos=?, auto_merge=?, main_branch=? "
            "WHERE id=?",
            (
                title,
                data.access or row["access"],
                enabled,
                payload,
                merge,
                branch,
                pid,
            ),
        )
        if data.repo_paths is not None:
            projects.prune_repo_guides(ctx.conn, pid, json.loads(payload))
        # 微信与 Android 预览的开启在仓库列表更新后执行（同事务内，失败自动回滚）。
        if data.wechat_enabled is True:
            wechat.set_enabled(ctx.conn, pid, True, ctx.user.name)
        if data.wechat_auto_preview is not None:
            wechat.set_auto_preview(
                ctx.conn, pid, data.wechat_auto_preview, ctx.user.name
            )
        if data.android_enabled is True:
            android.set_enabled(ctx.conn, pid, True, ctx.user.name)
        if data.android_auto_build is not None:
            android.set_auto_build(
                ctx.conn, pid, data.android_auto_build, ctx.user.name
            )
        if data.ios_enabled is True:
            ios.set_enabled(ctx.conn, pid, True, ctx.user.name)
        if data.ios_auto_build is not None:
            ios.set_auto_build(ctx.conn, pid, data.ios_auto_build, ctx.user.name)
        if data.static_preview_enabled is True:
            static.set_enabled(ctx.conn, pid, True, ctx.user.name)
        if data.static_preview_auto_preview is not None:
            static.set_auto_preview(
                ctx.conn, pid, data.static_preview_auto_preview, ctx.user.name
            )
    except (ValueError, PreviewError) as exc:
        raise HTTPException(409, str(exc)) from exc
    if (
        data.wecom_chatid is not None
        or data.wecom_chat_name is not None
        or data.notify_events is not None
    ):
        ctx.conn.execute(
            "INSERT OR REPLACE INTO project_notify(project_id, wecom_chatid, wecom_chat_name, notify_events) "
            "VALUES(?,?,?,?)",
            (pid, wecom_chatid, wecom_chat_name, notify_events_json),
        )
    if wechat._work():
        background_tasks.add_task(wechat.wake)
    return db.project(ctx.conn, projects.find(ctx.conn, pid))


@router.delete("/projects/{pid}")
def remove_project(pid: str, request: Request) -> None:
    with db.connect(write=True) as conn:
        ctx = Context(conn, request)
        ctx.require_admin()
        ctx.require(pid)
        try:
            files = projects.remove(conn, pid)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    # Unlink only after the commit, so a failed request leaves the project intact.
    projects.cleanup_removed_files(pid, files)


@router.post("/projects/{pid}/run", status_code=202)
def request_run(pid: str, background_tasks: BackgroundTasks, ctx: Ctx) -> ManualRun:
    ctx.require_admin()
    project = db.project(ctx.conn, ctx.require(pid), admin=True)
    if project.blockers:
        raise HTTPException(
            409, "存在预检阻塞项，暂不能手动运行：" + "；".join(project.blockers)
        )
    if not project.enabled:
        raise HTTPException(409, "自动修复已暂停，请先在项目设置启用自动修复")
    queued = ctx.conn.execute(
        "SELECT 1 FROM run_requests WHERE project_id=?", (pid,)
    ).fetchone()
    if not queued and not project.counts.get("pending"):
        raise HTTPException(409, "没有待处理的 Bug，无需运行")
    # The request survives a failed wake-up: scheduled workers also drain it.
    if worker.queue_request(ctx.conn, pid):
        background_tasks.add_task(worker.wake_requests)
    return ManualRun(queued=True)


@router.get("/projects/{pid}/members")
def members(pid: str, ctx: Ctx) -> list[User]:
    ctx.require_admin()
    ctx.require(pid)
    rows = ctx.conn.execute(
        "SELECT u.*, coalesce(w.wecom_userid,'') AS wecom_userid, "
        "coalesce(w.wecom_name,'') AS wecom_name "
        "FROM users u JOIN members m ON m.user_id=u.id "
        "LEFT JOIN user_wecom w ON w.user_id=u.id WHERE m.project_id=?",
        (pid,),
    )
    return [User.model_validate(dict(r)) for r in rows]


def _identity(conn: sqlite3.Connection, data: Invite) -> tuple[int, str]:
    """同一位成员在多个项目里共用一份身份和邀请码：按邮箱复用，查不到才新建。"""
    email = data.email.casefold()
    saved = conn.execute(
        "SELECT id, code FROM users WHERE admin=0 AND email=? AND email!=''", (email,)
    ).fetchone()
    if saved:
        return saved["id"], saved["code"]
    code = secrets.token_urlsafe(20)
    return (
        conn.execute(
            "INSERT INTO users(name,email,code_hash,code) VALUES(?,?,?,?)",
            (data.name, email, db.digest(code), code),
        ).lastrowid,
        code,
    )


def _allow_member(config: Cloudflare, email: str) -> str:
    """把成员邮箱加入外网白名单，返回 synced / failed。"""
    from . import site

    try:
        site.allow_member(config, email)
    except RuntimeError:
        return "failed"
    return "synced"


@router.post("/projects/{pid}/members", response_model_exclude_none=True)
def invite(pid: str, data: Invite, request: Request) -> InviteResult:
    email = data.email.casefold()
    with db.connect(write=True) as conn:
        ctx = Context(conn, request)
        ctx.require_admin()
        project = ctx.require(pid)
        uid, code = _identity(conn, data)
        result = InviteResult(code=code)
        if data.wecom_userid:
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
                (uid, data.wecom_userid, data.wecom_name),
            )
        conn.execute("INSERT OR IGNORE INTO members VALUES(?,?)", (pid, uid))
        if project["access"] != "both" or not email:
            return result
        config = db.cloud(conn)
        if not config or config.hostname != db.setting(conn, "site_host"):
            result.access_sync = "manual"
            return result

    # The invite must survive a provider outage. Release the SQLite lock before HTTP.
    result.access_sync = _allow_member(config, email)
    return result


@router.patch("/projects/{pid}/members/{uid}")
def update_member_notify(
    pid: str, uid: int, data: MemberNotifyUpdate, ctx: Ctx
) -> User:
    ctx.require_admin()
    ctx.require(pid)
    exists = ctx.conn.execute(
        "SELECT 1 FROM members WHERE project_id=? AND user_id=?", (pid, uid)
    ).fetchone()
    if not exists:
        raise HTTPException(404, "成员不存在")
    name = data.wecom_name if data.wecom_userid else ""
    ctx.conn.execute(
        "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
        (uid, data.wecom_userid, name),
    )
    row = ctx.conn.execute(
        "SELECT u.*, coalesce(w.wecom_userid,'') AS wecom_userid, "
        "coalesce(w.wecom_name,'') AS wecom_name "
        "FROM users u LEFT JOIN user_wecom w ON w.user_id=u.id WHERE u.id=?",
        (uid,),
    ).fetchone()
    return User.model_validate(dict(row))


@router.delete("/projects/{pid}/members/{uid}")
def revoke(pid: str, uid: int, ctx: Ctx) -> None:
    ctx.require_admin()
    ctx.require(pid)
    if not ctx.conn.execute(
        "DELETE FROM members WHERE project_id=? AND user_id=?", (pid, uid)
    ).rowcount:
        raise HTTPException(404, "成员不存在")
    ctx.conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))


def _rotate_code(conn: sqlite3.Connection, uid: int) -> str:
    code = secrets.token_urlsafe(20)
    conn.execute(
        "UPDATE users SET code_hash=?, code=? WHERE id=?", (db.digest(code), code, uid)
    )
    conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    return code


@router.post("/projects/{pid}/members/{uid}/code")
def reset_code(pid: str, uid: int, ctx: Ctx) -> dict[str, str]:
    ctx.require_admin()
    ctx.require(pid)
    if not ctx.conn.execute(
        "SELECT 1 FROM members WHERE project_id=? AND user_id=?", (pid, uid)
    ).fetchone():
        raise HTTPException(404, "成员不存在")
    return {"code": _rotate_code(ctx.conn, uid)}


@router.get("/projects/{pid}/members/{uid}/code")
def show_code(pid: str, uid: int, ctx: Ctx) -> dict[str, str]:
    """管理员查看成员当前邀请码；旧数据无明文，返回空串提示重置。"""
    ctx.require_admin()
    ctx.require(pid)
    row = ctx.conn.execute(
        "SELECT u.code FROM users u WHERE u.id=? AND EXISTS ("
        "SELECT 1 FROM members WHERE project_id=? AND user_id=?)",
        (uid, pid, uid),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "成员不存在")
    return {"code": row["code"]}


def _member_row(conn: sqlite3.Connection, uid: int) -> sqlite3.Row:
    """仍在团队里（保有一项授权）的成员；与名单口径一致，被移除的身份视为不存在。"""
    row = conn.execute(
        "SELECT u.*, coalesce(w.wecom_userid,'') AS wecom_userid, "
        "coalesce(w.wecom_name,'') AS wecom_name "
        "FROM users u JOIN members m ON m.user_id=u.id "
        "LEFT JOIN user_wecom w ON w.user_id=u.id "
        "WHERE u.id=? AND u.admin=0 LIMIT 1",
        (uid,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "成员不存在")
    return row


def _grants(conn: sqlite3.Connection, uid: int) -> list[str]:
    return [
        row[0]
        for row in conn.execute(
            "SELECT project_id FROM members WHERE user_id=? ORDER BY project_id", (uid,)
        )
    ]


def _projects(conn: sqlite3.Connection, pids: list[str]) -> list[sqlite3.Row]:
    pids = sorted(set(pids))
    if not pids:
        return []
    rows = conn.execute(
        f"SELECT id, access FROM projects WHERE id IN ({','.join('?' * len(pids))})",
        pids,
    ).fetchall()
    if len(rows) != len(pids):
        raise HTTPException(404, "项目不存在")
    return rows


@router.get("/team/members")
def team_members(ctx: Ctx) -> list[TeamMember]:
    """团队名单只列仍保有项目授权的成员；被移除的身份再次受邀时沿用。"""
    ctx.require_admin()
    grants: dict[int, list[str]] = {}
    for pid, uid in ctx.conn.execute(
        "SELECT project_id, user_id FROM members ORDER BY project_id"
    ):
        grants.setdefault(uid, []).append(pid)
    rows = ctx.conn.execute(
        "SELECT DISTINCT u.*, coalesce(w.wecom_userid,'') AS wecom_userid, "
        "coalesce(w.wecom_name,'') AS wecom_name "
        "FROM users u JOIN members m ON m.user_id=u.id "
        "LEFT JOIN user_wecom w ON w.user_id=u.id WHERE u.admin=0 ORDER BY u.id"
    )
    return [TeamMember(**dict(row), projects=grants[row["id"]]) for row in rows]


@router.post("/team/members", response_model_exclude_none=True)
def team_invite(data: TeamInvite, request: Request) -> InviteResult:
    email = data.email.casefold()
    with db.connect(write=True) as conn:
        ctx = Context(conn, request)
        ctx.require_admin()
        selected = _projects(conn, data.projects)
        saved = conn.execute(
            "SELECT id FROM users WHERE admin=0 AND email=? AND email!=''", (email,)
        ).fetchone()
        if (
            saved
            and conn.execute(
                "SELECT 1 FROM members WHERE user_id=?", (saved["id"],)
            ).fetchone()
        ):
            raise HTTPException(409, "该邮箱已是团队成员，请用「添加授权」分配项目")
        code = secrets.token_urlsafe(20)
        if saved:
            # 被移除的成员再次受邀：沿用原身份，历史提报仍记在同一个人名下。
            uid = saved["id"]
            conn.execute(
                "UPDATE users SET name=?, code_hash=?, code=? WHERE id=?",
                (data.name, db.digest(code), code, uid),
            )
        else:
            uid = conn.execute(
                "INSERT INTO users(name,email,code_hash,code) VALUES(?,?,?,?)",
                (data.name, email, db.digest(code), code),
            ).lastrowid
        conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        conn.executemany(
            "INSERT INTO members VALUES(?,?)", [(row["id"], uid) for row in selected]
        )
        result = InviteResult(code=code)
        if not email or not any(row["access"] == "both" for row in selected):
            return result
        config = db.cloud(conn)
        if not config or config.hostname != db.setting(conn, "site_host"):
            result.access_sync = "manual"
            return result

    # The invite must survive a provider outage. Release the SQLite lock before HTTP.
    result.access_sync = _allow_member(config, email)
    return result


@router.put("/team/members/{uid}/projects")
def team_grants(uid: int, data: TeamGrants, ctx: Ctx) -> TeamMember:
    ctx.require_admin()
    selected = _projects(ctx.conn, data.projects)
    row = _member_row(ctx.conn, uid)
    before = set(_grants(ctx.conn, uid))
    after = {project["id"] for project in selected}
    if before != after:
        ctx.conn.execute("DELETE FROM members WHERE user_id=?", (uid,))
        ctx.conn.executemany(
            "INSERT INTO members VALUES(?,?)", [(pid, uid) for pid in sorted(after)]
        )
        # 收回授权后旧会话立即失效，侧边栏与接口的可见范围一起收口。
        if before - after:
            ctx.conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    return TeamMember(**dict(row), projects=sorted(after))


@router.delete("/team/members/{uid}")
def team_remove(uid: int, ctx: Ctx) -> None:
    ctx.require_admin()
    _member_row(ctx.conn, uid)
    ctx.conn.execute("DELETE FROM members WHERE user_id=?", (uid,))
    ctx.conn.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    # 历史记录引用的身份保留，与移除项目时的处理一致。
    if not ctx.conn.execute(
        "SELECT 1 FROM bugs WHERE reporter_id=?", (uid,)
    ).fetchone():
        ctx.conn.execute("DELETE FROM users WHERE id=?", (uid,))


@router.post("/team/members/{uid}/code")
def team_reset_code(uid: int, ctx: Ctx) -> dict[str, str]:
    ctx.require_admin()
    _member_row(ctx.conn, uid)
    return {"code": _rotate_code(ctx.conn, uid)}


@router.get("/team/members/{uid}/code")
def team_show_code(uid: int, ctx: Ctx) -> dict[str, str]:
    ctx.require_admin()
    return {"code": _member_row(ctx.conn, uid)["code"]}


@router.get("/projects/{pid}/bugs")
def list_bugs(pid: str, ctx: Ctx) -> list[Bug]:
    ctx.require(pid)
    rows = ctx.conn.execute(
        "SELECT * FROM bugs WHERE project_id=? ORDER BY updated_at DESC, number DESC",
        (pid,),
    )
    return [Bug.model_validate(dict(r)) for r in rows]


@router.post("/projects/{pid}/bugs")
def submit(
    pid: str,
    data: Submission,
    ctx: Ctx,
    background_tasks: BackgroundTasks,
    uploading: bool = False,
) -> Bug:
    ctx.require(pid)
    number = ctx.conn.execute(
        "SELECT coalesce(max(number),0)+1 FROM bugs WHERE project_id=?", (pid,)
    ).fetchone()[0]
    stamp = db.now()
    ctx.conn.execute(
        "INSERT INTO bugs(project_id,number,reporter_id,reporter,created_at,updated_at,description,priority,module,"
        "device,version,steps,expected) VALUES(:pid,:number,:uid,:name,:stamp,:stamp,:description,:priority,:module,"
        ":device,:version,:steps,:expected)",
        {
            **data.model_dump(),
            "pid": pid,
            "number": number,
            "uid": ctx.user.id,
            "name": ctx.user.name,
            "stamp": stamp,
        },
    )
    ctx.event(pid, number, "created", "提交了 Bug")
    if uploading:
        ctx.conn.execute(
            "UPDATE bugs SET status='more' WHERE project_id=? AND number=?",
            (pid, number),
        )
        ctx.event(pid, number, "more", "等待上传截图；上传完成后加入修复队列")
    elif notify.enqueue(ctx.conn, "bug.created", pid, number, actor_id=ctx.user.id):
        background_tasks.add_task(notify.wake)
    return ctx.bug(pid, number)


@router.get("/projects/{pid}/bugs/{number}")
def detail(pid: str, number: int, ctx: Ctx) -> Detail:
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
    return Detail(
        bug=bug,
        events=[Event.model_validate(dict(r)) for r in events],
        runs=[db.run_view(r) for r in runs],
        preview=preview.view(ctx.conn, pid, number, ctx.user.id, admin=ctx.user.admin),
    )


@router.post("/projects/{pid}/bugs/{number}/comments")
def comment(pid: str, number: int, data: Comment, ctx: Ctx) -> None:
    ctx.bug(pid, number)
    ctx.event(pid, number, "comment", data.text)


# Web previews run while starting or ready; platform previews from queued until stopped.
WEB_ACTIVE = {"starting", "ready"}
PLATFORM_ACTIVE = {"queued", "building", "uploading", "ready"}
PLATFORM_NAMES = {"wechat": "微信", "android": "Android", "ios": "iOS"}


def _platform(data: Transition, current: Preview, action: str) -> BuildPreview | None:
    """The build platform a preview action applies to; None means the single Web/static
    slot. An enabled Web/static slot keeps legacy unqualified actions; otherwise a
    project with one registered platform needs no choice, and a QR refresh is WeChat's."""
    chosen = data.platform
    if (
        chosen is None
        and current.enabled
        and action in {"start_preview", "stop_preview"}
    ):
        return None
    if chosen is None and action == "refresh_qr":
        chosen = "wechat"
    elif (
        chosen is None
        and len(current.platforms) > 1
        and action in {"start_preview", "stop_preview"}
    ):
        raise HTTPException(422, "项目登记了多个端，请指定要操作的端")
    elif chosen is None and len(current.platforms) == 1:
        chosen = current.platforms[0].platform
    if chosen is None:
        return None
    entry = next((item for item in current.platforms if item.platform == chosen), None)
    if entry is None:
        raise HTTPException(409, f"项目未启用{PLATFORM_NAMES[chosen]}预览")
    return entry


@router.post("/projects/{pid}/bugs/{number}/transition")
def transition(
    pid: str,
    number: int,
    data: Transition,
    ctx: Ctx,
    background_tasks: BackgroundTasks,
) -> Bug:
    bug = ctx.bug(pid, number)
    action = data.action
    allowed, target, label = {
        "release": ({"modified"}, "retest", "提供测试版本"),
        "close": (
            {"pending", "modified", "retest", "more", "manual"},
            "closed",
            "确认修复，关闭 Bug" if bug.status == "retest" else "管理员关闭 Bug",
        ),
        "reopen": ({"retest"}, "pending", "复测未通过，重新处理"),
        "retry": ({"more", "manual"}, "pending", "重新加入修复队列"),
        "manual": ({"pending", "modified"}, "manual", "转交人工确认"),
        "more": ({"pending", "modified"}, "more", "请求补充信息"),
        "start_preview": ({"modified", "retest"}, "modified", "生成预览码"),
        "stop_preview": ({"modified", "retest"}, "modified", "停止预览"),
        "refresh_qr": ({"retest"}, "retest", "重新出码"),
    }[action]
    current = preview.view(ctx.conn, pid, number, ctx.user.id, admin=ctx.user.admin)
    entry = _platform(data, current, action)
    is_wechat = entry is not None and entry.platform == "wechat"
    run_id = entry.run_id if entry is not None else current.run_id
    active = (
        entry.status in PLATFORM_ACTIVE
        if entry is not None
        else current.status in WEB_ACTIVE
    )
    # 关闭、打回与发布复测看的是全部端：任何一端在排队、构建、出码或就绪都算进行中。
    # 例外是替换安装包：待复测下带着新包的发布，把仍在提供的那份上传换掉，其余已就绪的端不受影响。
    uploaded_apk = [
        item
        for item in current.platforms
        if item.status in PLATFORM_ACTIVE
        and item.android is not None
        and item.android.source == "upload"
    ]
    uploaded_ipa = [
        item
        for item in current.platforms
        if item.status in PLATFORM_ACTIVE
        and item.ios is not None
        and item.ios.source == "upload"
    ]
    uploaded = [*uploaded_apk, *uploaded_ipa]
    replacing = (
        action == "release"
        and bool(data.apk or data.ipa)
        and bool(uploaded)
        and bug.status == "retest"
    )
    busy = current.status in WEB_ACTIVE or any(
        item.status in PLATFORM_ACTIVE and (not replacing or item.status != "ready")
        for item in current.platforms
    )
    # 冗余字段一律拒绝：构建目标只属于微信预览的生成操作。
    if "target" in data.model_fields_set and (
        action != "start_preview" or not is_wechat
    ):
        raise HTTPException(422, "只有微信预览的生成操作接受构建目标")
    if (data.apk or data.ipa) and action != "release":
        raise HTTPException(422, "只有发布复测可以附安装包")
    if "merge" in data.model_fields_set:
        if action != "close":
            raise HTTPException(422, "只有关闭问题可以指定是否合入本地主分支")
        if not ctx.user.admin:
            raise HTTPException(403, "只有管理员可以指定关闭时是否合入本地主分支")
    if action == "refresh_qr" and not is_wechat:
        raise HTTPException(409, "项目未启用微信预览")
    prod = (
        is_wechat
        and entry is not None
        and entry.wechat is not None
        and entry.wechat.target == "prod"
    )
    admin_only = action in {"start_preview", "stop_preview"} or (
        action == "refresh_qr" and prod
    )
    reporter_allowed = (
        (action == "close" and bug.status == "retest")
        or action == "reopen"
        or (action == "retry" and bug.status == "more")
        or (action == "refresh_qr" and not admin_only)
    )
    if admin_only:
        ctx.require_admin()
    if not (reporter_allowed and ctx.user.id == bug.reporter_id):
        ctx.require_admin()
    web_start = action == "start_preview" and entry is None
    stale_retest_close = (
        action == "close"
        and bug.status != "retest"
        and data.expected_run_id is not None
    )
    if (
        (bug.status not in allowed and not replacing)
        or (web_start and bug.status != "modified")
        or stale_retest_close
    ):
        raise HTTPException(409, "状态已变更，当前操作不可用")
    rebuild = action == "start_preview" and active
    # 未传字段的旧客户端行为不变；显式 null 表示打开页面时没有绑定运行。
    if "expected_run_id" in data.model_fields_set:
        if action in {"close", "reopen"}:
            if data.expected_run_id != current.acceptance_run_id:
                raise HTTPException(409, "复测版本已变化，请重新核对问题详情")
        elif action == "stop_preview":
            if data.expected_run_id != (run_id if active else None):
                raise HTTPException(409, "预览运行已变化，请核对当前运行后重试")
        elif action == "refresh_qr" or rebuild:
            if data.expected_run_id != run_id:
                raise HTTPException(409, "预览运行已变化，请核对当前运行后重试")
        else:
            raise HTTPException(422, "当前操作不接受运行编号")
    elif action == "refresh_qr" or rebuild:
        raise HTTPException(422, "请提供当前预览运行编号")
    if action in {"release", "manual", "more"} and busy:
        raise HTTPException(409, "请先停止当前隔离预览")
    # Only the preview actions have a platform branch; close, reopen and the rest share
    # the generic flow below, which stops every platform's preview.
    if entry is not None and action in {"start_preview", "stop_preview", "refresh_qr"}:
        branch = wechat_transition if is_wechat else build_transition
        return branch(ctx, pid, number, action, data, entry, background_tasks)
    if action == "start_preview":
        try:
            run_id = preview.enqueue(pid, number, conn=ctx.conn)
        except PreviewError as exc:
            raise HTTPException(409, str(exc)) from exc
        ctx.event(pid, number, action, f"隔离预览运行 #{run_id} 已加入启动队列")
        background_tasks.add_task(preview.wake, run_id)
        return ctx.bug(pid, number)
    if action == "stop_preview":
        if not active or current.run_id is None:
            raise HTTPException(409, "当前没有可停止的隔离预览")
        ctx.conn.execute(
            "UPDATE runs SET result='stopped',finished_at=? WHERE id=? AND result IN ('starting','ready')",
            (db.now(), current.run_id),
        )
        preview.settle(ctx.conn, pid, number)
        ctx.event(pid, number, action, label)
        background_tasks.add_task(preview.stop)
        return ctx.bug(pid, number)
    version = bug.test_version
    packages: list[Path] = []
    if action == "release":
        if not data.version:
            raise HTTPException(422, "请提供测试版本")
        if data.apk and android.config(ctx.conn, pid) is None:
            raise HTTPException(409, "项目未登记 Android 预览，不能附安装包")
        if data.ipa and not ios.is_configured(ios.config(ctx.conn, pid)):
            raise HTTPException(409, "项目未登记 iOS 预览，不能附安装包")
        version = data.version
        label += f" {version}，等待复测"
        bound = preview.bind_release(ctx.conn, pid, number, version)
        if data.apk or data.ipa:
            # 安装包与发布同事务：没有可绑定的修复提交，就没有发布记录可以挂。
            if not bound:
                raise HTTPException(409, "找不到唯一的修复提交，不能附安装包")
            try:
                if data.apk:
                    for item in uploaded_apk:
                        # 替换：上一份上传的包随它那次发布一起让位。
                        if item.run_id is not None:
                            packages.extend(
                                android.revoke(
                                    ctx.conn,
                                    pid,
                                    number,
                                    item.run_id,
                                    "已替换",
                                    ctx.user.name,
                                )
                            )
                    android.attach(ctx.conn, pid, number, data.apk)
                if data.ipa:
                    for item in uploaded_ipa:
                        if item.run_id is not None:
                            packages.extend(
                                ios.revoke(
                                    ctx.conn,
                                    pid,
                                    number,
                                    item.run_id,
                                    "已替换",
                                    ctx.user.name,
                                )
                            )
                    ios.attach(ctx.conn, pid, number, data.ipa)
            except PreviewError as exc:
                raise HTTPException(409, str(exc)) from exc
            if data.apk and data.ipa:
                label += "，附 Android 与 iOS 安装包"
            elif data.ipa:
                label += "，附 iOS 安装包"
            else:
                label += "，附安装包"
        if bound and current.auto_merge:
            label += (
                f"；确认关闭后将把 {current.branch} 的 {bound[0][:12]} "
                f"合入本地 {current.target_branch}"
            )
    elif target == "pending":
        version = ""
    merge_id = None
    unmerged = ""
    merge_target = None
    merge_analysis = ""
    if action == "close":
        if ctx.user.admin:
            # 管理员关闭始终默认不合入；仅显式传入 merge=True 时排入本地主分支合入。
            if data.merge is True:
                if os.getenv("BUGPILOT_PREVIEW_ID"):
                    raise HTTPException(409, "隔离预览实例不能合入本地主分支")
                merge_target = (
                    preview.accepted(ctx.conn, pid, number)
                    if bug.status == "retest"
                    else None
                ) or preview.mergeable(ctx.conn, pid, number)
                if merge_target is None:
                    raise HTTPException(
                        409, "找不到单仓库的唯一修复提交，无法合入本地主分支"
                    )
                merge_analysis = preview.ADMIN_MERGE_NOTE
        else:
            wants_merge = (
                bug.status == "retest"
                and bool(ctx.require(pid)["auto_merge"])
                and not os.getenv("BUGPILOT_PREVIEW_ID")
            )
            if wants_merge and current.auto_merge:
                merge_target = preview.accepted(ctx.conn, pid, number)
                if merge_target is None and current.branch:
                    unmerged = (
                        "未自动合入：没有与当前修复提交绑定的预览或测试版本，"
                        f"请手动合并分支 {current.branch}"
                    )
            elif wants_merge and current.branch:
                unmerged = "未自动合入：多仓库或多提交的工单需手动合并修复分支"
    if merge_target is not None:
        merge_id = ctx.conn.execute(
            "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,analysis,summary,branch,commits) "
            "VALUES(?,?,'merge','queued',?,?,?,?,?,?)",
            (
                pid,
                number,
                db.now(),
                int(time.time()),
                merge_analysis,
                f"等待合入本地 {current.target_branch}",
                merge_target["branch"],
                merge_target["commits"],
            ),
        ).lastrowid
    ctx.conn.execute(
        "UPDATE bugs SET status=?, test_version=? WHERE project_id=? AND number=?",
        (target, version, pid, number),
    )
    # 关闭事务先排入合并（如上），再把预览置 stopped；就绪态目录随后由执行器或调用方清理。
    # 关闭与打回作用于全部端：就绪的预览随之停止，未就绪的构建一并取消。
    wechat_stopped: list[int] = []
    android_stopped: list[int] = []
    ios_stopped: list[int] = []
    if action in {"close", "reopen"}:
        outcome = "已关闭" if action == "close" else "已打回"
        running = [
            item.run_id
            for item in current.platforms
            if item.status in PLATFORM_ACTIVE and item.run_id is not None
        ]
        # 单槽自身预览没有按端的条目，同样先置 stopped。
        if current.status in WEB_ACTIVE and current.run_id is not None:
            running.append(current.run_id)
        for stopped in running:
            ctx.conn.execute(
                "UPDATE runs SET result='stopped',finished_at=? WHERE id=? AND result IN ('starting','ready')",
                (db.now(), stopped),
            )
        if uploaded_apk:
            packages.extend(
                android.relinquish(ctx.conn, pid, number, outcome, ctx.user.name)
            )
        if uploaded_ipa:
            packages.extend(
                ios.relinquish(ctx.conn, pid, number, outcome, ctx.user.name)
            )
        for item in current.platforms:
            if item.status not in PLATFORM_ACTIVE or item.run_id is None:
                continue
            if item.platform == "wechat":
                stop_wechat(ctx, pid, number, item.run_id, outcome)
                wechat_stopped.append(item.run_id)
            elif item.platform == "ios":
                if item.ios is None or item.ios.source != "upload":
                    packages.extend(
                        ios.stop_run(
                            ctx.conn, pid, number, item.run_id, outcome, ctx.user.name
                        )
                    )
                    ios_stopped.append(item.run_id)
            elif item.android is None or item.android.source != "upload":
                packages.extend(
                    android.stop_run(
                        ctx.conn, pid, number, item.run_id, outcome, ctx.user.name
                    )
                )
                android_stopped.append(item.run_id)
    ctx.event(pid, number, action, label + (f"：{data.text}" if data.text else ""))
    notify_event = {
        "release": "bug.released",
        "close": "bug.closed",
        "reopen": "bug.reopened",
        "manual": "repair.manual",
        "more": "repair.more",
    }.get(action)
    if action == "retry":
        has_runs = bool(
            ctx.conn.execute(
                "SELECT 1 FROM runs WHERE project_id=? AND number=? LIMIT 1",
                (pid, number),
            ).fetchone()
        )
        notify_event = "bug.retry" if has_runs else "bug.created"
    # 带安装包的发布在通知里说明：测试人员知道要到问题详情页扫码安装。
    if data.apk and data.ipa:
        attached = "，附 Android 与 iOS 安装包"
    elif data.apk:
        attached = "，附 Android 安装包"
    elif data.ipa:
        attached = "，附 iOS 安装包"
    else:
        attached = ""
    notify_detail = data.text or (
        f"测试版本 {version}{attached}" if action == "release" else ""
    )
    if action == "close":
        default_close_note = (
            f"已由 {ctx.user.name} 确认关闭"
            if bug.status == "retest"
            else f"已由 {ctx.user.name} 直接关闭"
        )
        merge_note = (
            (
                f"已排入本地主分支合入（{current.target_branch}）"
                if ctx.user.admin
                else f"已排入本地自动合入（{current.target_branch}）"
            )
            if merge_id is not None
            else (unmerged or default_close_note)
        )
        notify_detail = f"{data.text}；{merge_note}" if data.text else merge_note
    if notify_event and notify.enqueue(
        ctx.conn,
        notify_event,
        pid,
        number,
        actor_id=ctx.user.id,
        detail=notify_detail,
    ):
        background_tasks.add_task(notify.wake)
    if merge_id is not None:
        ctx.event(pid, number, "merge", f"本地合并运行 #{merge_id} 已排队")
        background_tasks.add_task(worker.wake_merges)
    elif unmerged:
        ctx.event(pid, number, "merge", unmerged)
    if action in {"close", "reopen"}:
        if current.status in WEB_ACTIVE:
            background_tasks.add_task(preview.stop)
        for stopped in wechat_stopped:
            background_tasks.add_task(wechat.stop, stopped)
        for stopped in android_stopped:
            background_tasks.add_task(android.stop, stopped)
        for stopped in ios_stopped:
            background_tasks.add_task(ios.stop, stopped)
    if packages:
        background_tasks.add_task(android.discard, packages)
    return ctx.bug(pid, number)


def wechat_transition(
    ctx: Context,
    pid: str,
    number: int,
    action: str,
    data: Transition,
    entry: BuildPreview,
    background_tasks: BackgroundTasks,
) -> Bug:
    """The WeChat branch of a transition; every permission was enforced by the caller."""
    run_id = entry.run_id
    if action == "start_preview":
        if os.getenv("BUGPILOT_PREVIEW_ID"):
            raise HTTPException(409, "隔离预览副本内不能生成微信预览")
        build = data.target or "test"
        if entry.wechat is None or build not in entry.wechat.targets:
            raise HTTPException(409, "未登记该构建目标")
        previous = run_id
        try:
            wechat.enqueue(
                ctx.conn,
                pid,
                number,
                target=build,
                origin="manual",
                actor=ctx.user.name,
            )
        except PreviewError as exc:
            raise HTTPException(409, str(exc)) from exc
        background_tasks.add_task(wechat.wake)
        if previous is not None:
            # 被替换的旧运行若仍在执行，由取消协议结束并清理；API 不删除使用中的目录。
            background_tasks.add_task(wechat.stop, previous)
        return ctx.bug(pid, number)
    if action == "stop_preview":
        # The detail keeps the latest run on display; only an active one can be stopped.
        if run_id is None or entry.status not in PLATFORM_ACTIVE:
            raise HTTPException(409, "当前没有可停止的隔离预览")
        ctx.conn.execute(
            "UPDATE bugs SET status='modified',test_version='' WHERE project_id=? AND number=?",
            (pid, number),
        )
        stop_wechat(ctx, pid, number, run_id, "已停止")
        # 另一端已就绪时问题保持待复测，测试版本改为那一端的。
        preview.settle(ctx.conn, pid, number)
        background_tasks.add_task(wechat.stop, run_id)
        return ctx.bug(pid, number)
    # refresh_qr：短写事务入队，执行器异步刷码；权限与冷却在 request_refresh 复核。
    if run_id is None:
        raise HTTPException(409, "当前没有可刷新的预览")
    reason = wechat.request_refresh(ctx.conn, pid, number, run_id, admin=ctx.user.admin)
    if reason:
        raise HTTPException(409, reason)
    background_tasks.add_task(wechat.wake)
    return ctx.bug(pid, number)


def build_transition(
    ctx: Context,
    pid: str,
    number: int,
    action: str,
    data: Transition,
    entry: BuildPreview,
    background_tasks: BackgroundTasks,
) -> Bug:
    """The Android / iOS branch of a transition; every permission was enforced by the caller."""
    builder = ios if entry.platform == "ios" else android
    if action == "start_preview":
        retire: list[Path] = []
        try:
            builder.enqueue(
                ctx.conn,
                pid,
                number,
                platform=entry.platform,
                origin="manual",
                actor=ctx.user.name,
                retire=retire,
            )
        except PreviewError as exc:
            raise HTTPException(409, str(exc)) from exc
        background_tasks.add_task(builder.discard, retire)
        if entry.run_id is None:
            background_tasks.add_task(builder.wake)
        else:
            # 被替换的旧运行若仍在构建，由执行器自己结束并清理；它在收尾后接着领取新运行。
            background_tasks.add_task(builder.stop, entry.run_id)
        return ctx.bug(pid, number)
    # The detail keeps the latest run on display; only an active one can be stopped.
    if entry.run_id is None or entry.status not in PLATFORM_ACTIVE:
        raise HTTPException(409, "当前没有可停止的隔离预览")
    is_upload = (
        entry.ios is not None and entry.ios.source == "upload"
        if entry.platform == "ios"
        else entry.android is not None and entry.android.source == "upload"
    )
    if is_upload:
        # 管理员上传的安装包随它那次发布一起作废，问题按其余端的状态重新判定。
        files = builder.revoke(
            ctx.conn, pid, number, entry.run_id, "已移除", ctx.user.name
        )
        preview.settle(ctx.conn, pid, number)
        background_tasks.add_task(builder.discard, files)
        return ctx.bug(pid, number)
    ctx.conn.execute(
        "UPDATE bugs SET status='modified',test_version='' WHERE project_id=? AND number=?",
        (pid, number),
    )
    files = builder.stop_run(
        ctx.conn, pid, number, entry.run_id, "已停止", ctx.user.name
    )
    # 另一端已就绪时问题保持待复测，测试版本改为那一端的。
    preview.settle(ctx.conn, pid, number)
    background_tasks.add_task(builder.discard, files)
    background_tasks.add_task(builder.stop, entry.run_id)
    return ctx.bug(pid, number)


@router.get("/projects/{pid}/preview")
def project_preview(pid: str, ctx: ReadCtx) -> ProjectPreview:
    return preview.project_view(ctx.conn, ctx.require(pid), admin=ctx.user.admin)


@router.post("/projects/{pid}/preview")
def project_preview_action(
    pid: str, data: ProjectPreviewAction, ctx: Ctx, background_tasks: BackgroundTasks
) -> ProjectPreview:
    ctx.require_admin()
    project = ctx.require(pid)
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise HTTPException(409, "隔离预览副本内不能操作项目预览")
    current = preview.project_view(ctx.conn, project, admin=True)
    entry = next((p for p in current.platforms if p.platform == data.platform), None)
    if not entry or entry.run_id != data.expected_run_id:
        raise HTTPException(409, "预览运行已变化，请刷新后重试")
    rid = entry.run_id
    if entry.platform == "static":
        if data.action == "refresh_qr":
            raise HTTPException(409, "仅微信小程序就绪后可以刷新预览码")
        if data.action == "start":
            if current.error or data.expected_commit != current.commit:
                raise HTTPException(409, current.error or "主分支已变化，请刷新后重试")
            if entry.status in {"queued", "building", "uploading"}:
                raise HTTPException(409, "网页静态预览正在构建，请稍候")
            replacing = rid if rid is not None and entry.status == "ready" else None
            if replacing is not None:
                ctx.conn.execute(
                    "UPDATE runs SET result='stopped',finished_at=? WHERE id=? "
                    "AND stage='preview' AND result IN ('starting','ready')",
                    (db.now(), replacing),
                )
            try:
                new_run_id = preview.enqueue_project_static(
                    ctx.conn, project, current, entry, replacing_run_id=replacing
                )
            except PreviewError as exc:
                raise HTTPException(409, str(exc)) from exc
            if replacing is not None:
                background_tasks.add_task(preview.restart_static, replacing, new_run_id)
            else:
                background_tasks.add_task(preview.wake, new_run_id)
            return preview.project_view(ctx.conn, project, admin=True)
        if rid is None or entry.status not in PLATFORM_ACTIVE:
            raise HTTPException(409, "当前没有活动的网页静态预览")
        ctx.conn.execute(
            "UPDATE runs SET result='stopped',finished_at=? WHERE id=? "
            "AND stage='preview' AND result IN ('starting','ready')",
            (db.now(), rid),
        )
        background_tasks.add_task(preview.stop, expected_run_id=rid)
        return preview.project_view(ctx.conn, project, admin=True)

    builder = {"wechat": wechat, "android": android, "ios": ios}[entry.platform]
    if data.action == "start":
        if current.error or data.expected_commit != current.commit:
            raise HTTPException(409, current.error or "主分支已变化，请刷新后重试")
        if entry.status in {"queued", "building", "uploading"} or (
            entry.wechat and entry.wechat.qr_refreshing
        ):
            raise HTTPException(409, "该端正在构建或出码，请稍候")
    elif rid is None or entry.status not in PLATFORM_ACTIVE:
        raise HTTPException(409, "当前没有活动的项目预览")

    if data.action == "refresh_qr":
        if builder is not wechat or entry.status != "ready":
            raise HTTPException(409, "仅微信小程序就绪后可以刷新预览码")
        if current.error or (entry.branch, entry.commit) != (
            current.branch,
            current.commit,
        ):
            raise HTTPException(409, "主分支已变化，请重新构建小程序后出码")
        reason = wechat.request_refresh(ctx.conn, pid, None, rid, admin=True)
        if reason:
            raise HTTPException(409, reason)
        background_tasks.add_task(wechat.wake)
    else:
        # Stop/replacement and enqueue share the write transaction; retire files only after commit.
        if rid is not None and entry.status in PLATFORM_ACTIVE:
            if builder is wechat:
                stop_wechat(ctx, pid, None, rid, "已停止")
            else:
                files = builder.stop_run(
                    ctx.conn, pid, None, rid, "已停止", ctx.user.name
                )
                background_tasks.add_task(builder.discard, files)
            background_tasks.add_task(builder.stop, rid)
        if data.action == "start":
            try:
                preview.enqueue_project(ctx.conn, project, current, entry)
            except PreviewError as exc:
                raise HTTPException(409, str(exc)) from exc
            background_tasks.add_task(builder.wake)
    return preview.project_view(ctx.conn, project, admin=True)


def stop_wechat(
    ctx: Context, pid: str, number: int | None, run_id: int, outcome: str
) -> None:
    """Inside the caller's write transaction: stop the run, clear refresh flag, keep the audit trail."""
    ctx.conn.execute(
        "UPDATE runs SET result='stopped',finished_at=? WHERE id=? "
        "AND result IN ('queued','building','uploading','ready')",
        (db.now(), run_id),
    )
    ctx.conn.execute("UPDATE wechat_runs SET qr_refreshing=0 WHERE run_id=?", (run_id,))
    if number is None:
        return
    row = ctx.conn.execute(
        "SELECT w.target, r.commits FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.id=?",
        (run_id,),
    ).fetchone()
    if row:
        commits = json.loads(row["commits"])
        short = repair.commit_oid(commits[0])[:8] if commits else ""
        db.event(
            ctx.conn,
            pid,
            number,
            "wechat",
            ctx.user.name,
            f"微信预览 #{run_id}（{wechat.TARGET_LABEL[row['target']]}，提交 {short}）{outcome}",
        )


@router.get("/projects/{pid}/bugs/{number}/previews/{run_id}/qr")
def preview_qr(pid: str, number: int, run_id: int, ctx: Ctx) -> Response:
    """A ready WeChat preview's QR code: invited members and admins alike, test and prod
    builds equally. Only the ready run of this issue, and only an independent regular file."""
    ctx.bug(pid, number)
    return _wechat_qr(ctx, pid, number, run_id)


@router.get("/projects/{pid}/preview/{run_id}/qr")
def project_preview_qr(pid: str, run_id: int, ctx: ReadCtx) -> Response:
    ctx.require(pid)
    return _wechat_qr(ctx, pid, None, run_id)


def _wechat_qr(ctx: Context, pid: str, number: int | None, run_id: int) -> Response:
    ready = ctx.conn.execute(
        "SELECT 1 FROM runs WHERE id=? AND project_id=? AND number IS ? AND stage='wechat' "
        "AND result='ready'",
        (run_id, pid, number),
    ).fetchone()
    if not ready:
        raise HTTPException(404, "预览运行不存在或未就绪")
    try:
        data = wechat.read_qr(pid, run_id)
    except OSError:
        raise HTTPException(404, "二维码不可用") from None
    return Response(data, media_type="image/png")


@router.get("/projects/{pid}/runs/{run_id}/log")
def run_log(pid: str, run_id: int, ctx: ReadCtx) -> dict[str, str | None]:
    """The scrubbed tail of one WeChat, Android, iOS or static preview run's build log,
    for admins only. Repair logs stay on the Mac (`bugpilot log`). None means the
    executor has not written anything yet."""
    ctx.require_admin()
    ctx.require(pid)
    row = ctx.conn.execute(
        "SELECT stage FROM runs WHERE id=? AND project_id=? AND stage IN ('wechat','build','preview')",
        (run_id, pid),
    ).fetchone()
    if not row:
        raise HTTPException(404, "运行不存在或没有可查看的日志")
    return {"text": runlog.tail(row["stage"], run_id)}


@router.get("/projects/{pid}/runs/{run_id}/preview/qr.png")
def static_preview_qr(pid: str, run_id: int, ctx: ReadCtx) -> Response:
    """QR code pointing directly to an active LAN HTTPS static preview for mobile testing."""
    import qrcode

    ctx.require(pid)
    row = ctx.conn.execute(
        "SELECT id, result, summary FROM runs WHERE id=? AND project_id=? AND stage='preview'",
        (run_id, pid),
    ).fetchone()
    if not row or row["result"] != "ready":
        raise HTTPException(404, "静态预览未就绪")
    current = preview.state()
    url = current.get("url")
    if (
        current.get("run_id") != run_id
        or current.get("kind") != static.KIND
        or current.get("access") != "lan"
        or current.get("status") != "ready"
        or not isinstance(url, str)
        or not preview._is_lan_preview_url(url)
        or not preview._supervisor_alive(current)
    ):
        raise HTTPException(404, "当前预览不支持局域网扫码访问")
    code = qrcode.QRCode(border=3, box_size=9)
    code.add_data(url)
    image = io.BytesIO()
    code.make_image().save(image, format="PNG")
    return Response(
        image.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


def _offered_package(ctx: Context, pid: str, run_id: int):
    """The package a run still offers, to anyone who may see the project."""
    ctx.require(pid)
    row = ctx.conn.execute(
        "SELECT r.number, a.label, a.version_name, a.version_code, a.package_name "
        "FROM apks a JOIN runs r ON r.id=a.run_id WHERE a.run_id=? AND r.project_id=? "
        "AND a.removed_at='' AND ((r.stage='release' AND r.result='released') "
        "OR (r.stage='build' AND r.result='ready'))",
        (run_id, pid),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "安装包不存在或已移除")
    return row


@router.get("/projects/{pid}/runs/{run_id}/apk")
def package_download(pid: str, run_id: int, ctx: ReadCtx) -> FileResponse:
    """A package that is still offered. The session cookie is the only credential, so a
    phone that follows the QR code signs in first; byte ranges are served by the file
    response."""
    row = _offered_package(ctx, pid, run_id)
    path = android.apk_path(run_id)
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "安装包文件不存在")
    stem = (
        re.sub(
            r"[^\w.-]+",
            "-",
            f"{row['label'] or row['package_name']}-{row['version_name']}",
        ).strip("-.")
        or row["package_name"]
    )
    return FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename=f"{stem}.apk",
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/projects/{pid}/runs/{run_id}/apk/qr.png")
def package_qr(pid: str, run_id: int, ctx: ReadCtx) -> Response:
    """A QR code of the issue page that downloads the package: the project's own link
    with `?apk=<run>`. Generated on request; it encodes no credential."""
    import qrcode

    row = _offered_package(ctx, pid, run_id)
    page = "preview" if row["number"] is None else f"bugs/{row['number']}"
    link = (
        f"{db.project(ctx.conn, ctx.require(pid), admin=False).url}/{page}?apk={run_id}"
    )
    code = qrcode.QRCode(border=3, box_size=9)
    code.add_data(link)
    image = io.BytesIO()
    code.make_image().save(image, format="PNG")
    return Response(
        image.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/projects/{pid}/apk")
async def package_upload(
    pid: str, request: Request, ctx: ReadCtx, background_tasks: BackgroundTasks
) -> ApkUpload:
    """Stage one package for a later release. The body streams to disk under a read
    transaction, so the write lock is only taken for the check; a package that fails
    verification is not kept. Admins only."""
    ctx.require_admin()
    ctx.require(pid)
    cfg = android.config(ctx.conn, pid)
    if cfg is None:
        raise HTTPException(
            409, "项目未登记 Android 预览，请先在 Mac 上用命令行登记包名与签名证书"
        )
    if not cfg["cert_sha256"]:
        raise HTTPException(
            422, "项目未登记签名证书指纹，请先在 Mac 上用 bugpilot android set 登记"
        )
    all_repos = wechat._registered(ctx.conn)
    handle, name = tempfile.mkstemp(
        prefix="upload-", suffix=".part", dir=android.root()
    )
    path = Path(name)
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > android.MAX_APK:
                    raise HTTPException(413, "安装包超过 512 MiB")
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise HTTPException(422, "没有收到安装包")

        def verify() -> tuple[list[Path], dict]:
            # 校验要跑 aapt2 与 apksigner 两个子进程：在写事务之外执行，不阻塞并发写。
            info = android.inspect(path, all_repos)
            with db.connect(write=True) as conn:
                stale = android.sweep(conn)
                return stale, android.stage(
                    conn,
                    pid,
                    ctx.user.id,
                    path,
                    size=size,
                    sha256=digest.hexdigest(),
                    repos=all_repos,
                    info=info,
                )

        stale, uploaded = await run_in_threadpool(verify)
        background_tasks.add_task(android.discard, stale)
        return uploaded
    except PreviewError as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        # A kept package was moved away; a refused or interrupted one is dropped here.
        path.unlink(missing_ok=True)


@router.delete("/projects/{pid}/apk/{token}")
def package_forget(
    pid: str, token: str, ctx: Ctx, background_tasks: BackgroundTasks
) -> dict[str, bool]:
    """Drop a staged upload that will not be published. Admins only."""
    ctx.require_admin()
    ctx.require(pid)
    stale = android.unstage(ctx.conn, pid, token)
    if stale is not None:
        background_tasks.add_task(android.discard, [stale])
    return {"removed": stale is not None}


def _offered_ipa_row(conn: sqlite3.Connection, pid: str, run_id: int):
    row = conn.execute(
        "SELECT r.number, i.label, i.version_name, i.build_number, i.bundle_id "
        "FROM ipas i JOIN runs r ON r.id=i.run_id WHERE i.run_id=? AND r.project_id=? "
        "AND i.removed_at='' AND ((r.stage='release' AND r.result='released') "
        "OR (r.stage='build' AND r.result='ready'))",
        (run_id, pid),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "iOS 安装包不存在或已移除")
    return row


def _ota_https_base(request: Request) -> str:
    """Validate that the request arrived over LAN HTTPS and return its safe `https://host[:port]`."""
    if request.app.state.external:
        raise HTTPException(
            409,
            "外网 Access 入口不支持 iOS 无线直装（iOS 系统安装服务无法携带 Access 凭据），"
            "请改用局域网 HTTPS 地址访问，或直接下载 IPA 文件",
        )
    hostname = (request.url.hostname or "").lower()
    forwarded_proto = (
        (request.headers.get("x-forwarded-proto") or "")
        .split(",", 1)[0]
        .strip()
        .lower()
    )
    origin = (request.headers.get("origin") or "").strip().lower()
    is_https = (
        request.url.scheme == "https"
        or forwarded_proto == "https"
        or origin.startswith("https://")
    )
    netloc = request.headers.get("host", "").strip() or request.url.netloc
    if (
        not is_https
        or hostname in {"127.0.0.1", "localhost", "::1"}
        or not re.fullmatch(r"[A-Za-z0-9.-]+(?::\d{1,5})?", netloc)
    ):
        raise HTTPException(
            409,
            "iOS 无线安装需要通过局域网 HTTPS 地址在 iPhone Safari 中发起（需先信任 BugPilot 根证书）；"
            "当前入口可改用直接下载 IPA",
        )
    return f"https://{netloc}"


@router.post("/projects/{pid}/runs/{run_id}/ipa/ota-token")
def ipa_ota_token(pid: str, run_id: int, request: Request, ctx: Ctx) -> IpaOtaLink:
    """Issue a 5-minute single-run OTA token for iPhone Safari (`itms-services://`)."""
    ctx.require(pid)
    _offered_ipa_row(ctx.conn, pid, run_id)
    base = _ota_https_base(request)
    token, expires_at = ios.issue_ota_token(ctx.conn, pid, run_id, ctx.user.id)
    manifest_url = (
        f"{base}/api/projects/{quote(pid, safe='')}/runs/{run_id}/ipa/manifest.plist"
        f"?token={quote(token, safe='')}"
    )
    install_url = (
        f"itms-services://?action=download-manifest&url={quote(manifest_url, safe='')}"
    )
    return IpaOtaLink(
        install_url=install_url,
        manifest_url=manifest_url,
        expires_at=expires_at,
    )


@router.get("/projects/{pid}/runs/{run_id}/ipa/manifest.plist")
def ipa_manifest(pid: str, run_id: int, request: Request, token: str = "") -> Response:
    """Apple OTA installation manifest fetched by iOS `appstored` (authenticated via 5-min token)."""
    base = _ota_https_base(request)
    with db.connect(write=False) as conn:
        if not ios.verify_ota_token(conn, pid, run_id, token):
            raise HTTPException(
                401, "无线安装链接已过期或无效，请回到问题详情页重新点击安装"
            )
        row = _offered_ipa_row(conn, pid, run_id)
    ipa_url = (
        f"{base}/api/projects/{quote(pid, safe='')}/runs/{run_id}/ipa"
        f"?token={quote(token, safe='')}"
    )
    xml_bytes = ios.render_manifest_plist(
        ipa_url=ipa_url,
        bundle_id=row["bundle_id"],
        version_name=row["version_name"],
        label=row["label"],
    )
    return Response(
        xml_bytes,
        media_type="application/xml",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/projects/{pid}/runs/{run_id}/ipa")
@router.head("/projects/{pid}/runs/{run_id}/ipa", include_in_schema=False)
def ipa_download(
    pid: str, run_id: int, request: Request, token: str = ""
) -> FileResponse:
    """Serve an offered `.ipa` either via 5-minute OTA token (`appstored`) or logged-in session."""
    with db.connect(write=False) as conn:
        if token:
            if request.app.state.external or not ios.verify_ota_token(
                conn, pid, run_id, token
            ):
                raise HTTPException(
                    401, "无线安装链接已过期或无效，请回到问题详情页重新点击安装"
                )
        else:
            ctx = Context(conn, request)
            ctx.require(pid)
        row = _offered_ipa_row(conn, pid, run_id)
    path = ios.ipa_path(run_id)
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "iOS 安装包文件不存在")
    stem = (
        re.sub(
            r"[^\w.-]+",
            "-",
            f"{row['label'] or row['bundle_id']}-{row['version_name']}",
        ).strip("-.")
        or row["bundle_id"]
    )
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{stem}.ipa",
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/projects/{pid}/runs/{run_id}/ipa/qr.png")
def ipa_qr(pid: str, run_id: int, ctx: ReadCtx) -> Response:
    """QR code pointing to `{project.url}/bugs/{number}?ipa={run_id}` (encodes no credential)."""
    import qrcode

    ctx.require(pid)
    row = _offered_ipa_row(ctx.conn, pid, run_id)
    page = "preview" if row["number"] is None else f"bugs/{row['number']}"
    link = (
        f"{db.project(ctx.conn, ctx.require(pid), admin=False).url}/{page}?ipa={run_id}"
    )
    code = qrcode.QRCode(border=3, box_size=9)
    code.add_data(link)
    image = io.BytesIO()
    code.make_image().save(image, format="PNG")
    return Response(
        image.getvalue(),
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@router.post("/projects/{pid}/ipa")
async def ipa_upload(
    pid: str, request: Request, ctx: ReadCtx, background_tasks: BackgroundTasks
) -> IpaUpload:
    """Stage one signed `.ipa` for a later release after offline sandbox verification. Admins only."""
    ctx.require_admin()
    ctx.require(pid)
    cfg = ios.config(ctx.conn, pid)
    if not ios.is_configured(cfg):
        raise HTTPException(
            409, "项目未登记 iOS 预览，请先在 Mac 上用命令行登记 Bundle ID 与签名证书"
        )
    if not cfg["cert_sha256"]:
        raise HTTPException(
            422, "项目未登记签名证书指纹，请先在 Mac 上用 bugpilot ios set 登记"
        )
    all_repos = wechat._registered(ctx.conn)
    handle, name = tempfile.mkstemp(prefix="upload-", suffix=".part", dir=ios.root())
    path = Path(name)
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > ios.MAX_IPA:
                    raise HTTPException(413, "安装包超过 512 MiB")
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise HTTPException(422, "没有收到安装包")

        def verify() -> tuple[list[Path], dict]:
            info = ios.inspect(path, all_repos)
            with db.connect(write=True) as conn:
                stale = ios.sweep(conn)
                return stale, ios.stage(
                    conn,
                    pid,
                    ctx.user.id,
                    path,
                    size=size,
                    sha256=digest.hexdigest(),
                    repos=all_repos,
                    info=info,
                )

        stale, uploaded = await run_in_threadpool(verify)
        background_tasks.add_task(ios.discard, stale)
        return IpaUpload.model_validate(uploaded)
    except PreviewError as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        path.unlink(missing_ok=True)


@router.delete("/projects/{pid}/ipa/{token}")
def ipa_forget(
    pid: str, token: str, ctx: Ctx, background_tasks: BackgroundTasks
) -> dict[str, bool]:
    """Drop a staged `.ipa` upload that will not be published. Admins only."""
    ctx.require_admin()
    ctx.require(pid)
    stale = ios.unstage(ctx.conn, pid, token)
    if stale is not None:
        background_tasks.add_task(ios.discard, [stale])
    return {"removed": stale is not None}


def _image_has_transparency(image: Image.Image) -> bool:
    if image.mode in ("RGBA", "LA"):
        alpha = image.getchannel("A")
        return alpha.getextrema()[0] < 255
    if image.mode == "P" and "transparency" in image.info:
        rgba = image.convert("RGBA")
        return rgba.getchannel("A").getextrema()[0] < 255
    return False


def clean_image_bytes(raw: bytes) -> tuple[bytes, str]:
    if not raw or len(raw) > 10 * 1024 * 1024:
        raise HTTPException(413, "每张截图须在 10 MiB 内")
    try:
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as image:
            if image.width * image.height > 24_000_000 or getattr(
                image, "is_animated", False
            ):
                raise HTTPException(422, "仅接受不超过 2400 万像素的静态截图")
            fmt = "JPEG" if image.format == "JPEG" else "PNG"
            oriented = ImageOps.exif_transpose(image)
            target_mode = (
                "RGB"
                if fmt == "JPEG" or not _image_has_transparency(oriented)
                else "RGBA"
            )
            clean = oriented.convert(target_mode)
            clean.info.clear()
            stream = io.BytesIO()
            if fmt == "JPEG":
                clean.save(stream, format="JPEG", quality=90)
            else:
                clean.save(stream, format="PNG", optimize=True)
            if stream.tell() > 10 * 1024 * 1024:
                raise HTTPException(413, "解码后截图过大，请压缩后重试")
            return stream.getvalue(), fmt.lower()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        ValueError,
        OSError,
        SyntaxError,
    ) as exc:
        raise HTTPException(422, "请上传有效的 PNG、JPEG 或 WebP 图片") from exc


def clean_image(file: UploadFile) -> tuple[bytes, str]:
    if not file.size or file.size > 10 * 1024 * 1024:
        raise HTTPException(413, "每张截图须在 10 MiB 内")
    return clean_image_bytes(file.file.read(10 * 1024 * 1024 + 1))


def save_attachment_bytes(
    ctx: Context, pid: str, number: int, raw: bytes
) -> dict[str, int]:
    ctx.bug(pid, number)
    count = ctx.conn.execute(
        "SELECT count(*) FROM attachments WHERE project_id=? AND number=?",
        (pid, number),
    ).fetchone()[0]
    if count >= 8:
        raise HTTPException(409, "每条 Bug 最多附 8 张截图")
    data, fmt = clean_image_bytes(raw)
    name = f"{secrets.token_hex(20)}.{fmt}"
    path = db.home() / "attachments" / name
    with path.open("xb") as out:
        out.write(data)
    aid = ctx.conn.execute(
        "INSERT INTO attachments(project_id,number,filename,media_type) VALUES(?,?,?,?)",
        (pid, number, name, f"image/{fmt}"),
    ).lastrowid
    assert aid is not None
    ctx.event(pid, number, "attachment", "添加了截图", aid)
    return {"id": aid}


@router.post("/projects/{pid}/bugs/{number}/attachments")
def upload(pid: str, number: int, file: UploadFile, ctx: Ctx) -> dict[str, int]:
    if not file.size or file.size > 10 * 1024 * 1024:
        raise HTTPException(413, "每张截图须在 10 MiB 内")
    return save_attachment_bytes(ctx, pid, number, file.file.read(10 * 1024 * 1024 + 1))


@router.get("/attachments/{aid}", response_class=FileResponse)
def attachment(aid: int, ctx: Ctx) -> FileResponse:
    row = ctx.conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
    if not row:
        raise HTTPException(404, "找不到附件")
    ctx.require(row["project_id"])
    path = db.home() / "attachments" / row["filename"]
    if not path.is_file() or path.is_symlink():
        raise HTTPException(404, "附件不可用")
    return FileResponse(path, media_type=row["media_type"])


def _lan_install_base(request: Request) -> tuple[str, bool]:
    """Return `(lan_https_base, trusted_cert)` for 30-minute LAN direct-install QR links."""
    ip = db.lan_ip()
    custom = db.active_lan_domain()
    if ip and custom:
        return f"https://{custom}:{db.lan_port()}", True
    if ip:
        return f"https://{ip}:{db.lan_port()}", False
    if not request.app.state.external:
        hostname = (request.url.hostname or "").lower()
        forwarded_proto = (
            (request.headers.get("x-forwarded-proto") or "")
            .split(",", 1)[0]
            .strip()
            .lower()
        )
        is_https = request.url.scheme == "https" or forwarded_proto == "https"
        netloc = request.headers.get("host", "").strip() or request.url.netloc
        if (
            is_https
            and hostname not in {"", "127.0.0.1", "localhost", "::1"}
            and re.fullmatch(r"[A-Za-z0-9.-]+(?::\d{1,5})?", netloc)
        ):
            from . import domain

            return f"https://{netloc}", domain.is_trusted_host(hostname)
    raise HTTPException(409, "当前服务仅绑定本机回环地址，暂不支持局域网手机扫码直装")


@router.post("/projects/{pid}/runs/{run_id}/install-link")
def create_install_link(
    pid: str,
    run_id: int,
    request: Request,
    ctx: Ctx,
    data: InstallLinkRequest | None = None,
) -> InstallLink:
    """Issue a 30-minute read-only LAN direct-install link and inline PNG QR code."""
    ctx.require(pid)
    base, trusted = _lan_install_base(request)
    req = data or InstallLinkRequest()
    try:
        raw_token, expires_at, platform, _ = install_page.issue_token(
            ctx.conn,
            pid,
            run_id,
            ctx.user.id,
            platform=req.platform,
            revoke_previous=req.revoke_previous,
        )
    except PreviewError as exc:
        raise HTTPException(404, str(exc)) from exc
    install_url = f"{base}/install/{quote(raw_token, safe='')}"
    qr_b64 = base64.b64encode(cert.qr_png(install_url)).decode("ascii")
    return InstallLink(
        install_url=install_url,
        qr_data_url=f"data:image/png;base64,{qr_b64}",
        expires_at=expires_at,
        platform=platform,
        run_id=run_id,
        trusted_cert=trusted,
    )


@router.get("/install/{token}/apk", include_in_schema=False)
@router.head("/install/{token}/apk", include_in_schema=False)
def install_token_apk(token: str, request: Request) -> FileResponse:
    """Serve an offered `.apk` via a 30-minute LAN direct-install token."""
    if request.app.state.external:
        raise HTTPException(404, "不存在该资源")
    with db.connect(write=False) as conn:
        pkg = install_page.resolve_token(conn, token, expected_platform="android")
    if pkg is None:
        raise HTTPException(410, "安装链接已过期或安装包已移除")
    path = android.apk_path(pkg.run_id)
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "安装包文件不存在")
    stem = (
        re.sub(
            r"[^\w.-]+",
            "-",
            f"{pkg.label or pkg.identifier}-{pkg.version_name}",
        ).strip("-.")
        or pkg.identifier
    )
    return FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename=f"{stem}.apk",
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/install/{token}/manifest.plist", include_in_schema=False)
def install_token_manifest(token: str, request: Request) -> Response:
    """Apple OTA installation manifest fetched by iOS `appstored` via 30-min direct-install token."""
    base = _ota_https_base(request)
    with db.connect(write=False) as conn:
        pkg = install_page.resolve_token(conn, token, expected_platform="ios")
    if pkg is None:
        raise HTTPException(410, "安装链接已过期或安装包已移除")
    ipa_url = f"{base}/api/install/{quote(token, safe='')}/ipa"
    xml_bytes = ios.render_manifest_plist(
        ipa_url=ipa_url,
        bundle_id=pkg.identifier,
        version_name=pkg.version_name,
        label=pkg.label,
    )
    return Response(
        xml_bytes,
        media_type="application/xml",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/install/{token}/ipa", include_in_schema=False)
@router.head("/install/{token}/ipa", include_in_schema=False)
def install_token_ipa(token: str, request: Request) -> FileResponse:
    """Serve an offered `.ipa` to iOS `appstored` or Safari via 30-min direct-install token."""
    _ota_https_base(request)
    with db.connect(write=False) as conn:
        pkg = install_page.resolve_token(conn, token, expected_platform="ios")
    if pkg is None:
        raise HTTPException(410, "安装链接已过期或安装包已移除")
    path = ios.ipa_path(pkg.run_id)
    if path.is_symlink() or not path.is_file():
        raise HTTPException(404, "iOS 安装包文件不存在")
    stem = (
        re.sub(
            r"[^\w.-]+",
            "-",
            f"{pkg.label or pkg.identifier}-{pkg.version_name}",
        ).strip("-.")
        or pkg.identifier
    )
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"{stem}.ipa",
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/lan-cert")
def lan_cert_info(request: Request, ctx: ReadCtx) -> LanCertInfo:
    """Return public LAN root CA metadata and setup guide URLs for logged-in LAN users."""
    del ctx
    if request.app.state.external:
        return LanCertInfo(available=False)
    item = cert.load_root_cert()
    base_url = db.lan_url()
    loopback_only = not bool(db.lan_ip())
    custom_domain = db.active_lan_domain() if not loopback_only else ""
    if item is None:
        return LanCertInfo(
            available=False,
            loopback_only=loopback_only,
            setup_url=f"{base_url}/cert",
            trusted_domain=custom_domain,
        )
    return LanCertInfo(
        available=True,
        loopback_only=loopback_only,
        subject=item.subject,
        not_before=item.not_before,
        not_after=item.not_after,
        sha256=item.sha256,
        fingerprint=item.fingerprint,
        short_code=item.short_code,
        setup_url=f"{base_url}/cert",
        qr_url="/api/lan-cert/qr.png",
        mobileconfig_url="/cert/bugpilot-root-ca.mobileconfig",
        crt_url="/cert/bugpilot-root-ca.crt",
        cer_url="/cert/bugpilot-root-ca.cer",
        mac_command=cert.mac_trust_command(base_url, item.sha256),
        windows_command=cert.windows_trust_command(base_url, item.sha256),
        linux_command=cert.linux_trust_command(base_url, item.sha256),
        trusted_domain=custom_domain,
    )


@router.get("/lan-cert/qr.png")
def lan_cert_qr(request: Request, ctx: ReadCtx) -> Response:
    """QR code pointing to the LAN root CA setup guide (`https://<lan_ip>:<port>/cert`)."""
    del ctx
    if request.app.state.external:
        raise HTTPException(404, "外网入口不需要安装局域网根证书")
    if cert.load_root_cert() is None:
        raise HTTPException(404, "局域网根证书尚未生成")
    return Response(
        cert.qr_png(db.lan_cert_url()),
        media_type="image/png",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/runs")
def history(ctx: Ctx) -> list[Run]:
    visible = {r["id"] for r in ctx.visible()}
    return [
        db.run_view(r)
        for r in ctx.conn.execute(
            "SELECT r.*, b.platform, a.run_id IS NOT NULL AND a.removed_at='' AS apk, "
            "i.run_id IS NOT NULL AND i.removed_at='' AS ipa "
            "FROM runs r LEFT JOIN build_runs b ON b.run_id=r.id "
            "LEFT JOIN apks a ON a.run_id=r.id "
            "LEFT JOIN ipas i ON i.run_id=r.id "
            "ORDER BY r.id DESC"
        )
        if r["project_id"] in visible
    ]


def _agent_plugin_meta(request: Request, conn: sqlite3.Connection) -> AgentPluginInfo:
    if request.app.state.external:
        cf = db.cloud(conn)
        host = cf.hostname if cf else (request.url.hostname or "")
        base_url = f"https://{host}" if host else ""
        return AgentPluginInfo(
            entry="external",
            mcp_url=f"{base_url}/api/mcp" if base_url else "/api/mcp",
            base_url=base_url,
            loopback_only=False,
            trusted_cert=True,
            ca_available=False,
            ca_setup_url="",
        )
    ip = db.lan_ip()
    custom = db.active_lan_domain() if ip else ""
    loopback_only = not bool(ip)
    base_url = db.lan_url() if ip else f"http://127.0.0.1:{db.api_port()}"
    root = cert.load_root_cert() if ip and not custom else None
    ca_available = root is not None
    return AgentPluginInfo(
        entry="lan",
        mcp_url=f"{base_url}/api/mcp",
        base_url=base_url,
        loopback_only=loopback_only,
        trusted_cert=bool(custom),
        ca_available=ca_available,
        ca_setup_url=f"{db.lan_url()}/cert" if ca_available else "",
    )


@router.get("/agent-plugin")
def agent_plugin_info(request: Request, ctx: ReadCtx) -> AgentPluginInfo:
    """Return Agent Plugin / MCP endpoint metadata for the current entry."""
    return _agent_plugin_meta(request, ctx.conn)


@router.get("/agent-plugin.zip", include_in_schema=False)
def download_agent_plugin_zip(request: Request, ctx: ReadCtx) -> Response:
    """Download a desensitized cross-platform BugPilot Agent Plugin bundle (.zip)."""
    from . import agent_connect

    meta = _agent_plugin_meta(request, ctx.conn)
    root_pem: bytes | None = None
    if (
        not request.app.state.external
        and not meta.trusted_cert
        and not meta.loopback_only
    ):
        root = cert.load_root_cert()
        if root is not None:
            root_pem = root.pem_bytes
    archive = agent_connect.build_portable_plugin_zip(
        meta.base_url, root_cert_pem=root_pem
    )
    return Response(
        archive,
        media_type="application/zip",
        headers={
            "Content-Disposition": 'attachment; filename="bugpilot-agent-plugin.zip"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/mcp", include_in_schema=False)
@router.delete("/mcp", include_in_schema=False)
def mcp_method_not_allowed() -> Response:
    """Stateless Streamable HTTP MCP endpoint does not open standalone GET SSE or DELETE sessions."""
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("/mcp", include_in_schema=False)
async def mcp_endpoint(request: Request, background_tasks: BackgroundTasks) -> Response:
    """Stateless Streamable HTTP MCP (JSON-RPC 2.0) authenticated strictly via Bearer invite code."""
    from . import mcp_server

    raw = await request.body()
    return await run_in_threadpool(
        mcp_server.handle_http_request, request, raw, background_tasks
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    upgrading = db.maintenance()
    if not upgrading:
        db.setup()
    warm_agents = getattr(app.state, "warm_agents", False) and not app.state.preview_id
    stop_agents_refresh = None

    async def warm_after_upgrade():
        nonlocal stop_agents_refresh
        while db.maintenance():
            await asyncio.sleep(0.5)
        if warm_agents:
            stop_agents_refresh = agents.start_background_refresh()

    task = None
    if upgrading or warm_agents:
        task = asyncio.create_task(warm_after_upgrade())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
        if stop_agents_refresh is not None:
            stop_agents_refresh()


def create_app(entry: str = "lan", *, warm_agents: bool = False) -> FastAPI:
    if entry not in {"lan", "external"}:
        raise ValueError("未知入口")
    app = FastAPI(
        title="BugPilot",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        separate_input_output_schemas=False,
    )
    app.state.external = entry == "external"
    app.state.warm_agents = warm_agents
    app.state.preview_id = os.getenv("BUGPILOT_PREVIEW_ID", "")
    app.state.preview_commit = os.getenv("BUGPILOT_PREVIEW_COMMIT", "")

    @app.middleware("http")
    async def guard(request: Request, call_next) -> Response:
        if db.maintenance():
            if request.url.path != "/healthz" or request.method != "GET":
                return JSONResponse({"detail": "升级维护中，请稍后重试"}, 503)
            if app.state.external:
                return Response(status_code=403)
        return await security.guard(request, call_next)

    app.include_router(router)
    web = Path(
        os.getenv("BUGPILOT_WEB", Path(__file__).resolve().parents[2] / "web/dist")
    )
    app.mount(
        "/assets", StaticFiles(directory=web / "assets", check_dir=False), name="assets"
    )

    @app.get("/healthz", include_in_schema=False)
    def health() -> dict[str, str]:
        value = {"service": "bugpilot", "version": __version__}
        if db.maintenance():
            value["release"] = db.RELEASE.name
        if app.state.preview_id:
            value.update(
                preview_id=app.state.preview_id,
                preview_commit=app.state.preview_commit,
            )
        return value

    def _require_lan_cert() -> cert.RootCert:
        if app.state.external:
            raise HTTPException(404, "不存在该资源")
        item = cert.load_root_cert()
        if item is None:
            raise HTTPException(404, "局域网根证书尚未生成")
        return item

    @app.get("/cert", include_in_schema=False)
    def cert_guide() -> Response:
        if app.state.external:
            raise HTTPException(404, "不存在该资源")
        item = cert.load_root_cert()
        custom_domain = db.active_lan_domain() if db.lan_ip() else ""
        return Response(
            cert.render_setup_html(
                item, base_url=db.lan_url(), trusted_domain=custom_domain
            ),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/cert/setup.js", include_in_schema=False)
    def cert_setup_js() -> Response:
        if app.state.external:
            raise HTTPException(404, "不存在该资源")
        return Response(
            cert.render_setup_js(),
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/cert/bugpilot-root-ca.mobileconfig", include_in_schema=False)
    def cert_mobileconfig() -> Response:
        item = _require_lan_cert()
        label = db.lan_ip() or db.lan_host()
        return Response(
            cert.build_mobileconfig(item, lan_label=label),
            media_type="application/x-apple-aspen-config",
            headers={
                "Content-Disposition": 'attachment; filename="bugpilot-root-ca.mobileconfig"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/cert/bugpilot-root-ca.crt", include_in_schema=False)
    def cert_crt() -> Response:
        item = _require_lan_cert()
        return Response(
            item.pem_bytes,
            media_type="application/x-x509-ca-cert",
            headers={
                "Content-Disposition": 'attachment; filename="bugpilot-root-ca.crt"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/cert/bugpilot-root-ca.cer", include_in_schema=False)
    def cert_cer() -> Response:
        item = _require_lan_cert()
        return Response(
            item.der_bytes,
            media_type="application/pkix-cert",
            headers={
                "Content-Disposition": 'attachment; filename="bugpilot-root-ca.cer"',
                "Cache-Control": "no-store",
            },
        )

    @app.get("/install/page.js", include_in_schema=False)
    def install_landing_js() -> Response:
        if app.state.external:
            raise HTTPException(404, "不存在该资源")
        return Response(
            install_page.render_page_js(),
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/install/{token}", include_in_schema=False)
    def install_landing_page(token: str, request: Request) -> Response:
        if app.state.external:
            raise HTTPException(404, "不存在该资源")
        with db.connect(write=False) as conn:
            pkg = install_page.resolve_token(conn, token)
        if pkg is None:
            return Response(
                install_page.render_expired_html(),
                status_code=410,
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "private, no-store"},
            )
        try:
            https_base = _ota_https_base(request)
        except HTTPException:
            https_base = db.lan_url()
        from . import domain

        req_host = (request.url.hostname or "").lower()
        base_host = (urlparse(https_base).hostname or "").lower()
        trusted = domain.is_trusted_host(req_host) or domain.is_trusted_host(base_host)
        return Response(
            install_page.render_install_html(
                pkg,
                raw_token=token,
                https_base=https_base,
                trusted_cert=trusted,
            ),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "private, no-store"},
        )

    @app.get("/{path:path}", include_in_schema=False)
    def index(path: str) -> FileResponse:
        if path in {"icon.svg", "bugpilot-app-icon.png"} and (web / path).is_file():
            return FileResponse(web / path)
        if path.startswith("api/") or not (web / "index.html").is_file():
            raise HTTPException(404, "不存在该资源")
        return FileResponse(web / "index.html", headers={"Cache-Control": "no-cache"})

    return app
