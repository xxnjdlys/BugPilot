"""Zero-dependency Model Context Protocol (MCP) server for BugPilot.

Supports both:
- Stateless Streamable HTTP (`POST /api/mcp`), authenticated strictly via
  `Authorization: Bearer <invite_code>` (never ambient browser cookies).
- Local `stdio` (`bugpilot mcp`), which answers handshake/discovery locally and
  forwards `tools/call` to the local service (automatically loading the admin invite
  code from the `0700` SQLite data root in memory when targeting loopback, so no
  plaintext credential needs to be stored in IDE `mcp_config.json` files) or to a
  configured remote `BUGPILOT_URL`.

Host-only repository onboarding and diagnostic commands (`inspect`, `init`, `guide`,
`doctor`, signing registration) are intentionally excluded from MCP and remain confined
to the local trusted CLI + `bugpilot-onboard` Skill.
"""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import os
import ssl
import sys
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import (
    HTTPSHandler,
    ProxyHandler,
    build_opener,
)
from urllib.request import (
    Request as UrlRequest,
)

from fastapi import BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import (
    __version__,
    attachments,
    db,
    lists,
    operations,
    project_views,
    security,
    worker,
)
from .models import (
    Comment,
    InstallLinkRequest,
    Platform,
    ProjectPlatform,
    StatusFilter,
    Submission,
    Transition,
    WechatTarget,
)

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-03-26"
SERVER_INSTRUCTIONS = (
    "BugPilot 多项目问题管理与隔离 Agent 自动修复协同工具。"
    "1) 提报问题或上传截图前，请提醒用户确认不含真实密钥或隐私数据；"
    "2) 管理员提报后可设 run_now=true 或调用 bugpilot_trigger_run 请求后台修复，入队后等待执行；"
    "3) 发布、关闭或打回前请先用 bugpilot_get_bug 核对修复和目标，传入 preview.revision 作为 expected_revision。关闭或打回还需原样传入 preview.acceptance_run_id 作为 expected_run_id（包括 null）。遇到冲突须重新确认。"
)
_MAX_LOCAL_IMAGE = 10 * 1024 * 1024


class _ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ListProjectsArgs(_ToolInput):
    pass


class ListBugsArgs(_ToolInput):
    project_id: str = Field(
        default="",
        max_length=32,
        description="项目编号（如 P0001）；留空则跨当前身份可见的全部项目查询",
    )
    status: StatusFilter = Field(
        default="",
        description="可选按状态筛选：open 未关闭（排除已关闭）、pending 待处理、fixing 修复中、modified 已修改、retest 待复测、closed 已关闭、more 待补充、manual 待人工确认",
    )
    priority: Literal[0, 1, 2, 3] | None = Field(
        default=None,
        description="可选按优先级筛选：0 紧急(P0)、1 高(P1)、2 中(P2)、3 低(P3)",
    )
    q: str = Field(
        default="",
        max_length=200,
        description="可选关键词搜索（匹配编号、描述、模块、版本或提交）",
    )
    limit: Annotated[int, Field(ge=1, le=100)] = Field(
        default=20, description="最多返回条数（1–100，默认 20）"
    )
    cursor: str = Field(
        default="",
        max_length=512,
        description="续查时保持筛选条件不变，传入上一页的 next_cursor",
    )


class GetBugArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    number: Annotated[int, Field(ge=1)] = Field(description="问题单内编号（正整数）")
    max_events: Annotated[int, Field(ge=1, le=500)] | None = Field(
        default=None,
        description="可选，仅返回最近 N 条时间线事件，避免超长工单占用过多上下文",
    )
    max_runs: Annotated[int, Field(ge=1, le=100)] | None = Field(
        default=None,
        description="可选，仅返回最近 N 条运行记录，避免多轮复测记录占用过多上下文",
    )


class SubmitBugArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="目标项目编号（如 P0001）"
    )
    description: str = Field(
        min_length=1,
        max_length=12000,
        description=(
            "问题现象与核心报错描述（必填）。若当前对话或本地工作区已知对应页面路由/URL、精确界面文案、"
            "组件路径或图标/样式资源文件名，请顺手写上一句定位线索（勿含密钥），可帮后台隔离 Pi 省去 10+ 轮搜索"
        ),
    )
    priority: Literal[0, 1, 2, 3] = Field(
        default=2, description="优先级：0 紧急(P0)、1 高(P1)、2 中(P2，默认)、3 低(P3)"
    )
    module: str = Field(
        default="",
        max_length=160,
        description="所属功能模块、页面路由或组件/资源标识（可选，如 /settings 或 TopBar）",
    )
    device: str = Field(
        default="", max_length=160, description="复现设备、系统或浏览器环境（可选）"
    )
    version: str = Field(
        default="", max_length=160, description="复现版本号或提交标识（可选）"
    )
    steps: str = Field(default="", max_length=12000, description="复现步骤（可选）")
    expected: str = Field(default="", max_length=12000, description="期望结果（可选）")
    has_attachments: bool = Field(
        default=False,
        description="是否随后要上传截图；为 true 时先暂置待补充（more），传完最后一张图调用 bugpilot_upload_attachment(finalize=true) 后入队",
    )
    run_now: bool = Field(
        default=False,
        description="管理员可用：当 has_attachments=false 时，提报成功后请求后台修复，无需等到下轮定时扫描",
    )


class UploadAttachmentArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    number: Annotated[int, Field(ge=1)] = Field(description="问题单内编号")
    file_path: str = Field(
        default="",
        max_length=2048,
        description="调用端电脑上的本地截图路径（PNG/JPEG/WebP，≤10 MiB）；通过本机 stdio 或随包桥接器连接时自动读取并编码上传",
    )
    image_base64: str = Field(
        default="",
        max_length=15_000_000,
        description="截图的 Base64 编码内容（直连远程 HTTP MCP 时使用，支持带或不带 data:image/...;base64, 前缀）",
    )
    finalize: bool = Field(
        default=True,
        description="是否为最后一张待传截图；为 true 且当前问题处于上传暂挂（more）状态时自动转入待处理（pending）队列",
    )
    run_now: bool = Field(
        default=False,
        description="管理员可用：finalize=true 入队后是否请求后台处理修复队列",
    )


class AddCommentArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    number: Annotated[int, Field(ge=1)] = Field(description="问题单内编号")
    text: str = Field(
        min_length=1, max_length=12000, description="评论正文或补充排查信息"
    )


class TriggerRunArgs(_ToolInput):
    project_id: str = Field(
        min_length=1,
        max_length=32,
        description="要请求修复的项目编号（仅管理员可用）",
    )


class TransitionBugArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    number: Annotated[int, Field(ge=1)] = Field(description="问题单内编号")
    action: Literal[
        "close",
        "cancel_merge",
        "reopen",
        "retry",
        "release",
        "manual",
        "more",
        "start_preview",
        "stop_preview",
        "refresh_qr",
    ] = Field(
        description=(
            "流转或预览动作：close 关闭问题（管理员默认不合入本地主分支，传 merge=true 可合入；成员待复测关闭按项目自动合入设置）、"
            "cancel_merge 管理员取消等待合入、reopen 复测未通过打回重修、retry 补充完毕重新排队、release 发布复测版本、"
            "manual 转人工确认、more 请求补充信息、start_preview 启动或重建隔离预览、"
            "stop_preview 停止预览、refresh_qr 刷新微信二维码"
        )
    )
    text: str = Field(
        default="",
        max_length=12000,
        description="可选说明（如打回的具体未修复原因、关闭备注）",
    )
    version: str = Field(
        default="",
        max_length=160,
        description="仅 action=release 时必填的测试版本标识",
    )
    expected_run_id: int | None = Field(
        default=None,
        gt=0,
        strict=True,
        description="乐观锁运行编号：close/reopen 时传 preview.acceptance_run_id（保留 null），cancel_merge 传等待中的合入运行 id；停止/重建/刷码预览时传对应端的 run_id",
    )
    expected_revision: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="发布复测、关闭或打回时传入核对过的 preview.revision。冲突后重新读取并请用户确认",
    )
    platform: ProjectPlatform | None = Field(
        default=None,
        description="可选预览端：static（网页静态预览）、wechat、android 或 ios（多端项目启动或停止预览时指定）",
    )
    target: WechatTarget | None = Field(
        default=None,
        description="仅微信预览 start_preview 可选：test（默认测试构建）或 prod",
    )
    merge: bool | None = Field(
        default=None,
        strict=True,
        description=(
            "仅管理员执行 action=close 时可选：是否将单仓库唯一修复提交排入本地主分支合入队列"
            "（默认不合入；传 true 时合入本地主分支，不推送不部署；普通成员不可传入）"
        ),
    )


class ProjectPreviewArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    action: Literal["view", "start", "stop", "refresh_qr"] = Field(
        default="view",
        description="view 查看主分支各端项目预览状态（成员可用）；start/stop/refresh_qr 操作主分支预览（仅管理员）",
    )
    platform: ProjectPlatform | None = Field(
        default=None,
        description="start/stop/refresh_qr 时必填的目标端：static、wechat、android 或 ios",
    )
    expected_run_id: Annotated[int | None, Field(gt=0)] = Field(
        default=None,
        description="start/stop/refresh_qr 时传入当前该端的 run_id（首次无运行时不传或传 null）",
    )
    expected_commit: str = Field(
        default="",
        max_length=64,
        description="action=start 时传入 view 返回的当前主分支 commit 完整哈希",
    )


class CreateInstallLinkArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    run_id: Annotated[int, Field(ge=1)] = Field(
        description="已就绪的构建或发布运行编号（run_id）"
    )
    platform: Literal["android", "ios"] | None = Field(
        default=None, description="同一次发布同时附带 APK 与 IPA 时指定 android 或 ios"
    )
    revoke_previous: bool = Field(
        default=False,
        description="换新同一运行同端的直装链接。普通成员只作废本人签发的旧链接，管理员作废该端全部旧链接。",
    )


class GetRunLogArgs(_ToolInput):
    project_id: str = Field(
        min_length=1, max_length=32, description="项目编号（如 P0001）"
    )
    run_id: Annotated[int, Field(ge=1)] = Field(
        description="预览或构建运行编号（wechat / build / preview 阶段，仅管理员可查）"
    )
    tail_lines: Annotated[int, Field(ge=1, le=200)] = Field(
        default=80, description="截取日志尾部行数（1–200，默认 80）"
    )


def _clean_schema(model: type[BaseModel]) -> dict[str, Any]:
    schema = model.model_json_schema()
    schema.pop("title", None)
    for prop in schema.get("properties", {}).values():
        if isinstance(prop, dict):
            prop.pop("title", None)
    return schema


TOOL_DEFINITIONS: tuple[tuple[str, str, type[_ToolInput]], ...] = (
    (
        "bugpilot_list_projects",
        "列出当前身份可见的 BugPilot 项目、各状态问题数量、自动修复与自动合入开关、阻塞项及下次定时扫描时间。",
        ListProjectsArgs,
    ),
    (
        "bugpilot_list_bugs",
        "查询指定项目或跨可见项目的问题（Bug）列表，支持按状态筛选。有 next_cursor 时可传给 cursor 继续查询。",
        ListBugsArgs,
    ),
    (
        "bugpilot_get_bug",
        "获取单条问题的完整详情：描述与复现信息、评论时间线、后台隔离沙箱 Pi 的修复分析/摘要/验证命令/修复分支与提交哈希，以及多端预览状态和 acceptance_run_id。",
        GetBugArgs,
    ),
    (
        "bugpilot_submit_bug",
        "向指定项目提报新问题。若需附截图请设 has_attachments=true 后再调 bugpilot_upload_attachment；管理员无附图时可设 run_now=true 请求后台修复。",
        SubmitBugArgs,
    ),
    (
        "bugpilot_upload_attachment",
        "为已创建的问题上传静态截图（PNG/JPEG/WebP，≤10 MiB，自动清洗元数据）。支持本地 file_path（经 stdio/桥接器）或 image_base64；最后一张图设 finalize=true 自动加入修复队列。",
        UploadAttachmentArgs,
    ),
    (
        "bugpilot_add_comment",
        "为指定问题追加评论、报错日志或补充说明。",
        AddCommentArgs,
    ),
    (
        "bugpilot_trigger_run",
        "（仅管理员）请求后台处理指定项目的待修复队列。请求入队后等待执行，无需等到下轮定时扫描。",
        TriggerRunArgs,
    ),
    (
        "bugpilot_transition_bug",
        "执行问题复测与状态流转：关闭问题（close，管理员默认不合入本地主分支、传 merge=true 可合入；成员待复测关闭按项目自动合入设置）、打回重修（reopen，附原因驱动下一轮 Pi 迭代）、补充完毕重排队（retry）、发布复测版本（release）、取消等待合入（cancel_merge）及启动/停止多端预览。",
        TransitionBugArgs,
    ),
    (
        "bugpilot_project_preview",
        "查看（所有项目成员）或操作（仅管理员：启动/停止/刷新二维码）项目主分支的多端预览（网页静态、微信、Android、iOS）。",
        ProjectPreviewArgs,
    ),
    (
        "bugpilot_create_install_link",
        "为已就绪的 Android APK 或 iOS IPA 运行记录签发 30 分钟局域网免登手机直装链接。仅限可信测试者，签发者失去项目权限后失效。",
        CreateInstallLinkArgs,
    ),
    (
        "bugpilot_get_run_log",
        "（仅管理员）读取指定微信、Android、iOS 或网页静态预览运行的脱敏构建日志尾部。",
        GetRunLogArgs,
    ),
)

_TOOL_MAP: dict[str, tuple[str, type[_ToolInput]]] = {
    name: (desc, model) for name, desc, model in TOOL_DEFINITIONS
}


def tools_catalog() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": desc,
            "inputSchema": _clean_schema(model),
        }
        for name, desc, model in TOOL_DEFINITIONS
    ]


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _tool_output(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = (
        payload
        if isinstance(payload, str)
        else json.dumps(payload, ensure_ascii=False, indent=2)
    )
    return {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }


def _negotiate_protocol(params: dict[str, Any]) -> str:
    requested = params.get("protocolVersion")
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOLS:
        return requested
    return DEFAULT_PROTOCOL


def _initialize_result(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocolVersion": _negotiate_protocol(params),
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "bugpilot", "version": __version__},
        "instructions": SERVER_INSTRUCTIONS,
    }


def _decode_base64_image(encoded: str) -> bytes:
    payload = encoded.strip()
    if payload.startswith("data:") and "," in payload:
        payload = payload.split(",", 1)[1].strip()
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(422, "图片 Base64 编码无效") from exc
    if not raw or len(raw) > _MAX_LOCAL_IMAGE:
        raise HTTPException(413, "每张截图须在 10 MiB 内")
    return raw


def _maybe_queue_immediate_run(
    ctx: operations.Context, pid: str, background_tasks: BackgroundTasks
) -> tuple[bool, str]:
    if not ctx.user.admin:
        return (
            False,
            "当前身份为项目成员，已加入待处理队列，将由定时扫描或管理员触发运行",
        )
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return False, "隔离预览副本内不能请求修复，问题已入队保存"
    project = db.project(ctx.conn, ctx.require(pid), admin=True)
    if project.blockers:
        return False, "项目存在预检阻塞项，暂未请求修复：" + "；".join(project.blockers)
    if worker.queue_request(ctx.conn, pid):
        background_tasks.add_task(worker.wake_requests)
    return True, "修复请求已排队，请等待执行。"


def _execute_tool(
    name: str,
    raw_args: dict[str, Any],
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    spec = _TOOL_MAP.get(name)
    if spec is None:
        raise KeyError(name)
    _, model = spec
    try:
        parsed = model.model_validate(raw_args)
    except ValidationError as exc:
        details = "；".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            for err in exc.errors()
        )
        return _tool_output(f"参数校验未通过：{details}", is_error=True)

    read_only = (
        isinstance(parsed, UploadAttachmentArgs)
        or name
        in {
            "bugpilot_list_projects",
            "bugpilot_list_bugs",
            "bugpilot_get_bug",
            "bugpilot_get_run_log",
        }
        or (
            name == "bugpilot_project_preview"
            and isinstance(parsed, ProjectPreviewArgs)
            and parsed.action == "view"
        )
    )

    try:
        if isinstance(parsed, UploadAttachmentArgs) and parsed.image_base64:
            with attachments.upload(
                request,
                parsed.project_id,
                parsed.number,
                lambda: _decode_base64_image(parsed.image_base64),
                bearer=True,
            ) as (ctx, aid):
                bug_now = ctx.bug(parsed.project_id, parsed.number)
                run_queued = False
                run_note = ""
                if parsed.finalize and bug_now.status == "more":
                    bug_now = operations.transition(
                        parsed.project_id,
                        parsed.number,
                        Transition(action="retry"),
                        ctx,
                        background_tasks,
                    )
                    if parsed.run_now:
                        run_queued, run_note = _maybe_queue_immediate_run(
                            ctx, parsed.project_id, background_tasks
                        )
                out: dict[str, Any] = {
                    "attachment_id": aid,
                    "bug": bug_now.model_dump(),
                    "run_queued": run_queued,
                }
                if run_note:
                    out["run_note"] = run_note
                return _tool_output(out)

        with db.connect(write=not read_only) as conn:
            user_row = security.authenticate_bearer(conn, request)
            ctx = operations.Context(conn, request, user_row=user_row)

            if isinstance(parsed, ListProjectsArgs):
                items = [p.model_dump() for p in project_views.list_projects(ctx)]
                scan: dict[str, Any] | None = None
                if not os.getenv("BUGPILOT_PREVIEW_ID"):
                    scan = project_views.scan_schedule(ctx).model_dump()
                return _tool_output(
                    {
                        "user": {
                            "name": ctx.user.name,
                            "admin": ctx.user.admin,
                            "entry": "external" if ctx.external else "lan",
                        },
                        "scan_schedule": scan,
                        "projects": items,
                    }
                )

            if isinstance(parsed, ListBugsArgs):
                page = lists.bugs(
                    ctx,
                    project_id=parsed.project_id or None,
                    status=parsed.status,
                    priority=parsed.priority,
                    q=parsed.q,
                    limit=parsed.limit,
                    cursor=parsed.cursor,
                    include_reporters=False,
                )
                payload = {
                    "total": page.total,
                    "bugs": [bug.model_dump() for bug in page.bugs],
                }
                if page.next_cursor:
                    payload["next_cursor"] = page.next_cursor
                return _tool_output(payload)

            if isinstance(parsed, GetBugArgs):
                detail_data = project_views.detail(
                    parsed.project_id, parsed.number, ctx
                ).model_dump()
                if parsed.max_events is not None and isinstance(
                    detail_data.get("events"), list
                ):
                    total_events = len(detail_data["events"])
                    if total_events > parsed.max_events:
                        detail_data["events"] = detail_data["events"][
                            -parsed.max_events :
                        ]
                        detail_data["events_truncated"] = (
                            total_events - parsed.max_events
                        )
                if parsed.max_runs is not None and isinstance(
                    detail_data.get("runs"), list
                ):
                    total_runs = len(detail_data["runs"])
                    if total_runs > parsed.max_runs:
                        detail_data["runs"] = detail_data["runs"][: parsed.max_runs]
                        detail_data["runs_truncated"] = total_runs - parsed.max_runs
                return _tool_output(detail_data)

            if isinstance(parsed, SubmitBugArgs):
                sub = Submission(
                    description=parsed.description,
                    priority=parsed.priority,
                    module=parsed.module,
                    device=parsed.device,
                    version=parsed.version,
                    steps=parsed.steps,
                    expected=parsed.expected,
                )
                created = operations.submit(
                    parsed.project_id,
                    sub,
                    ctx,
                    background_tasks,
                    uploading=parsed.has_attachments,
                )
                run_queued = False
                run_note = ""
                if parsed.run_now and not parsed.has_attachments:
                    run_queued, run_note = _maybe_queue_immediate_run(
                        ctx, parsed.project_id, background_tasks
                    )
                result_payload: dict[str, Any] = {
                    "bug": created.model_dump(),
                    "run_queued": run_queued,
                }
                if run_note:
                    result_payload["run_note"] = run_note
                return _tool_output(result_payload)

            if isinstance(parsed, UploadAttachmentArgs):
                if parsed.file_path:
                    return _tool_output(
                        "当前通过纯远程 HTTP MCP 直连，服务端无法直接读取调用端电脑的本地路径 "
                        f"`{parsed.file_path}`。请传入 `image_base64`，或安装 BugPilot 跨平台插件包（内置本地读取桥接器）。",
                        is_error=True,
                    )
                return _tool_output(
                    "请提供 `file_path`（经本地桥接器）或 `image_base64`。",
                    is_error=True,
                )

            if isinstance(parsed, AddCommentArgs):
                operations.comment(
                    parsed.project_id,
                    parsed.number,
                    Comment(text=parsed.text),
                    ctx,
                )
                return _tool_output(
                    {
                        "ok": True,
                        "project_id": parsed.project_id,
                        "number": parsed.number,
                    }
                )

            if isinstance(parsed, TriggerRunArgs):
                res = operations.request_run(parsed.project_id, background_tasks, ctx)
                return _tool_output(
                    {"project_id": parsed.project_id, "queued": res.queued}
                )

            if isinstance(parsed, TransitionBugArgs):
                mapped_platform: Platform | None
                if parsed.platform == "static":
                    from . import preview as preview_mod

                    proj_view = db.project(conn, ctx.require(parsed.project_id))
                    is_self = len(
                        proj_view.repos
                    ) == 1 and preview_mod.is_bugpilot_source(
                        Path(proj_view.repos[0].path)
                    )
                    has_static = bool(
                        proj_view.static_preview and proj_view.static_preview.configured
                    )
                    if not is_self and not has_static:
                        return _tool_output(
                            f"项目 {parsed.project_id} 尚未登记网页静态预览"
                            f"（可在宿主机运行 bugpilot static-preview set --project {parsed.project_id} 配置）。",
                            is_error=True,
                        )
                    mapped_platform = None
                else:
                    mapped_platform = parsed.platform
                # 省略字段按 HTTP 的默认值处理。显式 null 仍是用户看到的验收状态。
                trans_kwargs = parsed.model_dump(
                    exclude={"project_id", "number"}, exclude_unset=True
                )
                if "platform" in trans_kwargs:
                    trans_kwargs["platform"] = mapped_platform
                updated = operations.transition(
                    parsed.project_id,
                    parsed.number,
                    Transition(**trans_kwargs),
                    ctx,
                    background_tasks,
                )
                return _tool_output({"bug": updated.model_dump()})

            if isinstance(parsed, ProjectPreviewArgs):
                if parsed.action == "view":
                    return _tool_output(
                        project_views.project_preview(
                            parsed.project_id, ctx
                        ).model_dump()
                    )
                # 成员在网页确认的微信外发权限不授予外部助手。
                ctx.require_admin()
                if parsed.platform is None:
                    return _tool_output(
                        "启动、停止或刷新主分支项目预览时必须指定 `platform`（static / wechat / android / ios）。",
                        is_error=True,
                    )
                from .models import ProjectPreviewAction

                act = ProjectPreviewAction(
                    action=parsed.action,
                    platform=parsed.platform,
                    expected_run_id=parsed.expected_run_id,
                    expected_commit=parsed.expected_commit,
                )
                view = operations.project_preview_action(
                    parsed.project_id, act, ctx, background_tasks
                )
                return _tool_output(view.model_dump())

            if isinstance(parsed, CreateInstallLinkArgs):
                link = operations.create_install_link(
                    parsed.project_id,
                    parsed.run_id,
                    request,
                    ctx,
                    InstallLinkRequest(
                        platform=parsed.platform,
                        revoke_previous=parsed.revoke_previous,
                    ),
                )
                return _tool_output(
                    {
                        "install_url": link.install_url,
                        "expires_at": link.expires_at,
                        "platform": link.platform,
                        "run_id": link.run_id,
                        "trusted_cert": link.trusted_cert,
                    }
                )

            if isinstance(parsed, GetRunLogArgs):
                ctx.require_admin()
                log_res = project_views.run_log(parsed.project_id, parsed.run_id, ctx)
                text = log_res.get("text")
                if isinstance(text, str):
                    lines = text.splitlines()
                    if len(lines) > parsed.tail_lines:
                        text = "\n".join(lines[-parsed.tail_lines :])
                return _tool_output(
                    {
                        "project_id": parsed.project_id,
                        "run_id": parsed.run_id,
                        "text": text,
                    }
                )
    except HTTPException as exc:
        if exc.status_code == 401:
            raise
        return _tool_output(
            f"操作未执行（HTTP {exc.status_code}）：{exc.detail}",
            is_error=True,
        )
    return _tool_output("未知工具调用", is_error=True)


def _handle_single_rpc(
    msg: Any, request: Request, background_tasks: BackgroundTasks
) -> dict[str, Any] | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _rpc_error(
            msg.get("id") if isinstance(msg, dict) else None,
            -32600,
            "无效的 JSON-RPC 2.0 请求",
        )
    method = msg.get("method")
    has_id = "id" in msg
    req_id = msg.get("id")
    if not isinstance(method, str) or not method:
        return _rpc_error(req_id, -32600, "缺少有效的 method 字段") if has_id else None
    raw_params = msg.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return _rpc_error(req_id, -32602, "params 必须是 JSON 对象") if has_id else None

    if not has_id:
        return None
    if method == "initialize":
        return _rpc_result(req_id, _initialize_result(params))
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": tools_catalog()})
    if method == "tools/call":
        tool_name = params.get("name")
        tool_args = params.get("arguments")
        if not isinstance(tool_name, str) or not tool_name:
            return _rpc_error(req_id, -32602, "缺少有效的工具名称 name")
        if tool_args is None:
            tool_args = {}
        elif not isinstance(tool_args, dict):
            return _rpc_error(req_id, -32602, "工具参数 arguments 必须是对象")
        if tool_name not in _TOOL_MAP:
            return _rpc_error(req_id, -32602, f"未知的 MCP 工具：{tool_name}")
        pending = BackgroundTasks()
        output = _execute_tool(tool_name, tool_args, request, pending)
        if not output.get("isError"):
            background_tasks.tasks.extend(pending.tasks)
        return _rpc_result(req_id, output)
    return _rpc_error(req_id, -32601, f"不支持的方法：{method}")


def handle_http_request(
    request: Request, raw_body: bytes, background_tasks: BackgroundTasks
) -> Response:
    # Reject unauthorized requests before parsing or exposing tool schemas.
    # Each tool also rechecks its caller in its own transaction.
    try:
        with db.connect() as conn:
            security.authenticate_bearer(conn, request)
        payload = json.loads(raw_body.decode("utf-8"))
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JSONResponse(
            _rpc_error(None, -32700, "JSON 解析失败"),
            status_code=400,
        )

    try:
        if isinstance(payload, list):
            if not payload or len(payload) > 32:
                return JSONResponse(
                    _rpc_error(None, -32600, "批量请求数量无效（1–32）"),
                    status_code=400,
                )
            responses = [
                res
                for item in payload
                if (res := _handle_single_rpc(item, request, background_tasks))
                is not None
            ]
            if not responses:
                return Response(status_code=202)
            return JSONResponse(responses)

        response = _handle_single_rpc(payload, request, background_tasks)
        if response is None:
            return Response(status_code=202)
        return JSONResponse(response)
    except HTTPException as exc:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


def _bypass_proxy_for_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host or host in {"127.0.0.1", "localhost", "::1"} or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback
    except ValueError:
        return False


def _make_opener(url: str, ssl_ctx: ssl.SSLContext | None):
    handlers: list[Any] = []
    if _bypass_proxy_for_url(url):
        handlers.append(ProxyHandler({}))
    if ssl_ctx is not None:
        handlers.append(HTTPSHandler(context=ssl_ctx))
    return build_opener(*handlers)


def _local_admin_code() -> str:
    try:
        with db.connect(write=False) as conn:
            row = conn.execute(
                "SELECT code FROM users WHERE admin=1 AND code!='' ORDER BY id LIMIT 1"
            ).fetchone()
            return str(row["code"]) if row else ""
    except Exception:
        return ""


def _inject_local_attachment(params: dict[str, Any]) -> dict[str, Any] | str:
    """When stdio receives `bugpilot_upload_attachment` with `file_path`, read locally."""
    if params.get("name") != "bugpilot_upload_attachment":
        return params
    args = params.get("arguments")
    if not isinstance(args, dict):
        return params
    file_path = args.get("file_path")
    if (
        not isinstance(file_path, str)
        or not file_path.strip()
        or args.get("image_base64")
    ):
        return params
    target = Path(file_path.strip()).expanduser()
    try:
        if not target.is_file():
            return f"本地截图文件不存在：{target}"
        size = target.stat().st_size
        if size <= 0 or size > _MAX_LOCAL_IMAGE:
            return f"截图体积须在 1 字节至 10 MiB 之间（当前 {size} 字节）：{target}"
        encoded = base64.b64encode(target.read_bytes()).decode("ascii")
    except OSError as exc:
        return f"无法读取本地截图文件：{exc}"
    updated_args = {k: v for k, v in args.items() if k != "file_path"}
    updated_args["image_base64"] = encoded
    return {**params, "arguments": updated_args}


def _normalize_mcp_url(raw_url: str) -> str:
    from .plugin_assets.bin.install_plugin import normalize_mcp_url

    return normalize_mcp_url(raw_url) or f"http://127.0.0.1:{db.api_port()}/api/mcp"


def _force_utf8_stream(stream: Any) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (AttributeError, OSError, ValueError):
            pass


def _extract_http_detail(exc: HTTPError) -> str:
    try:
        raw = exc.read(4096).decode("utf-8", errors="replace").strip()
    except Exception:
        return ""
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return ""
    if isinstance(parsed, dict):
        detail = parsed.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:300]
    return ""


def _describe_stdio_error(exc: Exception, resolved_url: str) -> str:
    if isinstance(exc, ValueError):
        return (
            "BugPilot 服务返回了非 JSON 响应，可能被 Cloudflare Access 登录页或代理拦截，"
            "请检查外网会话状态、地址或代理设置。"
        )
    if isinstance(exc, TimeoutError):
        return "连接 BugPilot 服务超时，请检查网络连接与服务负载后重试。"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLError) or isinstance(exc, ssl.SSLError):
        return (
            "TLS 证书校验失败，请确认已信任 BugPilot 局域网根证书，"
            "或通过 --ca-cert / BUGPILOT_CA_CERT 指定公开根证书 root.crt。"
        )
    return (
        "无法连接本机 BugPilot 服务，请运行 bugpilot doctor 检查服务状态。"
        if _is_loopback_url(resolved_url)
        else "无法连接远程 BugPilot 服务，请检查网络和证书信任状态。"
    )


def run_stdio(
    *,
    url: str = "",
    code: str = "",
    ca_cert: str = "",
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    """Run the local MCP stdio server (JSON-RPC 2.0 line-delimited over stdin/stdout)."""
    if stdin is None:
        _force_utf8_stream(sys.stdin)
    if stdout is None:
        _force_utf8_stream(sys.stdout)
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    resolved_url = _normalize_mcp_url(url or os.getenv("BUGPILOT_URL", ""))
    explicit_code = (code or os.getenv("BUGPILOT_CODE", "")).strip()
    if explicit_code and (
        not explicit_code.isascii() or not explicit_code.isprintable()
    ):
        raise ValueError("个人邀请码格式无效，请重新核对")
    # 仅向受管服务的精确地址提供管理员码，其他回环服务必须自行指定凭据。
    managed_endpoint = resolved_url == _normalize_mcp_url("")
    ca_path_raw = (ca_cert or os.getenv("BUGPILOT_CA_CERT", "")).strip()
    ssl_ctx: ssl.SSLContext | None = None
    if resolved_url.startswith("https://"):
        if ca_path_raw and Path(ca_path_raw).is_file():
            ssl_ctx = ssl.create_default_context(cafile=ca_path_raw)
        else:
            ssl_ctx = ssl.create_default_context()

    opener = _make_opener(resolved_url, ssl_ctx)
    cached_code = explicit_code

    def current_code(*, refresh: bool = False) -> str:
        nonlocal cached_code
        if explicit_code:
            return explicit_code
        if (not cached_code or refresh) and managed_endpoint:
            cached_code = _local_admin_code()
        return cached_code

    def write_msg(obj: Any) -> None:
        out_stream.write(json.dumps(obj, ensure_ascii=False) + "\n")
        out_stream.flush()

    def forward_call(req_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        injected = _inject_local_attachment(params)
        if isinstance(injected, str):
            return _rpc_result(req_id, _tool_output(injected, is_error=True))
        token = current_code()
        if not token:
            hint = (
                '本机尚未初始化管理员邀请码，请先在本机终端运行 `"$HOME/.local/bin/bugpilot" admin-code`。'
                if managed_endpoint
                else "未配置个人邀请码（BUGPILOT_CODE），请先配置后再调用 BugPilot 工具。"
            )
            return _rpc_result(req_id, _tool_output(hint, is_error=True))

        body = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": injected,
            },
            ensure_ascii=False,
        ).encode("utf-8")

        rpc_timeout = (
            60
            if isinstance(injected, dict)
            and injected.get("name") == "bugpilot_upload_attachment"
            else 30
        )
        for attempt in range(2):
            req = UrlRequest(
                resolved_url,
                data=body,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            )
            req.add_unredirected_header("Authorization", f"Bearer {token}")
            try:
                with opener.open(req, timeout=rpc_timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except HTTPError as exc:
                if (
                    exc.code == 401
                    and attempt == 0
                    and not explicit_code
                    and managed_endpoint
                ):
                    refreshed = current_code(refresh=True)
                    if refreshed and refreshed != token:
                        token = refreshed
                        continue
                detail = _extract_http_detail(exc)
                suffix = f"：{detail}" if detail else "，请核对地址、权限和邀请码。"
                return _rpc_result(
                    req_id,
                    _tool_output(
                        f"BugPilot 服务拒绝请求（HTTP {exc.code}）{suffix}",
                        is_error=True,
                    ),
                )
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                return _rpc_result(
                    req_id,
                    _tool_output(
                        _describe_stdio_error(exc, resolved_url), is_error=True
                    ),
                )
        return _rpc_result(req_id, _tool_output("调用失败", is_error=True))

    def process_one(msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _rpc_error(
                msg.get("id") if isinstance(msg, dict) else None,
                -32600,
                "无效的 JSON-RPC 2.0 请求",
            )
        has_id = "id" in msg
        req_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return (
                _rpc_error(req_id, -32600, "缺少有效的 method 字段") if has_id else None
            )
        raw_params = msg.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return (
                _rpc_error(req_id, -32602, "params 必须是 JSON 对象")
                if has_id
                else None
            )
        if not has_id:
            return None
        if method == "initialize":
            return _rpc_result(req_id, _initialize_result(params))
        if method == "ping":
            return _rpc_result(req_id, {})
        if method == "tools/list":
            return _rpc_result(req_id, {"tools": tools_catalog()})
        if method == "tools/call":
            return forward_call(req_id, params)
        return _rpc_error(req_id, -32601, f"不支持的方法：{method}")

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed_msg = json.loads(line)
        except json.JSONDecodeError:
            write_msg(_rpc_error(None, -32700, "JSON 解析失败"))
            continue
        if isinstance(parsed_msg, list):
            if not parsed_msg or len(parsed_msg) > 32:
                write_msg(_rpc_error(None, -32600, "批量请求数量无效（1–32）"))
                continue
            replies = [r for item in parsed_msg if (r := process_one(item)) is not None]
            if replies:
                write_msg(replies)
        else:
            reply = process_one(parsed_msg)
            if reply is not None:
                write_msg(reply)
    return 0
