"""Run Chromium against the built SPA and an isolated real HTTP + SQLite instance."""

import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import uvicorn

import pi_stub
from test_worker import WorkerTest
from bugpilot import db, projects, worker
from bugpilot.api import create_app
from bugpilot.pi_agent import AgentResult
from bugpilot.repair import repair as isolated_repair


def isolated_agent_home(case):
    home = Path(case.enterContext(tempfile.TemporaryDirectory())).resolve()
    # Project registration checks the pinned interpreter's presence in HOME.
    # Supply only a copy of the known interpreter, not the real user's pyenv tree.
    python = home / ".pyenv" / "versions" / sys.version.split()[0] / "bin" / "python"
    python.parent.mkdir(parents=True)
    shutil.copy2(sys.executable, python)
    case.enterContext(patch.dict(os.environ, HOME=str(home)))
    agent_dir = pi_stub.install(case)
    pi_stub.not_ready(agent_dir, "other")
    return case.enterContext(patch.object(worker, "repair"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path, required=True)
    parser.add_argument(
        "--live", action="store_true", help="调用本机 Pi 修复隔离样例并复测"
    )
    args = parser.parse_args()
    folder = args.screenshots.resolve()
    folder.mkdir(parents=True, exist_ok=False)
    browser_cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if browser_cache is None and not args.live:
        cache = "Library/Caches" if sys.platform == "darwin" else ".cache"
        browser_cache = str(Path.home() / cache / "ms-playwright")
    case = WorkerTest()
    try:
        repair = None if args.live else isolated_agent_home(case)
        if repair is not None:
            repair.return_value = {"result": "manual", "summary": "手动运行验收"}
        case.setUp()
        if not args.live:
            case.enterContext(
                patch.object(
                    worker, "wake_requests", lambda: worker.drain_requests(wait=False)
                )
            )
            case.enterContext(
                patch.object(
                    worker, "wake_merges", lambda: worker.drain_merges(wait=False)
                )
            )
        projects.register(case.repo, [], "分页组件 · 验收", allow_model_data=True)
        projects.register(
            case.fixture("service"), [], "消息服务 · 验收", allow_model_data=True
        )
        if not args.live:
            # 项目预览只列出匹配的端。仅在临时样例中补齐三端识别标记。
            (case.repo / "project.config.json").write_text("{}")
            (case.repo / "android/app").mkdir(parents=True)
            (case.repo / "ios").mkdir()
            (case.repo / "ios/Podfile").touch()
        case.submit(0, "/api/projects/P0002/bugs", "支付确认页必须由产品审核")
        assert worker.run("P0002")[0]["result"] == "manual"

        def seed_status_jump_fixture():
            with db.connect(write=True) as conn:
                for pid, description in (
                    ("P0001", "分页组件已关闭回归样例"),
                    ("P0002", "消息服务已关闭回归样例"),
                ):
                    inserted = conn.execute(
                        "INSERT INTO bugs (project_id, number, reporter_id, reporter, "
                        "description, priority, module, device, version, steps, expected, "
                        "status, created_at, updated_at) "
                        "SELECT project_id, 2, reporter_id, reporter, ?, 2, '', '', '', '', '', "
                        "'closed', created_at, updated_at FROM bugs WHERE project_id=? AND number=1",
                        (description, pid),
                    ).rowcount
                    assert inserted == 1, pid

        def seed_close_fixture():
            with db.connect(write=True) as conn:
                inserted = conn.execute(
                    "INSERT INTO bugs (project_id, number, reporter_id, reporter, "
                    "description, priority, module, device, version, steps, expected, "
                    "status, created_at, updated_at) "
                    "SELECT project_id, 3, reporter_id, reporter, ?, 2, '', '', '', '', '', "
                    "'retest', created_at, updated_at FROM bugs "
                    "WHERE project_id='P0001' AND number=1",
                    ("分页组件关闭弹窗回归样例",),
                ).rowcount
                assert inserted == 1

        def seed_conflict():
            case.git(case.repo, "checkout", "-qb", "develop", "main")
            chosen = case.client.patch(
                "/api/projects/P0001",
                json={"main_branch": "develop", "auto_merge": True},
            )
            assert chosen.status_code == 200, chosen.text
            path = case.repo / "LetterPaperFlip.vue"
            path.write_text("允许翻页\n")
            case.git(case.repo, "add", path.name)
            case.git(case.repo, "commit", "-qm", "pagination")
            work = case.root / "worktrees" / "bug-P0001-69" / case.repo.name
            work.parent.mkdir(parents=True)
            branch = "bugpilot/bug-P0001-69"
            case.git(
                case.repo, "worktree", "add", "-q", "-b", branch, str(work), "develop"
            )
            (work / path.name).write_text("满 2000 字禁止翻页\n")
            case.git(work, "commit", "-qam", "limit")
            fix = case.git(work, "rev-parse", "HEAD")
            case.git(case.repo, "checkout", "-qb", "bugpilot/bug-P0001-68")
            path.write_text("新增分页功能\n")
            case.git(case.repo, "add", path.name)
            case.git(case.repo, "commit", "-qm", "pagination update")
            case.git(case.repo, "checkout", "-q", "develop")
            case.git(case.repo, "merge", "--ff-only", "bugpilot/bug-P0001-68")
            with db.connect(write=True) as conn:
                conn.execute("UPDATE projects SET round=69 WHERE id='P0001'")
                conn.execute(
                    "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,module,device,"
                    "version,steps,expected,status,created_at,updated_at) "
                    "SELECT project_id,29,reporter_id,reporter,'写满 2000 字时禁止继续翻页',2,'写信','','','','',"
                    "'modified',created_at,updated_at FROM bugs WHERE project_id='P0001' AND number=1"
                )
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                    "VALUES('P0001',29,'finished','modified',?,0,?,?)",
                    (db.now(), branch, json.dumps([fix])),
                )

        def run_conflict():
            def invoke(*args, task, readonly_git, **kwargs):
                assert readonly_git
                path = task[0] / "client" / "LetterPaperFlip.vue"
                assert "<<<<<<<" in path.read_text()
                path.write_text("新增分页功能，满 2000 字禁止翻页\n")
                return AgentResult(
                    report={
                        "status": "modified",
                        "analysis": "已保留新分页功能和字数限制",
                        "summary": "已解决翻页组件冲突",
                        "verification": ["自测通过：隔离替身检查字数限制"],
                    }
                )

            with (
                patch.object(worker, "repair", isolated_repair),
                patch("bugpilot.repair.pi_agent.invoke", invoke),
            ):
                [result] = worker.run("P0001")
                assert result["result"] == "modified", result
            assert (case.repo / "LetterPaperFlip.vue").read_text() == "新增分页功能\n"
            return result["commits"][0].split(": ")[1]

        def seed_pagination():
            with db.connect(write=True) as conn:
                stamp = "2025-01-01T00:00:00Z"
                for number in range(100, 152):
                    conn.execute(
                        "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                        "priority,module,device,version,steps,expected,status,created_at,updated_at) "
                        "SELECT project_id,?,reporter_id,reporter,?,2,'列表','','','','','manual',?,? "
                        "FROM bugs WHERE project_id='P0001' AND number=1",
                        (number, f"分页边界样例 {number}", stamp, stamp),
                    )
                    conn.execute(
                        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                        "VALUES('P0001',?,'finished','manual',?,0,'main')",
                        (number, stamp),
                    )

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            url = f"http://127.0.0.1:{sock.getsockname()[1]}"
            server = uvicorn.Server(
                uvicorn.Config(create_app(), log_level="warning", access_log=False)
            )
            thread = threading.Thread(
                target=server.run, kwargs={"sockets": [sock]}, daemon=True
            )
            thread.start()
            for _ in range(200):
                if server.started:
                    break
                time.sleep(0.025)
            if not server.started:
                raise RuntimeError("验收服务器启动失败")
            dest = Path(__file__).with_suffix(".cjs")
            env = {
                "PATH": os.environ["PATH"],
                "HOME": os.environ["HOME"],
                "NODE_PATH": os.environ.get("NODE_PATH", ""),
            }
            if browser_cache is not None:
                env["PLAYWRIGHT_BROWSERS_PATH"] = browser_cache
            try:
                with subprocess.Popen(
                    ["node", dest],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    env=env,
                ) as process:
                    print(
                        json.dumps(
                            {
                                "url": url,
                                "admin": db.admin_identity()[1],
                                "folder": str(folder),
                                "live": args.live,
                            }
                        ),
                        file=process.stdin,
                        flush=True,
                    )
                    for line in process.stdout:
                        if line.strip() == "RUN_WORKER" and args.live:
                            result = worker.run("P0001")[0]
                            print(
                                "Pi:",
                                result["result"],
                                result["commits"],
                                result["error"],
                                flush=True,
                            )
                            print(result["result"], file=process.stdin, flush=True)
                        elif line.strip() == "SEED_STATUS_JUMP":
                            seed_status_jump_fixture()
                            print("SEEDED", file=process.stdin, flush=True)
                        elif line.strip() == "SEED_RETEST":
                            seed_close_fixture()
                            print("SEEDED", file=process.stdin, flush=True)
                        elif line.strip() == "SEED_CONFLICT" and not args.live:
                            seed_conflict()
                            print("SEEDED", file=process.stdin, flush=True)
                        elif line.strip() == "RUN_CONFLICT" and not args.live:
                            candidate = run_conflict()
                            print("MODIFIED", file=process.stdin, flush=True)
                        elif line.strip() == "CHECK_CONFLICT" and not args.live:
                            for branch in ("develop", "bugpilot/bug-P0001-69"):
                                assert (
                                    case.git(case.repo, "rev-parse", branch)
                                    == candidate
                                )
                            assert (
                                case.git(case.repo, "rev-parse", "main")
                                == case.baseline
                            )
                            print("MERGED", file=process.stdin, flush=True)
                        elif line.strip() == "SEED_PAGINATION" and not args.live:
                            seed_pagination()
                            print("SEEDED", file=process.stdin, flush=True)
                        else:
                            print(line.rstrip(), flush=True)
                    if process.wait():
                        sys.exit(1)
                    with db.connect() as conn:
                        for table, key in (
                            ("projects", "id"),
                            ("runs", "project_id"),
                            ("bugs", "project_id"),
                            ("members", "project_id"),
                        ):
                            assert not conn.execute(
                                f"SELECT 1 FROM {table} WHERE {key}='P0002'"
                            ).fetchone(), table
            finally:
                server.should_exit = True
                thread.join(timeout=10)
        if repair is not None:
            repair.assert_called_once()
            assert repair.call_args.kwargs["ticket"]["number"] == 1
            with db.connect() as conn:
                assert not conn.execute("SELECT 1 FROM run_requests").fetchone()
                assert (
                    conn.execute(
                        "SELECT result FROM runs WHERE project_id='P0001' AND number=1"
                    ).fetchone()[0]
                    == "manual"
                )
                assert (
                    conn.execute(
                        "SELECT m.result FROM merge_repairs c JOIN runs m ON m.id=c.merge_id "
                        "WHERE c.project_id='P0001' AND c.number=29 AND c.candidate=c.written AND c.written!=''"
                    ).fetchone()[0]
                    == "merged"
                )
    finally:
        case.doCleanups()


if __name__ == "__main__":
    main()
