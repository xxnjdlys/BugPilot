"""Authenticated operations shared by HTTP and MCP, within the caller's transaction."""

import base64
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import BackgroundTasks, HTTPException, Request

from . import cert, db, mergeback, notify, preview, repair, security, worker
from .models import (
    Bug,
    BuildPreview,
    Comment,
    InstallLink,
    InstallLinkRequest,
    ManualRun,
    MergeConflict,
    Preview,
    ProjectPreview,
    ProjectPreviewAction,
    Submission,
    Transition,
    User,
)
from .previews import android, install_page, ios, wechat
from .previews.shared import PreviewError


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


def request_run(pid: str, background_tasks: BackgroundTasks, ctx: Context) -> ManualRun:
    ctx.require_admin()
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise HTTPException(409, "隔离预览副本内不能运行修复")
    project = db.project(ctx.conn, ctx.require(pid), admin=True)
    if project.blockers:
        raise HTTPException(
            409, "存在预检阻塞项，暂不能手动运行：" + "；".join(project.blockers)
        )
    queued = ctx.conn.execute(
        "SELECT 1 FROM run_requests WHERE project_id=?", (pid,)
    ).fetchone()
    if not queued and not project.counts.get("pending"):
        raise HTTPException(409, "没有待处理的 Bug，无需运行")
    # The request survives a failed wake-up: scheduled workers also drain it.
    if worker.queue_request(ctx.conn, pid):
        background_tasks.add_task(worker.wake_requests)
    return ManualRun(queued=True)


def submit(
    pid: str,
    data: Submission,
    ctx: Context,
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


def comment(pid: str, number: int, data: Comment, ctx: Context) -> None:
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


def _release(
    ctx: Context,
    pid: str,
    number: int,
    data: Transition,
    current: Preview,
    uploaded_apk: list[BuildPreview],
    uploaded_ipa: list[BuildPreview],
    label: str,
) -> tuple[str, list[Path]]:
    """Bind the test version and replace packages atomically after revision checks."""
    packages: list[Path] = []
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
    return label, packages


def _authorize_merge(
    ctx: Context,
    pid: str,
    number: int,
    data: Transition,
    bug: Bug,
    current: Preview,
) -> tuple[int | None, str]:
    """Record the exact authorization before closing and stopping previews."""
    merge_id = None
    unmerged = ""
    merge_target = None
    merge_analysis = ""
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
        if not current._repository or not current.target_branch:
            raise HTTPException(409, "无法核对登记仓库或主分支，请检查仓库后重新确认")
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
            "INSERT INTO merge_authorizations(run_id,kind,repair_id,acceptance_id,repository,target_branch) "
            "VALUES(?,?,?,?,?,?)",
            (
                merge_id,
                "admin" if ctx.user.admin else "reporter",
                current.repair_run_id,
                current.acceptance_run_id,
                current._repository,
                current.target_branch,
            ),
        )
    return merge_id, unmerged


def merge_conflict(
    ctx: Context, pid: str, number: int, run_id: int, revision: str | None = None
) -> MergeConflict:
    ctx.require_admin()
    ctx.require(pid)
    try:
        return worker.conflict_plan(
            ctx.conn,
            pid,
            number,
            run_id,
            admin_id=ctx.user.id if revision else None,
            revision=revision,
        )
    except (ValueError, repair.RepairError) as exc:
        raise HTTPException(409, str(exc)) from exc
    except (OSError, subprocess.SubprocessError):
        raise HTTPException(409, "无法安全核对合入冲突，请人工检查") from None


def transition(
    pid: str,
    number: int,
    data: Transition,
    ctx: Context,
    background_tasks: BackgroundTasks,
) -> Bug:
    bug = ctx.bug(pid, number)
    action = data.action
    if action == "resolve_conflict":
        ctx.require_admin()
        if (
            data.model_fields_set != {"action", "expected_run_id", "expected_revision"}
            or not data.expected_run_id
            or not data.expected_revision
        ):
            raise HTTPException(422, "解决冲突只接受合入运行编号和预检版本")
        plan = merge_conflict(
            ctx, pid, number, data.expected_run_id, data.expected_revision
        )
        ctx.conn.execute(
            "UPDATE bugs SET status='pending',test_version='' WHERE project_id=? AND number=?",
            (pid, number),
        )
        ctx.event(
            pid,
            number,
            "resolve_conflict",
            f"已发起合入运行 #{plan.run_id} 的 AI 隔离冲突修复，复测通过前不更新原分支",
        )
        return ctx.bug(pid, number)
    if action == "cancel_merge":
        ctx.require_admin()
        if os.getenv("BUGPILOT_PREVIEW_ID") or bug.status != "closed":
            raise HTTPException(409, "只能在正式实例取消已关闭问题的等待合入")
        if data.model_fields_set - {"action", "expected_run_id", "text"}:
            raise HTTPException(422, "取消等待只接受合入运行编号和备注")
        message = "管理员已取消等待合入，修复分支保留，不再自动重试"
        changed = ctx.conn.execute(
            "UPDATE runs SET result='manual',error=?,finished_at=? WHERE project_id=? "
            "AND number=? AND id=? AND stage='merge' AND result='waiting'",
            (message, db.now(), pid, number, data.expected_run_id),
        ).rowcount
        if not changed:
            raise HTTPException(409, "等待合入的运行已变化，请刷新问题详情")
        ctx.conn.execute(
            "UPDATE merge_authorizations SET failure='cancelled' WHERE run_id=?",
            (data.expected_run_id,),
        )
        ctx.event(
            pid, number, "merge", message + (f"。{data.text}" if data.text else "")
        )
        return bug
    allowed, target, label = {
        "release": ({"modified"}, "retest", "提供测试版本"),
        "close": (
            {"pending", "modified", "retest", "more", "manual"},
            "closed",
            "确认修复，关闭 Bug" if bug.status == "retest" else "管理员关闭 Bug",
        ),
        "reopen": ({"retest"}, "pending", "复测未通过，重新处理"),
        "retry": ({"more", "manual"}, "pending", "重新加入修复队列"),
        "approve_repair": (
            {"manual"},
            "pending",
            "已确认风险，仅允许 AI 按当前问题内容修复一次，重新加入修复队列",
        ),
        "manual": ({"pending", "modified"}, "manual", "转交人工确认"),
        "more": ({"pending", "modified"}, "more", "请求补充信息"),
        "start_preview": ({"modified", "retest"}, "modified", "生成预览码"),
        "stop_preview": ({"modified", "retest"}, "modified", "停止预览"),
        "refresh_qr": ({"retest"}, "retest", "重新出码"),
    }[action]
    current = preview.view(ctx.conn, pid, number, ctx.user.id, admin=ctx.user.admin)
    refresh = None
    conflict = db.merge_repair(ctx.conn, pid, number)
    if conflict and action in {"close", "reopen", "release"}:
        abandon = (
            action == "close"
            and ctx.user.admin
            and not conflict["candidate"]
            and not data.merge
        )
        if not abandon:
            if action in {"close", "reopen"}:
                if ctx.user.id != bug.reporter_id:
                    raise HTTPException(403, "冲突修复须由原提报人复测确认")
                if (
                    bug.status != "retest"
                    or not current.acceptance_run_id
                    or data.expected_run_id != current.acceptance_run_id
                ):
                    raise HTTPException(409, "请重新核对本轮冲突修复的复测版本")
            else:
                ctx.require_admin()
            if (
                not current.commit
                or data.expected_revision != current.revision
                or conflict["candidate"] != current.commit
                or conflict["repository"] != current._repository
                or conflict["target_branch"] != current.target_branch
            ):
                raise HTTPException(409, "请重新核对本轮冲突修复的复测版本与目标")
            (item,) = json.loads(ctx.require(pid)["repos"])
            try:
                repo = mergeback.repository(item, current.branch)
                with tempfile.TemporaryDirectory() as home:
                    preview.validate_candidate(
                        ctx.conn,
                        pid,
                        number,
                        repo,
                        current.commit,
                        Path(home),
                    )
                    if action == "close" and (
                        data.merge or (not ctx.user.admin and current.merge_on_close)
                    ):
                        refresh = mergeback.retest_work(repo, Path(home), conflict)
            except (OSError, subprocess.SubprocessError, repair.RepairError):
                raise HTTPException(409, "无法核对最新基线，请重新检查") from None
            except PreviewError as exc:
                raise HTTPException(409, str(exc)) from exc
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
    if action == "approve_repair":
        ctx.require_admin()
        if (
            data.model_fields_set != {"action", "expected_revision"}
            or not data.expected_revision
        ):
            raise HTTPException(422, "风险确认只接受当前问题的确认版本")
        risk = worker.repair_risk(ctx.conn, pid, number)
        if not risk or risk.revision != data.expected_revision:
            raise HTTPException(
                409, "问题内容或拦截记录已变化，请刷新详情并重新确认风险"
            )
        ctx.conn.execute(
            "INSERT INTO repair_approvals(project_id,number,admin_id,revision) VALUES(?,?,?,?)",
            (pid, number, ctx.user.id, risk.revision),
        )
    elif "expected_revision" in data.model_fields_set and action not in {
        "release",
        "close",
        "reopen",
    }:
        raise HTTPException(422, "当前操作不接受修复版本")
    # 旧客户端可以继续执行不触发合入的关闭。绑定发布或排队合入必须
    # 回传确认时的版本，即使没有验收运行也不能只用 null 代表最新修复。
    needs_revision = (action == "release" and current.commit) or (
        action == "close"
        and (data.merge or (not ctx.user.admin and current.merge_on_close))
    )
    if (
        action != "approve_repair"
        and (needs_revision or "expected_revision" in data.model_fields_set)
        and data.expected_revision != current.revision
    ):
        raise HTTPException(
            409,
            "修复版本或合入目标已变化，或缺少确认版本。请刷新问题详情并重新确认（旧客户端请升级）",
        )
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
        label, packages = _release(
            ctx, pid, number, data, current, uploaded_apk, uploaded_ipa, label
        )
        version = data.version
    elif target == "pending":
        version = ""
    merge_id = None
    unmerged = ""
    if refresh:
        worker.queue_refresh(ctx.conn, pid, number, current.branch, refresh)
        target, version = "pending", ""
        label = "基线涉及本次修复的文件已更新，已排队重新生成复测版本"
    elif action == "close":
        merge_id, unmerged = _authorize_merge(ctx, pid, number, data, bug, current)
        if conflict:
            ctx.conn.execute(
                "UPDATE merge_repairs SET merge_id=? WHERE project_id=? AND number=?",
                (merge_id, pid, number),
            )
    elif conflict and target == "pending":
        ctx.conn.execute(
            "UPDATE merge_repairs SET run_id=NULL,candidate='',merge_id=NULL,feedback=feedback OR ? WHERE project_id=? AND number=?",
            (action == "reopen", pid, number),
        )
    if bug.status == "pending":
        ctx.conn.execute(
            "DELETE FROM repair_approvals WHERE project_id=? AND number=?",
            (pid, number),
        )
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
        outcome = (
            "基线已更新" if refresh else ("已关闭" if action == "close" else "已打回")
        )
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
    ctx.event(
        pid,
        number,
        "merge" if refresh else action,
        label + (f"：{data.text}" if data.text else ""),
    )
    notify_event = {
        "release": "bug.released",
        "close": None if refresh else "bug.closed",
        "reopen": "bug.reopened",
        "manual": "repair.manual",
        "more": "repair.more",
    }.get(action)
    if action in {"retry", "approve_repair"}:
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


def project_preview_action(
    pid: str,
    data: ProjectPreviewAction,
    ctx: Context,
    background_tasks: BackgroundTasks,
) -> ProjectPreview:
    admin = ctx.user.admin
    if data.action != "refresh_qr" or data.platform != "wechat":
        ctx.require_admin()
    project = ctx.require(pid)
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise HTTPException(409, "隔离预览副本内不能操作项目预览")
    current = preview.project_view(
        ctx.conn, project, admin=admin, include_progress=True
    )
    entry = next((p for p in current.platforms if p.platform == data.platform), None)
    if not entry or entry.run_id != data.expected_run_id:
        raise HTTPException(409, "预览运行已变化，请刷新后重试")
    if (
        data.action == "stop"
        and data.expected_status is not None
        and entry.status != data.expected_status
    ):
        raise HTTPException(409, "预览状态已变化，请核对后重新确认")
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
        if builder is not wechat or entry.status != "ready" or not entry.wechat:
            raise HTTPException(409, "仅微信小程序就绪后可以刷新预览码")
        if entry.wechat.target != "test" or entry.wechat.origin != "manual":
            raise HTTPException(403, "项目预览仅可刷新手动生成的微信测试码")
        if entry.source_current is not True:
            raise HTTPException(409, "主分支已变化，请重新构建小程序后出码")
        reason = wechat.request_refresh(
            ctx.conn, pid, None, rid, admin=admin, project_member_id=ctx.user.id
        )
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
    return preview.project_view(ctx.conn, project, admin=admin, include_progress=True)


def stop_wechat(
    ctx: Context, pid: str, number: int | None, run_id: int, outcome: str
) -> None:
    """Inside the caller's write transaction: stop the run, clear refresh flag, keep the audit trail."""
    ctx.conn.execute(
        "UPDATE runs SET result='stopped',finished_at=? WHERE id=? "
        "AND result IN ('queued','building','uploading','ready')",
        (db.now(), run_id),
    )
    wechat.release_slot(ctx.conn, run_id)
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


def create_install_link(
    pid: str,
    run_id: int,
    request: Request,
    ctx: Context,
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
