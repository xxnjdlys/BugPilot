import asyncio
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
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import (
    __version__,
    agents,
    attachments,
    cert,
    db,
    detect,
    lists,
    notify,
    operations,
    pi_agent,
    preview,
    project_views,
    projects,
    runlog,
    security,
)
from .attachments import clean_image_bytes as clean_image_bytes
from .models import (
    AgentPluginInfo,
    AgentSettings,
    AgentUpdate,
    ApkUpload,
    Bug,
    BugPage,
    Cloudflare,
    Comment,
    DescriptionDraft,
    DescriptionRequest,
    Detail,
    InstallLink,
    InstallLinkRequest,
    Invite,
    InviteResult,
    IpaOtaLink,
    IpaUpload,
    LanCertInfo,
    Login,
    MainBranch,
    ManualRun,
    MergeConflict,
    MemberNotifyUpdate,
    MeWecomStatus,
    NotifyStatus,
    NotifyTestRequest,
    NotifyTestResult,
    NotifyUpdate,
    ProfileUpdate,
    Project,
    ProjectPreview,
    ProjectPreviewAction,
    Repo,
    Run,
    RunPage,
    ScanSchedule,
    Settings,
    StatusFilter,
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
from .operations import Context
from .operations import _platform as _platform
from .previews import android, install_page, ios, static, wechat
from .previews.shared import PreviewError

router = APIRouter(prefix="/api")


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
    security.check_auth_rate_limit("login", request)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM users u WHERE code_hash=? AND (admin=1 OR EXISTS ("
            "SELECT 1 FROM members m JOIN projects p ON p.id=m.project_id "
            "WHERE m.user_id=u.id AND (?='lan' OR p.access='both')))",
            (db.digest(data.code), entry),
        ).fetchone()
    if not row:
        security.record_auth_failure("login", request)
        raise HTTPException(401, "邀请码无效或不适用于当前入口")
    user = User.model_validate(dict(row)).model_copy(
        update={
            "preview": bool(os.getenv("BUGPILOT_PREVIEW_ID")),
            "entry": entry,
        }
    )
    try:
        security.require_identity(request, user.email, user.admin)
    except HTTPException:
        security.record_auth_failure("login", request)
        raise
    with db.connect(write=True) as conn:
        confirmed = conn.execute(
            "SELECT 1 FROM users u WHERE id=? AND code_hash=? AND (admin=1 OR EXISTS ("
            "SELECT 1 FROM members m JOIN projects p ON p.id=m.project_id "
            "WHERE m.user_id=u.id AND (?='lan' OR p.access='both')))",
            (user.id, db.digest(data.code), entry),
        ).fetchone()
        if not confirmed:
            security.record_auth_failure("login", request)
            raise HTTPException(401, "邀请码无效或不适用于当前入口")
        conn.execute("DELETE FROM sessions WHERE expires<=?", (time.time(),))
        conn.execute(
            "INSERT INTO sessions VALUES(?,?,?,?)",
            (db.digest(token), user.id, entry, int(time.time()) + lifetime),
        )
    security.clear_auth_rate_limit("login", request)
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
    return project_views.list_projects(ctx)


@router.get("/projects/{pid}")
def get_project(pid: str, ctx: Ctx) -> Project:
    return project_views.project(ctx.conn, ctx.require(pid), admin=ctx.user.admin)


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
    return project_views.scan_schedule(ctx)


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
            notify.set_user_wecom(ctx.conn, row["id"], uid, name)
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
def upload_bot_qr(file: UploadFile, request: Request) -> NotifyStatus:
    with db.connect() as conn:
        initial = Context(conn, request)
        initial.require_admin()
    raw = file.file.read(notify._BOT_QR_MAX_BYTES + 1)
    try:
        encoded = notify.encode_bot_qr(raw)
    except notify.NotifyError as exc:
        raise HTTPException(400, str(exc)) from exc
    with db.connect(write=True) as conn:
        ctx = Context(conn, request)
        ctx.require_admin()
        if initial.user.id != ctx.user.id:
            raise HTTPException(409, "登录身份已变化，请重新上传")
        notify.save_bot_qr(encoded)
        return notify.status(conn, probe=False)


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
            if data.repo_paths is not None or data.main_branch is not None:
                projects.ensure_idle(ctx.conn, pid, new_repos=payload)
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
            "SELECT wecom_chatid, wecom_chat_name FROM project_notify WHERE project_id=?",
            (pid,),
        ).fetchone()
        notify_events_json = None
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
            if (
                data.wechat_auto_preview
                and data.wechat_expected_placeholder is not None
                and data.wechat_expected_placeholder != wechat.placeholder()
            ):
                raise ValueError("微信出码模式已变化，请刷新后重新确认自动出码")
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
        notify.set_project_notify(
            ctx.conn, pid, wecom_chatid, wecom_chat_name, notify_events_json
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
    return operations.request_run(pid, background_tasks, ctx)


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
        uid = saved["id"]
        # 全部撤权后再邀请沿用提报身份，不能让旧登录码或 MCP 凭据复活。
        if not projects.grants(conn, uid):
            return uid, _rotate_code(conn, uid)
        return uid, saved["code"]
    code = db.member_code()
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
            notify.set_user_wecom(conn, uid, data.wecom_userid, data.wecom_name)
        db.prune_install_tokens(conn, uid)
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
    notify.set_user_wecom(ctx.conn, uid, data.wecom_userid, name)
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
    before = projects.grants(ctx.conn, uid)
    if pid not in before:
        raise HTTPException(404, "成员不存在")
    projects.set_grants(ctx.conn, uid, before, before - {pid}, scope=pid)


def _rotate_code(conn: sqlite3.Connection, uid: int) -> str:
    code = db.member_code()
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
        code = db.member_code()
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
        db.prune_install_tokens(conn, uid)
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
    after = {project["id"] for project in selected}
    projects.set_grants(ctx.conn, uid, projects.grants(ctx.conn, uid), after)
    return TeamMember(**dict(row), projects=sorted(after))


@router.delete("/team/members/{uid}")
def team_remove(uid: int, ctx: Ctx) -> None:
    ctx.require_admin()
    _member_row(ctx.conn, uid)
    projects.set_grants(ctx.conn, uid, projects.grants(ctx.conn, uid), set())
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


@router.get("/bugs")
def bug_page(
    ctx: Ctx,
    project_id: str | None = None,
    status: StatusFilter = "",
    priority: Annotated[int | None, Query(ge=0, le=3)] = None,
    reporter_id: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    q: Annotated[str, Query(max_length=12000)] = "",
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
    cursor: Annotated[str, Query(max_length=512)] = "",
) -> BugPage:
    return lists.bugs(
        ctx,
        project_id=project_id,
        status=status,
        priority=priority,
        reporter_id=reporter_id,
        q=q,
        limit=limit,
        page=page,
        cursor=cursor,
    )


@router.get("/projects/{pid}/bugs")
def list_bugs(pid: str, ctx: Ctx) -> list[Bug]:
    ctx.require(pid)
    rows = ctx.conn.execute(
        "SELECT * FROM bugs WHERE project_id=? ORDER BY updated_at DESC, number DESC",
        (pid,),
    )
    return [Bug.model_validate(dict(r)) for r in rows]


def _description_profile(
    pid: str, request: Request, ctx: Context
) -> agents.Profile | None:
    ctx.require(pid)
    if request.app.state.preview_id:
        return None
    try:
        return agents.description_profile(ctx.conn)
    except agents.Unavailable:
        return None


@router.get("/projects/{pid}/description-assist")
def description_provider(pid: str, request: Request, ctx: ReadCtx) -> str | None:
    """Only disclose the draft recipient to project members, never the Agents catalogue."""
    profile = _description_profile(pid, request, ctx)
    return profile.provider if profile else None


@router.post("/projects/{pid}/description-assist")
def assist_description(
    pid: str, data: DescriptionRequest, request: Request, ctx: ReadCtx
) -> DescriptionDraft:
    profile = _description_profile(pid, request, ctx)
    if not profile:
        raise HTTPException(409, "AI 整理暂不可用，请联系管理员检查项目和模型设置。")
    if profile.provider != data.provider:
        raise HTTPException(409, "整理服务商已变更，请核对新的服务商后重试。")
    if runlog.contains_credential(data.description):
        raise HTTPException(422, "描述中可能包含凭据，请先脱敏。未发送给模型。")
    try:
        runtime = agents.resolve(profile.id, thinking_level="off")
        return pi_agent.draft_description(runtime, data.description)
    except agents.Unavailable as exc:
        raise HTTPException(409, "整理模型暂不可用，请稍后重试。") from exc
    except TimeoutError:
        raise HTTPException(504, "整理超时，可以重试或直接使用原文。") from None
    except (OSError, ValueError):
        raise HTTPException(502, "未能整理描述，可以重试或直接使用原文。") from None


@router.post("/projects/{pid}/bugs")
def submit(
    pid: str,
    data: Submission,
    ctx: Ctx,
    background_tasks: BackgroundTasks,
    uploading: bool = False,
) -> Bug:
    return operations.submit(pid, data, ctx, background_tasks, uploading)


@router.get("/projects/{pid}/bugs/{number}")
def detail(pid: str, number: int, ctx: Ctx) -> Detail:
    return project_views.detail(pid, number, ctx)


@router.post("/projects/{pid}/bugs/{number}/comments")
def comment(pid: str, number: int, data: Comment, ctx: Ctx) -> None:
    return operations.comment(pid, number, data, ctx)


@router.get("/projects/{pid}/bugs/{number}/merge-conflict")
def merge_conflict(pid: str, number: int, run_id: int, ctx: ReadCtx) -> MergeConflict:
    return operations.merge_conflict(ctx, pid, number, run_id)


@router.post("/projects/{pid}/bugs/{number}/transition")
def transition(
    pid: str,
    number: int,
    data: Transition,
    ctx: Ctx,
    background_tasks: BackgroundTasks,
) -> Bug:
    return operations.transition(pid, number, data, ctx, background_tasks)


@router.get("/projects/{pid}/preview")
def project_preview(
    pid: str, ctx: ReadCtx, include_progress: bool = False
) -> ProjectPreview:
    return project_views.project_preview(pid, ctx, include_progress=include_progress)


@router.post("/projects/{pid}/preview")
def project_preview_action(
    pid: str, data: ProjectPreviewAction, ctx: Ctx, background_tasks: BackgroundTasks
) -> ProjectPreview:
    return operations.project_preview_action(pid, data, ctx, background_tasks)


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
    """Admins get a scrubbed preview log tail. Members get a summary of a visible
    current project preview only. Repair logs stay on the Mac."""
    return project_views.run_log(pid, run_id, ctx)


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


async def _stage_package(
    pid: str,
    request: Request,
    uid: int,
    all_repos: list[str],
    builder,
    limit: int,
) -> dict:
    """Read and inspect outside SQLite. Recheck identity, scope and registration before staging."""
    handle, name = tempfile.mkstemp(
        prefix="upload-", suffix=".part", dir=builder.root()
    )
    path = Path(name)
    partial = os.fstat(handle)
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(handle, "wb") as out:
            async for chunk in request.stream():
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, "安装包超过 512 MiB")
                digest.update(chunk)
                out.write(chunk)
        if not size:
            raise HTTPException(422, "没有收到安装包")

        def verify() -> dict:
            if not os.path.samestat(path.lstat(), partial):
                raise PreviewError("安装包暂存文件已变化，请重新上传")
            info = builder.inspect(path, all_repos)
            with db.connect(write=True) as conn:
                current = Context(conn, request)
                current.require_admin()
                current.require(pid)
                if current.user.id != uid or set(wechat._registered(conn)) != set(
                    all_repos
                ):
                    raise HTTPException(409, "上传身份或登记仓库已变化，请重新上传")
                if not os.path.samestat(path.lstat(), partial):
                    raise PreviewError("安装包暂存文件已变化，请重新上传")
                builder.sweep(conn)
                return builder.stage(
                    conn,
                    pid,
                    uid,
                    path,
                    size=size,
                    sha256=digest.hexdigest(),
                    repos=all_repos,
                    info=info,
                )

        return await run_in_threadpool(verify)
    except PreviewError as exc:
        raise HTTPException(422, str(exc)) from exc
    finally:
        db.unlink_owned(path, partial)


@router.post("/projects/{pid}/apk")
async def package_upload(pid: str, request: Request) -> ApkUpload:
    """Stage one APK for a later release after offline sandbox verification. Admins only."""
    with db.connect() as conn:
        ctx = Context(conn, request)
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
    return await _stage_package(
        pid, request, ctx.user.id, all_repos, android, android.MAX_APK
    )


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
async def ipa_upload(pid: str, request: Request) -> IpaUpload:
    """Stage one signed `.ipa` for a later release after offline sandbox verification. Admins only."""
    with db.connect() as conn:
        ctx = Context(conn, request)
        ctx.require_admin()
        ctx.require(pid)
        cfg = ios.config(ctx.conn, pid)
        if not ios.is_configured(cfg):
            raise HTTPException(
                409,
                "项目未登记 iOS 预览，请先在 Mac 上用命令行登记 Bundle ID 与签名证书",
            )
        if not cfg["cert_sha256"]:
            raise HTTPException(
                422, "项目未登记签名证书指纹，请先在 Mac 上用 bugpilot ios set 登记"
            )
        all_repos = wechat._registered(ctx.conn)
    uploaded = await _stage_package(
        pid, request, ctx.user.id, all_repos, ios, ios.MAX_IPA
    )
    return IpaUpload.model_validate(uploaded)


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


@router.post("/projects/{pid}/bugs/{number}/attachments")
def upload(pid: str, number: int, file: UploadFile, request: Request) -> dict[str, int]:
    def read() -> bytes:
        if not file.size or file.size > 10 * 1024 * 1024:
            raise HTTPException(413, "每张截图须在 10 MiB 内")
        return file.file.read(10 * 1024 * 1024 + 1)

    with attachments.upload(request, pid, number, read) as (_, aid):
        return {"id": aid}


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


@router.post("/projects/{pid}/runs/{run_id}/install-link")
def create_install_link(
    pid: str,
    run_id: int,
    request: Request,
    ctx: Ctx,
    data: InstallLinkRequest | None = None,
) -> InstallLink:
    """Issue a 30-minute read-only LAN direct-install link and inline PNG QR code."""
    return operations.create_install_link(pid, run_id, request, ctx, data)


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
        linux_command=cert.linux_trust_command(base_url, item.pem_sha256),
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
    return lists.history(ctx)


@router.get("/runs/page")
def run_page(
    ctx: Ctx,
    project_id: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
) -> RunPage:
    return lists.runs(ctx, project_id=project_id, limit=limit, before=before)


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
        attachments.recover()
    warm_agents = getattr(app.state, "warm_agents", False) and not app.state.preview_id
    stop_agents_refresh = None

    async def warm_after_upgrade():
        nonlocal stop_agents_refresh
        while db.maintenance():
            await asyncio.sleep(0.5)
        if upgrading:
            # The installer ran setup while HTTP writes were still blocked.
            await run_in_threadpool(attachments.recover)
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
    def health(request: Request) -> dict[str, str]:
        value = {"service": "bugpilot", "version": __version__}
        if db.maintenance() or (
            request.headers.get("X-BugPilot-Expected-Release") == db.RELEASE.name
            and db.RELEASE.parent == db.home() / "versions"
        ):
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
