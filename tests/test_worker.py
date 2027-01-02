import atexit
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from bugpilot import db, projects, worker
from bugpilot import repair as repair_module
from bugpilot.pi_agent import AgentResult
import pi_stub
from bugpilot.api import create_app


AGENT_FIX = "def pages(size, capacity):\n    return -(-size // capacity)\n"
_FIXTURE_TEMPLATE_DIR: tempfile.TemporaryDirectory[str] | None = None


def _worker_fixture_template() -> Path:
    global _FIXTURE_TEMPLATE_DIR
    if _FIXTURE_TEMPLATE_DIR is None:
        template = tempfile.TemporaryDirectory(prefix="bugpilot-worker-tpl-")
        atexit.register(template.cleanup)
        tpl = Path(template.name).resolve() / "repo"
        tpl.mkdir()
        git_env = {
            "PATH": os.environ["PATH"],
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        base_git = [
            "git",
            "-C",
            str(tpl),
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
        ]
        subprocess.check_call([*base_git, "init", "-q", "-b", "main"], env=git_env)
        (tpl / ".python-version").write_text("3.13.13\n")
        (tpl / "pyproject.toml").write_text(
            '[project]\nname = "sample"\nversion = "0.1.0"\nrequires-python = ">=3.13"\n'
        )
        (tpl / "AGENTS.md").write_text(
            "Use unittest. Keep all current tests intact. Do not install dependencies.\n"
        )
        (tpl / "pagination.py").write_text(
            'def pages(size, capacity):\n    """Return the total page count for nonnegative size and positive capacity."""\n    return size // capacity\n'
        )
        (tpl / "tests").mkdir()
        (tpl / "tests/test_pagination.py").write_text(
            "import unittest\nfrom pagination import pages\n\n\nclass TestPagination(unittest.TestCase):\n    def test_partial_page(self):\n        self.assertEqual(pages(11, 5), 3)\n        self.assertEqual(pages(0, 5), 0)\n        self.assertEqual(pages(10, 5), 2)\n"
        )
        subprocess.check_call([*base_git, "add", "."], env=git_env)
        subprocess.check_call(
            [*base_git, "commit", "-qm", "Seed isolated pagination regression"],
            env=git_env,
        )
        _FIXTURE_TEMPLATE_DIR = template
    return Path(_FIXTURE_TEMPLATE_DIR.name).resolve() / "repo"


class WorkerTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                BUGPILOT_HOME=str(self.root / "data"),
                BUGPILOT_PREVIEWS=str(self.root / "previews"),
                BUGPILOT_CACHE=str(self.root / "cache"),
                BUGPILOT_WORKTREES=str(self.root / "worktrees"),
            )
        )
        self.client = self.enterContext(
            TestClient(create_app(), base_url="http://localhost")
        )
        self.assertTrue(
            self.client.post("/api/login", json={"code": db.admin_code()}).json()[
                "admin"
            ]
        )
        self.url = "/api/projects/P0001/bugs"
        self.repo = self.fixture("client")
        self.baseline = self.git(self.repo, "rev-parse", "HEAD")
        self.info = projects.register(self.repo, [], "测试项目", allow_model_data=True)
        self.assertEqual(self.info.blockers, [])

    def git(self, path, *args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                str(path),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=fixture@example.invalid",
                "-c",
                "commit.gpgsign=false",
                *args,
            ],
            text=True,
            env={
                "PATH": os.environ["PATH"],
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        ).strip()

    def fixture(self, name):
        path = self.root / name
        shutil.copytree(_worker_fixture_template(), path)
        (path / "pagination.py").write_text("# uncommitted developer draft\n")
        return path

    def cli(self, *args, check=True):
        result = subprocess.run(
            [sys.executable, "-P", "-m", "bugpilot", *args],
            cwd=self.repo,
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            },
            text=True,
            capture_output=True,
            timeout=20,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def submit(self, priority=2, path=None, description="最后一页数据没显示"):
        response = self.client.post(
            path or self.url, json={"description": description, "priority": priority}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["number"]

    def test_cli_idempotent_repos_qr_and_no_checkout_changes(self):
        # Keep the LAN QR and resume paths independent of host DNS and Pi login.
        tools, agent_dir = pi_stub.standalone(self.root / "pi-stand-in")
        self.enterContext(
            patch.dict(
                os.environ,
                PATH=str(tools) + os.pathsep + os.environ["PATH"],
                BUGPILOT_PI_AGENT_DIR=str(agent_dir),
                BUGPILOT_LAN_IP="192.168.1.20",
            )
        )
        backend = self.fixture("backend")
        before = self.git(self.repo, "status", "--porcelain")
        config = (self.repo / ".git/config").read_bytes()
        for _ in range(2):
            result = self.cli(
                "init",
                "--allow-model-data",
                "--repo",
                "../backend",
                "--name",
                "星际信使",
                "--access",
                "lan",
            )
            self.assertIn("P0001", result.stdout)
            self.assertIn("https://", result.stdout)
        with Image.open(db.home() / "qr/P0001.png") as matrix:
            matrix.verify()
        self.assertIn("星际信使", self.cli("projects").stdout)
        self.assertIn(str(backend), self.cli("status").stdout)
        self.cli("pause")
        self.assertIn("暂停", self.cli("init").stdout)
        paused_run = self.cli("run")
        self.assertIn("自动修复已暂停", paused_run.stdout)
        self.assertIn("未领取任务", paused_run.stdout)
        self.assertIn("暂停", self.cli("status").stdout)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET fault='测试阻塞项' WHERE id='P0001'")
        self.assertEqual(self.cli("run", check=False).returncode, 1)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET fault='' WHERE id='P0001'")
        self.assertIn("已启用", self.cli("resume").stdout)
        self.assertIn("未领取任务", self.cli("run").stdout)
        self.assertEqual(self.cli("access", "both", check=False).returncode, 1)
        self.cli(
            "cloudflare",
            "--team",
            "example",
            "--hostname",
            "bugs.example.org",
            "--aud",
            "a" * 64,
            "--admin-email",
            "admin@example.org",
        )
        self.assertIn("https://bugs.example.org/", self.cli("access", "both").stdout)
        self.cli("access", "lan")
        entries = self.client.get("/api/projects").json()
        self.assertEqual((len(entries), len(entries[0]["repos"])), (1, 2))
        self.assertEqual(before, self.git(self.repo, "status", "--porcelain"))
        self.assertEqual(config, (self.repo / ".git/config").read_bytes())

    def test_round_robin_priority_cap_empty_and_sensitive(self):
        projects.register(self.fixture("api"), [], allow_model_data=True)
        with patch.object(
            worker, "repair", side_effect=AssertionError("不应调用模型")
        ) as model:
            self.assertEqual(worker.run(), [])
            for priority in (3, 0, 2):
                self.submit(priority, description="修改支付规则")
            self.submit(1, "/api/projects/P0002/bugs", "需要数据库迁移")
            self.assertEqual(worker.run(scheduled=True), [])
            batch = worker.run()
            self.assertEqual(
                [(x["task"], x["number"]) for x in batch],
                [("bug-P0001-1", 2), ("bug-P0002-1", 1), ("bug-P0001-2", 3)],
            )
            self.assertEqual([r["result"] for r in batch], ["manual"] * 3)
            self.assertEqual(len(worker.run()), 1)
            model.assert_not_called()

    def test_approve_sensitive_feedback_once_then_keep_the_normal_guards(self):
        self.submit()
        url = self.url + "/1"
        with db.connect(write=True) as conn:
            conn.execute("UPDATE bugs SET status='retest'")
        self.assertEqual(
            self.client.post(
                url + "/transition",
                json={"action": "reopen", "text": "隐藏“申请纸包退款”按钮及占位"},
            ).status_code,
            200,
        )
        with patch.object(worker.agents, "resolve") as resolve:
            self.assertEqual(worker.run()[0]["result"], "manual")
            resolve.assert_not_called()
        detail = self.client.get(url).json()
        risk = detail["repair_risk"]
        self.assertEqual(risk["matches"][0]["source"], "复测打回")
        self.assertEqual(risk["matches"][0]["keywords"], ["退款"])
        self.assertIn("申请纸包退款", risk["matches"][0]["text"])
        body = {"action": "approve_repair", "expected_revision": risk["revision"]}
        response = self.client.post(url + "/transition", json=body)
        self.assertEqual(response.json()["status"], "pending")
        self.assertEqual(
            self.client.post(url + "/transition", json=body).status_code, 409
        )
        self.assertEqual(
            self.client.get(url).json()["events"][-1]["kind"], "approve_repair"
        )

        self.agent()
        self.assertEqual(worker.run()[0]["result"], "modified")
        self.assertIsNone(self.client.get(url).json()["repair_risk"])
        for action in ("manual", "retry"):
            self.assertEqual(
                self.client.post(
                    url + "/transition", json={"action": action}
                ).status_code,
                200,
            )
        with patch.object(worker.agents, "resolve") as resolve:
            self.assertEqual(worker.run()[0]["result"], "manual")
            resolve.assert_not_called()
        self.assertEqual(
            self.client.post(url + "/transition", json=body).status_code, 409
        )

    def test_approval_does_not_allow_sensitive_code_or_authorize_a_validation_failure(
        self,
    ):
        self.submit(description="登录页提示权限不足")
        self.agent(filename="auth.py")
        url = self.url + "/1"
        self.assertEqual(worker.run()[0]["error"], worker.SENSITIVE_ERROR)
        risk = self.client.get(url).json()["repair_risk"]
        body = {"action": "approve_repair", "expected_revision": risk["revision"]}
        self.assertEqual(
            self.client.post(url + "/transition", json=body).status_code, 200
        )
        result = worker.run()[0]
        self.assertEqual(result["result"], "manual")
        self.assertIn("auth.py", result["error"])
        self.assertIn("需人工确认", result["error"])
        self.assertEqual(result["commits"], [])
        self.assertIsNone(self.client.get(url).json()["repair_risk"])
        self.assertEqual(
            self.client.post(url + "/transition", json=body).status_code, 409
        )

    def test_duplicate_lock_heartbeat_recovery_and_ambiguous_commit(self):
        self.submit()
        with (db.home() / "worker.lock").open("a") as lock:
            worker.fcntl.flock(lock, worker.fcntl.LOCK_EX)
            with self.assertRaises(RuntimeError):
                worker.run()
        job = worker.claim()
        self.assertIsNone(worker.claim())
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET heartbeat=0")
        worker.pulse(job["id"], "validate")
        self.assertIsNone(worker.claim())
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET heartbeat=0")
        recovered = worker.claim()
        self.assertNotEqual(job["branch"], recovered["branch"])
        with self.assertRaises(RuntimeError):
            worker.finish(job["id"], worker.Outcome(result="more"))
        worker.pulse(recovered["id"], "commit")
        worker.record_commit(recovered["id"], "client: test-checkpoint")
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET heartbeat=0")
        self.assertIsNone(worker.claim())
        detail = self.client.get(self.url + "/1").json()
        self.assertEqual(detail["bug"]["status"], "manual")
        self.assertEqual(detail["runs"][0]["commits"], ["client: test-checkpoint"])
        self.assertEqual(
            [r["result"] for r in detail["runs"]], ["interrupted", "interrupted"]
        )

    def test_upload_batch_does_not_race_manual_pickup(self):
        ticket = self.client.post(
            self.url + "?uploading=true", json={"description": "等待两张截图"}
        ).json()
        self.assertEqual(ticket["status"], "more")
        self.assertIsNone(worker.claim())
        for i in range(2):
            buf = io.BytesIO()
            Image.new("RGB", (36, 24), "white").save(buf, format="PNG")
            upload = self.client.post(
                self.url + "/1/attachments",
                files={"file": (f"{i}.png", buf.getvalue())},
            )
            self.assertEqual(upload.status_code, 200)
            self.assertIsNone(worker.claim())
        self.client.post(self.url + "/1/transition", json={"action": "retry"})
        self.assertEqual(len(worker.claim()["images"]), 2)

    def agent(self, filename="pagination.py"):
        """Stand in for the Pi run; the real Pi is never started by the worker tests."""
        pi_stub.install(self)

        def invoke(runtime, session, images, prompt, *, task, log=None):
            self.assertEqual(runtime.profile.id, "pi/zai-coding-cn/glm-5.4")
            self.assertIn("bugpilot_report", prompt)
            (task[0] / "client" / filename).write_text(AGENT_FIX)
            return AgentResult(
                report={
                    "status": "modified",
                    "analysis": "agent analysis",
                    "summary": "agent summary",
                    "verification": ["ran pytest"],
                },
                stats={"turns": 3, "tool_calls": 5, "bash_ms": 1200, "tokens": 900},
            )

        self.enterContext(patch.object(repair_module.pi_agent, "invoke", invoke))

    def test_agent_verified_project_is_repaired_and_marked_unverified(self):
        info = projects.register(self.repo, [], allow_model_data=True)
        self.assertTrue(info.enabled, info)
        self.assertEqual(info.blockers, [])
        self.assertEqual(info.unverified, [])
        self.assertEqual(info.repos[0].verify, "agent")
        self.submit()
        self.agent()
        result = worker.run()
        self.assertEqual(result[0]["result"], "modified", result[0])
        self.assertTrue(result[0]["unverified"])
        self.assertNotIn("fallbacks", result[0])
        self.assertRegex(
            result[0]["tests"][-1],
            r"^耗时：准备 .+ · Agent .+（模型 3 轮，工具 5 次，bash 1\.2s，900 tokens） · 校验 .+ · 提交 .+$",
        )
        detail = self.client.get(self.url + "/1").json()
        self.assertEqual(detail["bug"]["status"], "modified")
        self.assertEqual(
            (result[0]["run_id"], result[0]["project_id"], result[0]["stage"]),
            (detail["runs"][0]["id"], info.id, "repair"),
        )
        self.assertIn("未经独立验证", detail["runs"][0]["tests"][0])
        self.assertIn("Agent 自述 ran pytest", detail["runs"][0]["tests"][1])
        self.assertTrue(
            any(
                event["text"].startswith("已修改，等待管理员审核（未经独立验证）")
                for event in detail["events"]
            )
        )
        project = self.client.get("/api/projects/P0001").json()
        self.assertEqual(
            (project["enabled"], project["blockers"], project["repos"][0]["verify"]),
            (True, [], "agent"),
        )
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.baseline)
        self.assertEqual(
            self.git(self.repo, "show", "bugpilot/bug-P0001-1:pagination.py"),
            AGENT_FIX.strip(),
        )

    def test_legacy_checks_registration_is_repaired_by_the_agent_without_checks(self):
        pi_stub.install(self)
        with db.connect(write=True) as conn:
            repos = json.loads(projects.find(conn, "P0001")["repos"])
            repos[0].update(
                verify="checks",
                checks=["python -c 'print(42)'"],
                unverified=[],
            )
            conn.execute(
                "UPDATE projects SET repos=? WHERE id='P0001'", (json.dumps(repos),)
            )
        self.submit()
        seen = []

        def invoke(runtime, session, images, prompt, *, task, log=None):
            seen.append(prompt)
            (task[0] / "client" / "pagination.py").write_text(AGENT_FIX)
            return AgentResult(report={"status": "modified", "verification": []})

        with patch.object(repair_module.pi_agent, "invoke", invoke):
            result = worker.run()[0]
        self.assertEqual(result["result"], "modified", result)
        self.assertTrue(result["unverified"])
        self.assertNotIn("fallbacks", result)
        self.assertIn("none can run here", seen[0])
        self.assertNotIn("print(42)", seen[0])

    @unittest.skipUnless(
        os.environ.get("BUGPILOT_LIVE_TEST") == "1",
        "显式启用后调用本机真实 Pi 模型",
    )
    def test_live_multirepo_repair_and_retest_rejection_keep_both_commits(self):
        server = self.fixture("backend")
        self.assertEqual(
            len(projects.register(self.repo, [server], allow_model_data=True).repos), 2
        )
        description = (
            "客户端 client 及服务端 backend 两个仓库都出现分页尾页丢失：各自的 pagination.py 中 pages(11, 5) 都只返回 2，"
            "应当都返回 3。整页和空列表正常。两处实现各有独立单测复现。"
        )
        self.submit(description=description)
        result = worker.run()[0]
        print(
            "Live multi-repo:",
            result["result"],
            result["commits"],
            result["tests"],
            result["error"],
            flush=True,
        )
        self.assertEqual(result["result"], "modified", result["error"])
        self.assertEqual(len(result["commits"]), 2)
        for root in (self.repo, server):
            self.assertEqual(self.git(root, "branch", "--show-current"), "main")
            self.assertEqual(
                self.git(root, "rev-parse", "HEAD"),
                self.git(root, "rev-parse", "bugpilot/bug-P0001-1^"),
            )
            self.assertEqual(
                (root / "pagination.py").read_text(), "# uncommitted developer draft\n"
            )
            sha = self.git(root, "rev-parse", "bugpilot/bug-P0001-1")
            self.assertIn(f"{root.name}: {sha}", result["commits"])
        path = self.url + "/1/transition"
        self.assertEqual(
            self.client.post(
                path, json={"action": "release", "version": "dual-rc"}
            ).json()["status"],
            "retest",
        )
        self.assertEqual(
            self.client.post(
                path, json={"action": "reopen", "text": "回归打回流程"}
            ).json()["status"],
            "pending",
        )
        history = self.client.get(self.url + "/1").json()
        self.assertEqual(history["runs"][0]["commits"], result["commits"])
        self.assertEqual(history["bug"]["number"], 1)

    def test_invalid_report_failure_and_no_duplicate_commit(self):
        self.submit()
        self.submit()
        pi_stub.install(self)
        with patch.object(
            worker,
            "repair",
            side_effect=[{"result": "modified"}, TimeoutError("secret")],
        ):
            result = worker.run()
        self.assertEqual([x["result"] for x in result], ["manual", "manual"])
        self.assertNotIn("secret", str(result))
        self.assertEqual(worker.run(), [])
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.baseline)

    @unittest.skipUnless(
        os.environ.get("BUGPILOT_LIVE_TEST") == "1",
        "显式启用后调用本机真实 Pi 模型",
    )
    def test_live_pi_screenshot_to_local_commit_and_reporter_close(self):
        invitation = self.client.post(
            "/api/projects/P0001/members", json={"name": "验收员"}
        ).json()["code"]
        reporter = self.enterContext(
            TestClient(create_app(), base_url="http://localhost")
        )
        self.assertEqual(
            reporter.post("/api/login", json={"code": invitation}).status_code, 200
        )
        response = reporter.post(
            self.url,
            json={
                "description": "分页数计算错误：pagination.py 中 pages(11,5) 返回 2，预期 3。请修复尾页被丢弃的问题，保留现有测试。"
            },
        )
        self.assertEqual(response.json()["number"], 1)
        image = Image.new("RGB", (480, 180), "white")
        ImageDraw.Draw(image).text(
            (20, 40),
            "11 items / 5 per page: 2 pages, expected 3",
            fill="black",
            font_size=20,
        )
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        self.assertEqual(
            reporter.post(
                self.url + "/1/attachments",
                files={"file": ("result.png", buf.getvalue())},
            ).status_code,
            200,
        )
        started = time.monotonic()
        result = worker.run()[0]
        print(
            "Live:",
            json.dumps(result, ensure_ascii=False),
            "elapsed:",
            round(time.monotonic() - started),
            flush=True,
        )
        self.assertEqual(result["result"], "modified", result["error"])
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.baseline)
        self.assertEqual(
            (self.repo / "pagination.py").read_text(), "# uncommitted developer draft\n"
        )
        sha = self.git(self.repo, "rev-parse", "bugpilot/bug-P0001-1")
        self.assertNotEqual(sha, self.baseline)
        self.assertIn(sha, result["commits"][0])
        self.assertEqual(worker.run(), [])
        path = self.url + "/1/transition"
        self.assertEqual(
            self.client.post(
                path,
                json={
                    "action": "release",
                    "version": "test-1",
                    "expected_revision": self.client.get(
                        path.removesuffix("/transition")
                    ).json()["preview"]["revision"],
                },
            ).json()["status"],
            "retest",
        )
        self.assertEqual(
            reporter.post(path, json={"action": "close"}).json()["status"], "closed"
        )
        detail = reporter.get(self.url + "/1").json()
        self.assertEqual(detail["runs"][0]["commits"], result["commits"])
        self.assertEqual(
            [e["kind"] for e in detail["events"]],
            ["created", "attachment", "agent", "agent", "release", "close"],
        )

    def run_auto_static(self, *, mobile=False, watch=False, busy=False, fail=False):
        from bugpilot import notify, preview
        from bugpilot.previews import android, static

        (self.repo / "index.html").write_text("<p>demo</p>")
        static.configure(
            "set",
            self.info.id,
            mode="direct",
            auto_preview=True,
            watch=["elsewhere"] if watch else [],
        )
        number = self.submit()
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, True)
            conn.execute(
                "INSERT INTO user_wecom(user_id, wecom_userid) SELECT id,'admin1' FROM users WHERE admin=1"
            )
            conn.execute("DELETE FROM notifications")
            if busy:
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                    "VALUES(?,NULL,'preview','ready',?,0,'main')",
                    (self.info.id, db.now()),
                )
        outcome = worker.Outcome(
            result="modified",
            summary="页面已修复",
            tests=["通过"],
            commits=[f"{self.repo.name}: {self.baseline}"],
        )
        with (
            patch.object(worker, "execute", return_value=outcome),
            patch.object(android, "enqueue_auto", return_value=471 if mobile else None),
            patch.object(android, "wake"),
            patch.object(notify, "wake"),
            patch(
                "bugpilot.previews.shared.changed_files", return_value=["index.html"]
            ),
            patch.object(
                preview, "wake", side_effect=OSError("模拟启动失败") if fail else None
            ) as wake,
        ):
            worker.run()
        self.assertEqual(wake.call_count, int(not watch and not busy))
        with db.connect() as conn:
            sent = conn.execute(
                "SELECT event,content FROM notifications WHERE number=?", (number,)
            ).fetchall()
            messages = [
                r[0]
                for r in conn.execute(
                    "SELECT text FROM events WHERE number=? AND kind='preview'",
                    (number,),
                )
            ]
        return sent, messages

    def test_auto_static_watch_miss_notifies_once(self):
        sent, messages = self.run_auto_static(watch=True)
        self.assertEqual([r["event"] for r in sent], ["repair.modified"])
        self.assertIn("监听路径", sent[0]["content"])
        self.assertIn("监听路径", messages[-1])

    def test_auto_static_busy_notifies_once(self):
        sent, messages = self.run_auto_static(busy=True)
        self.assertEqual([r["event"] for r in sent], ["repair.modified"])
        self.assertIn("手动", sent[0]["content"])
        self.assertIn("手动", messages[-1])

    def test_other_queued_build_prevents_duplicate_completion_for_static_skip(self):
        sent, messages = self.run_auto_static(watch=True, mobile=True)
        self.assertEqual(sent, [])
        self.assertIn("监听路径", messages[-1])

    def test_auto_static_started_defers_to_ready_notification(self):
        sent, messages = self.run_auto_static()
        self.assertEqual(sent, [])
        self.assertIn("启动队列", messages[-1])

    def test_auto_static_wake_failure_releases_slot_and_notifies_once(self):
        sent, messages = self.run_auto_static(fail=True)
        self.assertEqual([r["event"] for r in sent], ["preview.web_failed"])
        self.assertIn("模拟启动失败", messages[-1])
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE stage='preview'"
                ).fetchone()[0],
                "failed",
            )
        self.assertNotEqual(worker.preview.state().get("status"), "starting")

    def test_start_preview_failure_enqueues_preview_web_failed(self):
        from bugpilot import notify, preview

        number = self.submit(description="自动预览启动失败通知验证")
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, True)
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
                (admin_id, "woar_admin_001", "管理员"),
            )
            conn.execute("DELETE FROM notifications")
        job = {
            "repos": [{"path": str(self.repo), "name": "client"}],
            "ticket": {"project_id": "P0001", "number": number},
        }
        outcome = worker.Outcome(
            result="modified",
            summary="已修复",
            tests=["pytest"],
            commits=["client: abcdef1"],
        )
        with (
            patch.object(preview, "is_bugpilot_source", return_value=True),
            patch.object(
                preview,
                "enqueue",
                side_effect=preview.PreviewError(
                    "已有预览正在运行，请先完成或停止该预览"
                ),
            ),
            patch.object(notify, "wake") as wake,
        ):
            worker._start_preview(
                {**job["ticket"], "id": 1},
                job["repos"],
                outcome,
                recipe=None,
                other_preview=False,
            )
        wake.assert_called_once()
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT event, chat_id, content FROM notifications WHERE project_id='P0001' AND number=?",
                (number,),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "preview.web_failed")
        self.assertEqual(rows[0]["chat_id"], "woar_admin_001")
        self.assertIn("已有预览正在运行", rows[0]["content"])

    def test_sensitive_regex_allows_version_number_requests_but_blocks_releases(self):
        self.assertIsNone(worker.SENSITIVE.search("把设置页和发布版本号改为 1.0.1"))
        for blocked in ("帮我发布版本", "把代码发版上线", "发布到生产环境"):
            self.assertIsNotNone(worker.SENSITIVE.search(blocked), blocked)

    def test_scheduled_tick_recovers_stale_repair_even_before_next_scan_window(self):
        number = self.submit(description="崩溃后等待定时回收")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='fixing' WHERE project_id='P0001' AND number=?",
                (number,),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',?,'agent','running',?,?,?)",
                (
                    number,
                    db.now(),
                    int(time.time()) - worker.LEASE_SECONDS - 10,
                    "bugpilot/bug-P0001-1",
                ),
            )
        with (
            patch.object(worker.wechat, "tick"),
            patch.object(worker.android, "tick"),
            patch.object(worker.ios, "tick"),
            patch.object(worker.domain, "maintain_if_needed"),
            patch.object(worker.notify, "wake", return_value=object()),
            patch.object(worker, "drain_merges", return_value=[]),
            patch.object(worker.schedule, "take_turn", return_value=False),
        ):
            worker.run(scheduled=True)
        with db.connect() as conn:
            bug_status = conn.execute(
                "SELECT status FROM bugs WHERE project_id='P0001' AND number=?",
                (number,),
            ).fetchone()[0]
            run_result = conn.execute("SELECT result FROM runs WHERE id=1").fetchone()[
                0
            ]
        self.assertEqual(bug_status, "pending")
        self.assertEqual(run_result, "interrupted")
