import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db, preview, worker
from bugpilot.api import create_app


class PreviewFlowTest(unittest.TestCase):
    def setUp(self):
        from test_worker import WorkerTest

        self.base = WorkerTest()
        try:
            self.base.setUp()
        except Exception:
            self.base.doCleanups()
            raise
        self.addCleanup(self.base.doCleanups)
        self.root = self.base.root
        self.repo = self.base.repo
        self.client = self.base.client
        self.git = self.base.git
        self.enterContext(
            patch.dict(os.environ, {"BUGPILOT_PREVIEWS": str(self.root / "previews")})
        )
        (self.repo / "src/bugpilot").mkdir(parents=True)
        (self.repo / "web").mkdir()
        (self.repo / "src/bugpilot/__main__.py").write_text("# fixture\n")
        (self.repo / "web/package.json").write_text('{"name":"bugpilot-web"}\n')
        (self.repo / "web/package-lock.json").write_text("{}\n")
        (self.repo / ".node-version").write_text("24.20.0\n")
        requirements = Path(__file__).resolve().parents[1] / "requirements.txt"
        (self.repo / "requirements.txt").write_bytes(requirements.read_bytes())
        self.git(
            self.repo,
            "add",
            "src/bugpilot/__main__.py",
            "web/package.json",
            "web/package-lock.json",
            ".node-version",
            "requirements.txt",
        )
        self.git(self.repo, "commit", "-qm", "Make BugPilot preview fixture")
        self.work = self.root / "accepted-fix"
        self.git(
            self.repo,
            "worktree",
            "add",
            "-q",
            "-b",
            "bugpilot/bug-P0001-1",
            str(self.work),
            "main",
        )
        (self.work / "fix.txt").write_text("accepted fix\n")
        self.git(self.work, "add", "fix.txt")
        self.git(self.work, "commit", "-qm", "Fix BugPilot ticket")
        self.fix = self.git(self.work, "rev-parse", "HEAD")
        # 确认后合入按项目开关生效；旧库升级时 BugPilot 自身项目自动开启，新登记的需管理员开启。
        enabled = self.client.patch("/api/projects/P0001", json={"auto_merge": True})
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()["auto_merge"])
        invite = self.client.post(
            "/api/projects/P0001/members", json={"name": "tester"}
        ).json()
        self.member = self.enterContext(
            TestClient(create_app(), base_url="http://127.0.0.1")
        )
        login = self.member.post("/api/login", json={"code": invite["code"]})
        self.assertEqual(login.status_code, 200, login.text)
        submitted = self.member.post(
            "/api/projects/P0001/bugs", json={"description": "tester 验收预览"}
        )
        self.number = submitted.json()["number"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='modified' WHERE project_id='P0001' AND number=?",
                (self.number,),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,tests,branch,commits) "
                "VALUES('P0001',?,'finished','modified',?,0,'修复完成','[\"Agent check\"]','bugpilot/bug-P0001-1',?)",
                (self.number, db.now(), json.dumps([f"{self.repo.name}: {self.fix}"])),
            )
        self.transition = f"/api/projects/P0001/bugs/{self.number}/transition"

    def start_ready(self):
        self.assertEqual(
            self.member.post(
                self.transition, json={"action": "start_preview"}
            ).status_code,
            403,
        )
        with patch("bugpilot.preview.wake") as wake:
            response = self.client.post(
                self.transition, json={"action": "start_preview"}
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "modified")
        wake.assert_called_once()
        with db.connect() as conn:
            run = conn.execute(
                "SELECT * FROM runs WHERE number=? AND stage='preview'", (self.number,)
            ).fetchone()
        preview._mark(run["id"], "ready", url="https://192.168.1.20:9443")
        return run["id"]

    def test_repair_completion_auto_starts_preview_and_close_merges(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='pending' WHERE project_id='P0001' AND number=?",
                (self.number,),
            )
        outcome = worker.Outcome(
            result="modified",
            summary="已修复",
            tests=["Agent check"],
            commits=[f"{self.repo.name}: {self.fix}"],
            unverified=True,
        )
        with (
            patch.object(worker, "execute", return_value=outcome),
            patch.object(preview, "wake") as wake,
        ):
            result = worker.run()
        self.assertEqual(result[0]["result"], "modified", result)
        with db.connect() as conn:
            run = conn.execute(
                "SELECT * FROM runs WHERE number=? AND stage='preview'",
                (self.number,),
            ).fetchone()
        self.assertEqual(run["result"], "starting")
        self.assertEqual(json.loads(run["commits"]), [self.fix])
        wake.assert_called_once_with(run["id"])
        detail = self.member.get(f"/api/projects/P0001/bugs/{self.number}").json()
        self.assertEqual(detail["bug"]["status"], "modified")
        self.assertEqual(detail["preview"]["status"], "starting")
        self.assertTrue(
            any("自动加入启动队列" in event["text"] for event in detail["events"])
        )

        preview._mark(run["id"], "ready", url="https://192.168.1.20:9443")
        with patch("bugpilot.worker.wake_merges") as wake_merge:
            closed = self.member.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_revision": self.member.get(
                        self.transition.removesuffix("/transition")
                    ).json()["preview"]["revision"],
                },
            )
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["status"], "closed")
        wake_merge.assert_called_once()
        results = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.fix)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM bugs WHERE number=?", (self.number,)
                ).fetchone()[0],
                "closed",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE project_id='P0001' AND number=? AND stage='merge'",
                    (self.number,),
                ).fetchone()[0],
                "merged",
            )

    def test_reporter_closes_preview_and_worker_merges_exact_commit(self):
        draft = (self.repo / "pagination.py").read_text()
        preview_id = self.start_ready()
        with patch("bugpilot.worker.wake_merges") as wake:
            closed = self.member.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_revision": self.member.get(
                        self.transition.removesuffix("/transition")
                    ).json()["preview"]["revision"],
                },
            )
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["status"], "closed")
        wake.assert_called_once()
        with db.connect() as conn:
            preview_run = conn.execute(
                "SELECT result FROM runs WHERE id=?", (preview_id,)
            ).fetchone()
            merge = conn.execute(
                "SELECT * FROM runs WHERE number=? AND stage='merge'", (self.number,)
            ).fetchone()
            self.assertEqual(preview_run[0], "stopped")
            self.assertEqual(merge["result"], "queued")
            self.assertEqual(json.loads(merge["commits"]), [self.fix])
        results = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        self.assertEqual(self.git(self.repo, "rev-parse", "HEAD"), self.fix)
        self.assertEqual((self.repo / "pagination.py").read_text(), draft)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE id=?", (merge["id"],)
                ).fetchone()[0],
                "merged",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM bugs WHERE number=?", (self.number,)
                ).fetchone()[0],
                "closed",
            )

    def test_reopen_stops_preview_without_queueing_merge(self):
        self.start_ready()
        with patch("bugpilot.worker.wake_merges") as wake:
            reopened = self.member.post(self.transition, json={"action": "reopen"})
        self.assertEqual(reopened.status_code, 200, reopened.text)
        self.assertEqual(reopened.json()["status"], "pending")
        wake.assert_not_called()
        with db.connect() as conn:
            self.assertFalse(
                conn.execute(
                    "SELECT 1 FROM runs WHERE number=? AND stage='merge'",
                    (self.number,),
                ).fetchone()
            )

    def test_legacy_close_does_not_merge(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest',test_version='manual-build' WHERE number=?",
                (self.number,),
            )
        closed = self.member.post(self.transition, json={"action": "close"})
        self.assertEqual(closed.status_code, 200, closed.text)
        with db.connect() as conn:
            self.assertFalse(
                conn.execute(
                    "SELECT 1 FROM runs WHERE number=? AND stage='merge'",
                    (self.number,),
                ).fetchone()
            )

    def test_interrupted_merge_is_manual_and_bug_stays_closed(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='closed' WHERE number=?", (self.number,)
            )
            rid = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES('P0001',?,'merge','running',?,0,'bugpilot/bug-P0001-1',?)",
                (self.number, db.now(), json.dumps([self.fix])),
            ).lastrowid
            worker.recover(conn)
            self.assertEqual(
                conn.execute("SELECT result FROM runs WHERE id=?", (rid,)).fetchone()[
                    0
                ],
                "manual",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM bugs WHERE number=?", (self.number,)
                ).fetchone()[0],
                "closed",
            )
