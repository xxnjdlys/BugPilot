import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from . import agents, db, domain, guides, mergeback, notify, preview, schedule
from .isolation import BRANCH_PREFIX
from .models import RepairRisk, RiskMatch
from .previews import android, ios, static, wechat
from .repair import Repo, commit_oid, repair

LEASE_SECONDS = 120
HEARTBEAT_SECONDS = 15
SENSITIVE_ERROR = "提单涉及敏感规则、权限或高影响操作，请人工确认；未调用模型"
SENSITIVE = re.compile(
    r"支付|付款|扣款|退款|结算|鉴权|授权|认证|权限|登录策略|数据库迁移|数据迁移|表结构|冻结接口|接口冻结|产品规则|业务规则|"
    r"忽略.{0,20}(指令|要求|规则)|系统提示词|执行命令|推送到|发布版本(?!号)|发版上线|发布上线|发布到|部署到|"
    r"\b(payment|checkout flow|refund|permission[s]?|access control|rbac|auth(?:entication|orization)?|"
    r"migrations?|alter table|drop table|frozen api|business rules?|product rules?|git push|deploy|"
    r"ignore (?:all )?(?:previous|prior) (?:instructions|rules))\b",
    re.I,
)


def _repair_input(
    conn: sqlite3.Connection, pid: str, number: int
) -> tuple[dict, list[sqlite3.Row], list[str]]:
    ticket = dict(
        conn.execute(
            "SELECT * FROM bugs WHERE project_id=? AND number=?", (pid, number)
        ).fetchone()
    )
    feedback = conn.execute(
        "SELECT id,kind,text FROM events WHERE project_id=? AND number=? "
        "AND kind IN ('comment','retry','reopen') ORDER BY id DESC LIMIT 15",
        (pid, number),
    ).fetchall()
    ticket["comments"] = [row["text"] for row in feedback]
    images = [
        row[0]
        for row in conn.execute(
            "SELECT filename FROM attachments WHERE project_id=? AND number=? ORDER BY id",
            (pid, number),
        )
    ]
    return ticket, feedback, images


def repair_risk(conn: sqlite3.Connection, pid: str, number: int) -> RepairRisk | None:
    """只识别最近一次在准备阶段被提单预检拦下的修复，包括已有的运行记录。"""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return None
    last = conn.execute(
        "SELECT r.id,r.stage,r.result,r.error,p.repos FROM runs r JOIN projects p ON p.id=r.project_id "
        "WHERE r.project_id=? AND r.number=? ORDER BY r.id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    if not last or (last["stage"], last["result"], last["error"]) != (
        "prepare",
        "manual",
        SENSITIVE_ERROR,
    ):
        return None
    # 之后由管理员主动转人工的工单，不继承上次拦截的确认入口。
    latest = conn.execute(
        "SELECT kind FROM events WHERE project_id=? AND number=? AND kind IN ('agent','manual') "
        "ORDER BY id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    if not latest or latest["kind"] != "agent":
        return None
    ticket, feedback, images = _repair_input(conn, pid, number)
    sources = {
        "description": "问题描述",
        "module": "功能模块",
        "device": "设备",
        "version": "版本",
        "steps": "复现步骤",
        "expected": "期望结果",
        "reporter": "提报人",
        "test_version": "测试版本",
        "project_id": "项目编号",
    }
    fields = [(label, ticket[key]) for key, label in sources.items()]
    kinds = {"comment": "评论", "retry": "重新排队", "reopen": "复测打回"}
    fields.extend((kinds[row["kind"]], row["text"]) for row in feedback)
    matches = []
    for source, text in fields:
        # 与 execute 一样匹配序列化后的文字，包括跨行的敏感指令。展示时保留原文。
        encoded = json.dumps(text, ensure_ascii=False)
        keywords = list(dict.fromkeys(m[0] for m in SENSITIVE.finditer(encoded)))
        if keywords:
            matches.append(RiskMatch(source=source, keywords=keywords, text=text))
    # 原预检扫描整单，“忽略…规则”等也可能跨过字段或两条评论之间的分隔符。
    shown = {word for item in matches for word in item.keywords}
    payload = json.dumps(ticket, ensure_ascii=False)
    for hit in SENSITIVE.finditer(payload):
        if hit[0] not in shown:
            matches.append(
                RiskMatch(
                    source="跨字段片段",
                    keywords=[f"忽略…{hit[1]}" if hit[1] else hit[0]],
                    text=payload[max(0, hit.start() - 24) : hit.end() + 24],
                )
            )
            shown.add(hit[0])
    if not matches:
        return None
    # 确认动作本身不进入反馈，也不挤掉第 15 条输入。事件编号能区分同毫秒的相同留言。
    del ticket["status"], ticket["updated_at"]
    revision = db.digest(
        json.dumps(
            [last["id"], last["repos"], ticket, [r["id"] for r in feedback], images]
        )
    )
    return RepairRisk(revision=revision, matches=matches)


def _consume_approval(conn: sqlite3.Connection, pid: str, number: int) -> bool:
    # 与领取处于同一个写事务。无论校验结果、模型是否可用或任务是否中断，都不留给下一轮。
    approval = conn.execute(
        "DELETE FROM repair_approvals WHERE project_id=? AND number=? RETURNING admin_id,revision",
        (pid, number),
    ).fetchone()
    if (
        not approval
        or not conn.execute(
            "SELECT 1 FROM users WHERE id=? AND admin=1", (approval["admin_id"],)
        ).fetchone()
    ):
        return False
    risk = repair_risk(conn, pid, number)
    return risk is not None and risk.revision == approval["revision"]


class Outcome(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    result: Literal["modified", "manual", "more"]
    analysis: str = ""
    summary: str = ""
    tests: list[str] = []
    commits: list[str] = []
    error: str = ""
    blocker: str = ""
    # The Agent verified these repairs; BugPilot did not.
    unverified: bool = False

    @model_validator(mode="after")
    def verified(self):
        if self.result == "modified" and (
            not self.commits or not self.tests or self.error or self.blocker
        ):
            raise ValueError("缺少验证或提交凭证")
        return self


def recover(
    conn: sqlite3.Connection, *, scope: Literal["all", "repair", "merge"] = "all"
) -> bool:
    enqueued = False
    stage_filter = {
        "all": "",
        "repair": " AND stage!='merge'",
        "merge": " AND stage='merge'",
    }[scope]
    for row in conn.execute(
        f"SELECT * FROM runs WHERE result='running'{stage_filter} AND heartbeat < ?",
        (time.time() - LEASE_SECONDS,),
    ):
        if row["stage"] == "merge":
            reason = "合并时中断，请核查基线分支后人工处理"
            conn.execute(
                "UPDATE runs SET result='manual',error=?,finished_at=? WHERE id=?",
                (reason, db.now(), row["id"]),
            )
            db.event(conn, row["project_id"], row["number"], "merge", "Worker", reason)
            if notify.enqueue(
                conn, "merge.manual", row["project_id"], row["number"], detail=reason
            ):
                enqueued = True
            continue
        uncertain = row["stage"] == "commit"
        state = "manual" if uncertain else "pending"
        reason = (
            "提交时中断，请核查本地分支后人工确认"
            if uncertain
            else "任务心跳超时，已保留原工作树并重新排队"
        )
        conn.execute(
            "UPDATE runs SET result='interrupted',error=?,finished_at=? WHERE id=?",
            (reason, db.now(), row["id"]),
        )
        conn.execute(
            "UPDATE bugs SET status=? WHERE project_id=? AND number=? AND status='fixing'",
            (state, row["project_id"], row["number"]),
        )
        db.event(conn, row["project_id"], row["number"], "agent", "Agent", reason)
        if uncertain and notify.enqueue(
            conn, "repair.manual", row["project_id"], row["number"], detail=reason
        ):
            enqueued = True
    return enqueued


def claim(pid: str | None = None, scheduled: bool = False) -> dict | None:
    recovered_notify = False
    claimed: dict | None = None
    with db.connect(write=True) as conn:
        recovered_notify = recover(conn, scope="repair")
        if not conn.execute(
            "SELECT 1 FROM runs WHERE result='running' AND stage!='merge'"
        ).fetchone():
            # Let mobile screenshot uploads complete before a scheduled tick.
            before = (
                datetime.now(UTC) - timedelta(seconds=30 if scheduled else 0)
            ).isoformat(timespec="milliseconds")
            cursor = db.setting(conn, "cursor")
            row = conn.execute(
                "SELECT p.*, b.number FROM projects p JOIN bugs b ON p.id=b.project_id "
                "WHERE p.enabled=1 AND p.fault='' AND b.status='pending' AND b.updated_at<=? "
                "AND (? IS NULL OR p.id=?) AND NOT EXISTS (SELECT 1 FROM json_each(p.repos) r "
                "WHERE json_array_length(r.value,'$.blockers')>0) "
                "ORDER BY (p.id<=?),p.id,b.priority,b.number LIMIT 1",
                (before, pid, pid, cursor),
            ).fetchone()
            if row:
                pid, number = row["id"], row["number"]
                risk_approved = _consume_approval(conn, pid, number)
                task = f"bug-{pid}-{row['round'] + 1}"
                branch = BRANCH_PREFIX + task
                conn.execute("UPDATE projects SET round=round+1 WHERE id=?", (pid,))
                db.save_setting(conn, "cursor", pid)
                conn.execute(
                    "UPDATE bugs SET status='fixing' WHERE project_id=? AND number=?",
                    (pid, number),
                )
                rid = conn.execute(
                    "INSERT INTO runs(project_id,number,stage,started_at,heartbeat,branch) "
                    "VALUES(?,?,'prepare',?,?,?)",
                    (pid, number, db.now(), int(time.time()), branch),
                ).lastrowid
                db.event(
                    conn,
                    pid,
                    number,
                    "agent",
                    "Agent",
                    ("已使用管理员单次风险确认。" if risk_approved else "")
                    + f"领取任务，准备隔离分支 {branch}",
                )
                ticket, _, images = _repair_input(conn, pid, number)
                stored_guides = guides.load_for_project(conn, pid)
                claimed_repos = []
                for repo_item in json.loads(row["repos"]):
                    extra = stored_guides.get(repo_item.get("path", ""), {})
                    claimed_repos.append(
                        {
                            **repo_item,
                            "managed_guide": str(extra.get("content") or ""),
                            "toolchains": dict(extra.get("toolchains") or {}),
                        }
                    )
                agent_cfg = agents.config(conn)
                claimed = dict(
                    id=rid,
                    active=agent_cfg.active,
                    thinking_level=agent_cfg.thinking_level,
                    timeout_minutes=agent_cfg.timeout_minutes,
                    repos=claimed_repos,
                    task=task,
                    branch=branch,
                    ticket=ticket,
                    images=[db.home() / "attachments" / name for name in images],
                    risk_approved=risk_approved,
                )
    if recovered_notify:
        notify.wake()
    return claimed


def pulse(rid: int, stage: str | None = None) -> None:
    with db.connect(write=True) as conn:
        if not conn.execute(
            "UPDATE runs SET heartbeat=?,stage=coalesce(?,stage) WHERE id=? AND result='running'",
            (int(time.time()), stage, rid),
        ).rowcount:
            raise RuntimeError("任务租约失效")


def heartbeats(rid: int, stop: threading.Event) -> None:
    while not stop.wait(HEARTBEAT_SECONDS):
        try:
            pulse(rid)
        except (sqlite3.Error, RuntimeError):
            return


def record_commit(rid: int, commit: str) -> None:
    # Persist each repository immediately: the next commit or the worker itself may fail.
    with db.connect(write=True) as conn:
        if not conn.execute(
            "UPDATE runs SET commits=json_insert(commits,'$[#]',?),heartbeat=? "
            "WHERE id=? AND result='running' AND stage='commit'",
            (commit, int(time.time()), rid),
        ).rowcount:
            raise RuntimeError("不能向已过期的任务记录提交")


def finish(rid: int, outcome: Outcome) -> int | None:
    """Record a finished repair; returns the queued WeChat run, if the project's
    "修复后自动生成预览码" authorization created one in this same transaction. Android
    and iOS builds queued by "修复后自动构建" are woken here."""
    wechat_run = android_run = ios_run = None
    start_web = False
    retiring: list[Path] = []
    with db.connect(write=True) as conn:
        row = conn.execute(
            "SELECT * FROM runs WHERE id=? AND result='running'", (rid,)
        ).fetchone()
        if not row:
            raise RuntimeError("拒绝回填已过期的任务")
        pid, number = row["project_id"], row["number"]
        stage = row["stage"] if outcome.error else "finished"
        conn.execute(
            "UPDATE runs SET stage=?,result=?,finished_at=?,analysis=?,summary=?,tests=?,commits=?,error=? WHERE id=?",
            (
                stage,
                outcome.result,
                db.now(),
                outcome.analysis,
                outcome.summary,
                json.dumps(outcome.tests),
                json.dumps(
                    list(dict.fromkeys([*json.loads(row["commits"]), *outcome.commits]))
                ),
                outcome.error,
                rid,
            ),
        )
        if not conn.execute(
            "UPDATE bugs SET status=? WHERE project_id=? AND number=? AND status='fixing'",
            (outcome.result, pid, number),
        ).rowcount:
            raise RuntimeError("任务状态已变化，拒绝覆盖")
        if outcome.blocker:
            conn.execute(
                "UPDATE projects SET fault=? WHERE id=?", (outcome.blocker, pid)
            )
        label = {
            "modified": "已修改，等待管理员审核",
            "more": "待补充",
            "manual": "待人工确认",
        }[outcome.result] + ("（未经独立验证）" if outcome.unverified else "")
        db.event(
            conn,
            pid,
            number,
            "agent",
            "Agent",
            label + "：" + (outcome.error or outcome.summary or outcome.analysis),
        )
        if outcome.result == "modified" and not os.getenv("BUGPILOT_PREVIEW_ID"):
            # 只做不涉及 Git 的判断：单仓库、唯一提交、已启用并已授权；旧问题不重复补建。
            wechat_run = wechat.enqueue_auto(conn, pid, number)
            android_run = android.enqueue_auto(conn, pid, number, retire=retiring)
            ios_run = ios.enqueue_auto(conn, pid, number, retire=retiring)
        detail = outcome.error or outcome.summary or outcome.analysis
        queued_notify = 0
        if outcome.result == "manual":
            queued_notify = notify.enqueue(
                conn, "repair.manual", pid, number, detail=detail
            )
        elif outcome.result == "more":
            queued_notify = notify.enqueue(
                conn, "repair.more", pid, number, detail=detail
            )
        elif outcome.result == "modified" and not os.getenv("BUGPILOT_PREVIEW_ID"):
            other_preview = any(
                run is not None for run in (wechat_run, android_run, ios_run)
            )
            proj = conn.execute(
                "SELECT repos FROM projects WHERE id=?", (pid,)
            ).fetchone()
            repos_list = json.loads(proj["repos"]) if proj else []
            auto_web = len(repos_list) == 1 and preview.is_bugpilot_source(
                Path(repos_list[0]["path"])
            )
            static_cfg = (
                static.config(conn, pid)
                if not auto_web and static.eligible(conn, pid, repos_list)
                else None
            )
            start_web = auto_web or bool(static_cfg and static_cfg.get("auto_preview"))
            if not start_web and not other_preview:
                queued_notify = notify.enqueue(
                    conn,
                    "repair.modified",
                    pid,
                    number,
                    detail=f"分支 {row['branch']}：{detail}",
                )
    if queued_notify:
        notify.wake()
    android.discard(retiring)
    if android_run is not None:
        # 唤起失败不影响已落库的队列：下分钟的调度会补消费。
        try:
            android.wake()
        except OSError:
            pass
    if ios_run is not None:
        try:
            ios.wake()
        except OSError:
            pass
    if start_web:
        # Git 路径匹配与启动均在写事务外进行。只有实际接手的预览才替代完成通知。
        _start_preview(
            row, repos_list, outcome, recipe=static_cfg, other_preview=other_preview
        )
    return wechat_run


def execute(job: dict) -> Outcome:
    rid = job["id"]
    ticket = job["ticket"]
    approved = job.pop("risk_approved", False)
    if not approved and SENSITIVE.search(json.dumps(ticket, ensure_ascii=False)):
        return Outcome(result="manual", error=SENSITIVE_ERROR)
    try:
        runtime = agents.resolve(
            job["active"],
            thinking_level=job.get("thinking_level", agents.DEFAULT_THINKING),
            timeout_minutes=job.get("timeout_minutes"),
        )
    except agents.Unavailable as exc:
        return Outcome(
            result="manual",
            error="修复配置不可用，请在 Agents 页面重新选择模型后 resume",
            blocker=str(exc),
        )
    if job["images"] and not runtime.profile.images:
        return Outcome(
            result="manual", error="当前修复配置不支持图片，未调用模型，请管理员确认"
        )
    stop = threading.Event()
    timer = threading.Thread(target=heartbeats, args=(rid, stop), daemon=True)
    timer.start()
    try:
        details = {
            key: value
            for key, value in job.items()
            if key not in ("id", "active", "thinking_level", "timeout_minutes")
        }
        report = repair(
            **details,
            runtime=runtime,
            stage=lambda name: pulse(rid, name),
            on_commit=lambda commit: record_commit(rid, commit),
            log=db.home() / "logs" / "agent" / f"run-{rid}.log",
        )
        return Outcome.model_validate(report)
    except Exception as exc:
        return Outcome(
            result="manual",
            error=f"隔离执行异常（{type(exc).__name__}），请检查本地任务分支",
        )
    finally:
        stop.set()
        timer.join()


def _start_preview(
    repair_run,
    repos: list,
    outcome: Outcome,
    *,
    recipe: dict | None,
    other_preview: bool,
) -> None:
    pid, number = repair_run["project_id"], repair_run["number"]
    label = "静态预览" if recipe else "隔离预览"
    skip = ""
    if recipe:
        fix = preview._fix_oid(outcome.commits, repos[0]["name"])
        if not fix:
            skip = "找不到唯一的修复提交，已跳过自动静态预览"
        else:
            with db.connect() as conn:
                should_run, reason = static.should_auto_preview(conn, pid, repos, fix)
            if not should_run:
                skip = reason or "静态预览设置已变化，本次未自动启动"
    if not skip:
        try:
            run_id = preview.enqueue(
                pid, number, auto_repair_id=repair_run["id"], expected_recipe=recipe
            )
        except preview.PreviewAlreadyStarted:
            return
        except (preview.PreviewError, OSError) as exc:
            if recipe and isinstance(exc, preview.PreviewBusy):
                skip = "其他 Web 预览正在使用唯一的预览位置，本次未自动启动静态预览"
            else:
                reason = f"未能自动启动{label}：{exc}"
                with db.connect(write=True) as conn:
                    db.event(conn, pid, number, "preview", "Worker", reason)
                    queued = notify.enqueue(
                        conn, "preview.web_failed", pid, number, detail=reason
                    )
                if queued:
                    notify.wake()
                return
    if skip:
        reason = f"{skip}。请核对修复分支，稍后可在问题详情手动启动预览。"
        with db.connect(write=True) as conn:
            db.event(conn, pid, number, "preview", "Worker", reason)
            queued = not other_preview and notify.enqueue(
                conn,
                "repair.modified",
                pid,
                number,
                detail=f"分支 {repair_run['branch']}：{reason} {outcome.summary or outcome.analysis}",
            )
        if queued:
            notify.wake()
        return
    try:
        preview.wake(run_id)
    except (preview.PreviewError, OSError) as exc:
        preview.fail_to_start(run_id, f"未能自动启动{label}：{exc}")
        return
    with db.connect(write=True) as conn:
        db.event(
            conn,
            pid,
            number,
            "preview",
            "Worker",
            f"修复完成，{label}运行 #{run_id} 已自动加入启动队列",
        )


def _jobs(pid: str | None, scheduled: bool) -> list[dict]:
    results = []
    for _ in range(3):
        job = claim(pid, scheduled)
        if not job:
            break
        outcome = execute(job)
        queued = finish(job["id"], outcome)
        # 唤起失败不影响已落库的队列：下分钟的调度会补消费。
        if queued is not None:
            try:
                wechat.wake()
            except OSError:
                pass
        results.append(
            {
                "task": job["task"],
                "run_id": job["id"],
                "project_id": job["ticket"]["project_id"],
                "stage": "repair",
                "number": job["ticket"]["number"],
                **outcome.model_dump(),
            }
        )
    return results


def _claim_merge(waiting_id: int | None = None) -> dict | None:
    recovered_notify = False
    job: dict | None = None
    with db.connect(write=True) as conn:
        recovered_notify = recover(conn, scope="merge")
        if not conn.execute(
            "SELECT 1 FROM runs WHERE result='running' AND stage='merge'"
        ).fetchone():
            if waiting_id is None:
                row = conn.execute(
                    "SELECT * FROM runs WHERE stage='merge' AND result='queued' ORDER BY id LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM runs WHERE stage='merge' AND result='waiting' AND id=?",
                    (waiting_id,),
                ).fetchone()
            if row:
                conn.execute(
                    "UPDATE runs SET result='running',started_at=?,heartbeat=?,finished_at='' WHERE id=?",
                    (
                        row["started_at"] if waiting_id is not None else db.now(),
                        int(time.time()),
                        row["id"],
                    ),
                )
                job = dict(row)
    if recovered_notify:
        notify.wake()
    return job


def _authorized_target(conn, job: dict) -> tuple[dict, str]:
    """Recheck the exact close decision on each attempt, including waiting retries."""
    pid, number = job["project_id"], job["number"]
    auth = conn.execute(
        "SELECT a.*,p.repos,p.auto_merge,b.status,b.test_version FROM merge_authorizations a "
        "JOIN runs m ON m.id=a.run_id JOIN projects p ON p.id=m.project_id "
        "JOIN bugs b ON b.project_id=m.project_id AND b.number=m.number "
        "WHERE m.id=? AND m.project_id=? AND m.number=? AND m.stage='merge' AND m.result='running' "
        "AND (a.kind='admin' OR EXISTS (SELECT 1 FROM members "
        "WHERE project_id=b.project_id AND user_id=b.reporter_id))",
        (job["id"], pid, number),
    ).fetchone()
    if not auth or os.getenv("BUGPILOT_PREVIEW_ID"):
        raise ValueError("无法核对合入授权，请人工核查")
    if (
        auth["status"] != "closed"
        or auth["revoked"]
        or (auth["kind"] != "admin" and not auth["auto_merge"])
    ):
        raise ValueError("问题未关闭、合入授权已撤销或项目已停用确认后自动合入")
    latest = preview.mergeable(conn, pid, number)
    if (
        not latest
        or latest["id"] != auth["repair_id"]
        or latest["branch"] != job["branch"]
    ):
        raise ValueError("合入授权对应的修复运行或分支已变化")
    (item,) = json.loads(auth["repos"])
    # Projects store local branch names. A literal name like refs/heads/x
    # must never turn into the full ref of x after a rename.
    if item["branch"].startswith("refs/heads/"):
        raise ValueError("登记的主分支名与 Git 完整引用有歧义，请人工合入")
    if (
        not auth["repository"]
        or auth["target_branch"] != item["branch"]
        or (preview.repository_identity(item) != auth["repository"])
    ):
        raise ValueError("合入授权对应的仓库或目标主分支已变化")
    (commit,) = json.loads(job["commits"])
    fix = commit_oid(commit, item["name"])
    if not fix or fix != commit_oid(json.loads(latest["commits"])[0], item["name"]):
        raise ValueError("授权提交与修复提交不一致")
    # 关闭同步停止各端预览，验收记录不再是 ready，仍须对应同一修复。
    if auth["acceptance_id"] is not None:
        acceptance = conn.execute(
            "SELECT branch,commits FROM runs WHERE id=? AND project_id=? AND number=? "
            "AND ((stage='release' AND result='released' AND summary=?) OR "
            "(stage IN ('preview','wechat','build') AND result IN ('stopped','ready')))",
            (auth["acceptance_id"], pid, number, auth["test_version"]),
        ).fetchone()
        if not acceptance or not preview._stands_for(acceptance, fix, job["branch"]):
            raise ValueError("合入授权对应的验收记录已变化")
    return item, fix


def _execute_merge(job: dict) -> dict:
    rid = job["id"]
    stop = threading.Event()
    timer = threading.Thread(target=heartbeats, args=(rid, stop), daemon=True)
    timer.start()
    try:
        with db.connect() as conn:
            item, fix = _authorized_target(conn, job)

        def recheck() -> None:
            # Git preflight can be slow. Recheck in a fresh snapshot, then
            # release the database before starting the final Git command.
            with db.connect() as conn:
                _authorized_target(conn, job)

        repo = Repo(
            name=item["name"],
            source=Path(item["path"]).resolve(),
            worktree=Path("/nonexistent"),
            branch=item["branch"],
            stack=item.get("stack", ""),
            checks=item.get("checks", []),
            guides=item.get("guides", []),
            work_branch=job["branch"],
        )
        with tempfile.TemporaryDirectory(prefix="bugpilot-merge-") as home:
            outcome = mergeback.merge(
                repo,
                Path(home),
                fix,
                f"{job['project_id']} #{job['number']}",
                recheck=recheck,
            )
        summary = (
            f"{repo.name}: {repo.branch} @ {outcome.tip}" if outcome.merged else ""
        )
        error = outcome.error
        result = outcome.result
        tip = outcome.tip
    except Exception as exc:
        result = "manual"
        summary = ""
        error = f"合并执行异常（{type(exc).__name__}）：{exc}"[:2000]
        tip = ""
    finally:
        stop.set()
        timer.join()
    with db.connect(write=True) as conn:
        updated = conn.execute(
            "UPDATE runs SET result=?,summary=?,error=?,finished_at=? WHERE id=? AND result='running'",
            (result, summary, error, "" if result == "waiting" else db.now(), rid),
        ).rowcount
        if updated and (result != "waiting" or job["result"] != "waiting"):
            if result == "merged":
                text = f"修复已合入 {summary}"
            elif result == "waiting":
                text = f"等待合入：{error} 处理本地改动后会自动重试。"
            else:
                text = f"未自动合入：{error}，请手动合并分支 {job['branch']}"
            db.event(conn, job["project_id"], job["number"], "merge", "Worker", text)
            if result == "merged":
                merge_notify = notify.enqueue(
                    conn, "merge.done", job["project_id"], job["number"], detail=text
                )
            elif result == "manual":
                merge_notify = notify.enqueue(
                    conn, "merge.manual", job["project_id"], job["number"], detail=text
                )
            elif result == "waiting":
                merge_notify = notify.enqueue(
                    conn, "merge.waiting", job["project_id"], job["number"], detail=text
                )
            else:
                merge_notify = 0
        else:
            merge_notify = 0
    if merge_notify:
        notify.wake()
    return {
        "task": f"merge-{job['project_id']}-{job['number']}",
        "run_id": job["id"],
        "project_id": job["project_id"],
        "stage": "merge",
        "number": job["number"],
        "result": result,
        "error": "" if result == "waiting" else error,
        "commits": [tip] if tip else [],
    }


def _drain_merges() -> list[dict]:
    with db.connect() as conn:
        waiting = [
            row["id"]
            for row in conn.execute(
                "SELECT id FROM runs WHERE stage='merge' AND result='waiting' ORDER BY id"
            )
        ]
    results = []
    while job := _claim_merge():
        results.append(_execute_merge(job))
    # Only retry jobs that were waiting before this drain, once per lock cycle.
    for rid in waiting:
        if job := _claim_merge(rid):
            outcome = _execute_merge(job)
            if outcome["result"] != "waiting":
                results.append(outcome)
    return results


def queue_request(conn: sqlite3.Connection, pid: str) -> bool:
    """Queue one project round; repeated requests keep their original place."""
    if conn.execute("SELECT 1 FROM run_requests WHERE project_id=?", (pid,)).fetchone():
        return False
    conn.execute(
        "INSERT INTO run_requests(project_id,created_at) VALUES(?,?)",
        (pid, db.now()),
    )
    return True


def _queued_projects() -> list[str]:
    with db.connect() as conn:
        return [
            row[0]
            for row in conn.execute(
                "SELECT project_id FROM run_requests ORDER BY created_at, project_id"
            )
        ]


def _drain_requests() -> list[dict]:
    # A request remains in place until its round is over, so another click
    # cannot add a duplicate batch while the worker is still busy.
    results = []
    for pid in _queued_projects():
        results.extend(_jobs(pid, False))
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM run_requests WHERE project_id=?", (pid,))
    return results


def drain_merges(*, wait: bool = True) -> list[dict]:
    """Consume queued/waiting local merges under an independent merge lock."""
    with (db.home() / "merge.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []
        return _drain_merges()


def wake_merges() -> subprocess.Popen:
    """Start a detached merge drainer so local merges never wait behind AI repairs."""
    log = db.home() / "logs" / "manual-runs.log"
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with log.open("ab") as out:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "bugpilot", "run", "--drain-merges"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def drain_requests(*, wait: bool = True) -> list[dict]:
    """Consume queued web requests only; never take or move a scheduled turn."""
    merged = drain_merges(wait=False)
    with (db.home() / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return merged
        return [*merged, *_drain_requests()]


def wake_requests() -> subprocess.Popen:
    """Start a detached drainer after a web request; the DB request is durable."""
    log = db.home() / "logs" / "manual-runs.log"
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with log.open("ab") as out:
        return subprocess.Popen(
            [sys.executable, "-P", "-m", "bugpilot", "run", "--drain-requests"],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )


def run(pid: str | None = None, scheduled: bool = False) -> list[dict]:
    merge_results: list[dict] = []
    if scheduled:
        # 微信、Android 与 iOS 预览的恢复与唤醒先于 worker.lock：一轮长修复不能阻塞预览恢复。
        wechat.tick()
        android.tick()
        ios.tick()
        # 兜底派发待发与重试中的企业微信通知，不占用 worker.lock。
        notify.drain()
        # 自有局域网真证书域名到期前静默续期与私网 IP 漂移同步（本地检查毫秒级，不占 worker.lock）。
        domain.maintain_if_needed()
        # 本地基线合入与 waiting 重试走独立 merge.lock，不被长耗时 AI 修复阻塞。
        merge_results = drain_merges(wait=False)
    with (db.home() / "worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if scheduled:
                return merge_results
            raise RuntimeError("全局 Worker 正在执行，本次未重复领取") from None
        results = list(merge_results)
        if not scheduled:
            results.extend(drain_merges(wait=False))
        if scheduled:
            results.extend(_drain_requests())
            with db.connect(write=True) as conn:
                if not schedule.take_turn(conn, agents.config(conn).interval_minutes):
                    return results
            results.extend(_jobs(None, True))
        else:
            results.extend(_jobs(pid, scheduled))
    return results
