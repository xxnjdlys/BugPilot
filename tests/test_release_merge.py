"""Manual test versions bound to a repair commit merge after a confirmed close.

The project here is an ordinary business repository (no BugPilot sources), so the
flow does not depend on the BugPilot-only isolated preview.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db, projects, worker
from bugpilot.api import create_app
from bugpilot.pi_agent import AgentResult
import pi_stub


class ReleaseMergeTest(unittest.TestCase):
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
        self.draft = (self.repo / "pagination.py").read_text()
        invite = self.client.post(
            "/api/projects/P0001/members", json={"name": "tester"}
        ).json()
        self.member = self.enterContext(
            TestClient(create_app(), base_url="http://127.0.0.1")
        )
        login = self.member.post("/api/login", json={"code": invite["code"]})
        self.assertEqual(login.status_code, 200, login.text)
        submitted = self.member.post(
            "/api/projects/P0001/bugs", json={"description": "分页数量算错"}
        )
        self.number = submitted.json()["number"]
        self.transition = f"/api/projects/P0001/bugs/{self.number}/transition"
        self.detail = f"/api/projects/P0001/bugs/{self.number}"
        self.fix = self.repair("fix.txt", "accepted fix\n", round=1)

    def repair(self, path, content, *, round, base="main"):
        """Leave one Agent-style repair commit on its own bugpilot/ branch."""
        branch = f"bugpilot/bug-P0001-{round}"
        work = self.root / f"repair-{round}"
        self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(work), base)
        (work / path).write_text(content)
        self.git(work, "add", path)
        self.git(work, "commit", "-qm", "Fix BugPilot ticket")
        fix = self.git(work, "rev-parse", "HEAD")
        self.record(branch, [f"{self.repo.name}: {fix}"])
        return fix

    def record(self, branch, commits):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='modified',test_version='' WHERE project_id='P0001' AND number=?",
                (self.number,),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,tests,branch,commits) "
                "VALUES('P0001',?,'finished','modified',?,0,'修复完成','[\"Agent check\"]',?,?)",
                (self.number, db.now(), branch, json.dumps(commits)),
            )

    def enable(self):
        response = self.client.patch("/api/projects/P0001", json={"auto_merge": True})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["auto_merge"])

    def release(self, version="1.4.2-beta.1"):
        response = self.client.post(
            self.transition,
            json={
                "action": "release",
                "version": version,
                "expected_revision": self.client.get(self.detail).json()["preview"][
                    "revision"
                ],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "retest")

    def close(self):
        with patch("bugpilot.worker.wake_merges") as wake:
            response = self.member.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_revision": self.member.get(self.detail).json()["preview"][
                        "revision"
                    ],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "closed")
        return wake

    def merges(self):
        with db.connect() as conn:
            return conn.execute(
                "SELECT * FROM runs WHERE number=? AND stage='merge' ORDER BY id",
                (self.number,),
            ).fetchall()

    def events(self):
        return [
            event["text"]
            for event in self.client.get(self.detail).json()["events"]
            if event["kind"] == "merge"
        ]

    def use_fresh_bug(self, description="合入后自动清理测试"):
        submitted = self.member.post(
            "/api/projects/P0001/bugs", json={"description": description}
        )
        self.assertEqual(submitted.status_code, 200, submitted.text)
        self.number = submitted.json()["number"]
        self.transition = f"/api/projects/P0001/bugs/{self.number}/transition"
        self.detail = f"/api/projects/P0001/bugs/{self.number}"
        return self.number

    def managed_repair(self, path, content, *, round, base="main"):
        """Leave one repair commit inside the managed BUGPILOT_WORKTREES directory."""
        branch = f"bugpilot/bug-P0001-{round}"
        task_dir = self.root / "worktrees" / f"bug-P0001-{round}"
        work = task_dir / self.repo.name
        task_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.git(self.repo, "worktree", "add", "-q", "-b", branch, str(work), base)
        (work / path).write_text(content)
        self.git(work, "add", path)
        self.git(work, "commit", "-qm", "Fix BugPilot ticket")
        fix = self.git(work, "rev-parse", "HEAD")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET round=max(round, ?) WHERE id='P0001'", (round,)
            )
        self.record(branch, [f"{self.repo.name}: {fix}"])
        return fix, branch, task_dir

    def branch_exists(self, branch):
        return (
            self.git(
                self.repo,
                "for-each-ref",
                "--format=%(refname:short)",
                f"refs/heads/{branch}",
            )
            == branch
        )

    def worktree_paths(self):
        return [
            line.removeprefix("worktree ")
            for line in self.git(
                self.repo, "worktree", "list", "--porcelain"
            ).splitlines()
            if line.startswith("worktree ")
        ]

    def recorded_commits(self):
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT commits FROM runs WHERE project_id='P0001' AND number=? "
                "AND commits!='[]' ORDER BY id",
                (self.number,),
            ).fetchall()
        return [json.loads(row["commits"]) for row in rows]

    def written_repair_oid(self):
        with db.connect() as conn:
            row = conn.execute(
                "SELECT written FROM merge_repairs WHERE project_id='P0001' AND number=?",
                (self.number,),
            ).fetchone()
        return row["written"] if row else ""

    def assert_cleaned(self, *, branches, tasks):
        listed = self.worktree_paths()
        for task in tasks:
            task_dir = self.root / "worktrees" / task
            self.assertFalse(task_dir.exists(), f"{task_dir} should be removed")
            self.assertFalse(
                any(
                    path == str(task_dir / self.repo.name)
                    or path.startswith(f"{task_dir}/")
                    for path in listed
                ),
                f"{task} still registered in git worktree list: {listed}",
            )
        for branch in branches:
            self.assertFalse(
                self.branch_exists(branch), f"{branch} should be deleted after merge"
            )

    def assert_preserved(self, *, branch, fix, task_dir):
        work = (task_dir / self.repo.name).resolve()
        self.assertTrue(work.is_dir(), f"{work} should be preserved")
        self.assertIn(str(work), self.worktree_paths())
        self.assertTrue(self.branch_exists(branch), f"{branch} should be preserved")
        self.assertEqual(self.git(self.repo, "rev-parse", branch), fix)

    original = "bugpilot/bug-P0001-2"
    combined = "先合入的功能 + 满 2000 字禁止翻页\n\n中间行\n\n页尾\n"

    def start_conflict(self, *, enqueue=True):
        path = self.repo / "letter.txt"
        helper = self.repo / "paging.txt"
        path.write_text("允许翻页\n\n中间行\n\n页尾\n")
        helper.write_text("原分页\n\n中间行\n\n页尾\n")
        self.git(self.repo, "add", "letter.txt", "paging.txt")
        self.git(self.repo, "commit", "-qm", "base")
        work = self.root / "worktrees" / "bug-P0001-2" / "client"
        work.parent.mkdir(parents=True)
        self.git(
            self.repo, "worktree", "add", "-q", "-b", self.original, str(work), "main"
        )
        (work / "letter.txt").write_text(
            path.read_text().replace("允许翻页", "满 2000 字禁止翻页")
        )
        (work / "paging.txt").write_text(helper.read_text().replace("原分页", "新分页"))
        self.git(work, "commit", "-qam", "bug fix")
        self.fix = self.git(work, "rev-parse", "HEAD")
        self.record(self.original, [f"client: {self.fix}"])
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET round=2")
        path.write_text(path.read_text().replace("允许翻页", "先合入的功能"))
        helper.write_text(helper.read_text().replace("页尾", "新页尾"))
        self.git(self.repo, "add", "letter.txt", "paging.txt")
        self.git(self.repo, "commit", "-qm", "concurrent fix")
        self.tip = self.git(self.repo, "rev-parse", "main")
        self.enable()
        self.release()
        self.old = self.decision()
        self.close()
        [result] = worker.drain_merges()
        self.assertEqual(result["result"], "manual", result)
        self.assertNotIn("paging.txt", result["error"])
        self.assertEqual(
            self.client.get(self.detail).json()["conflict_run_id"],
            result["run_id"],
            result,
        )
        self.assertIsNone(self.member.get(self.detail).json()["conflict_run_id"])
        self.preflight = f"{self.detail}/merge-conflict?run_id={result['run_id']}"
        self.assertEqual(self.member.get(self.preflight).status_code, 403)
        response = self.client.get(self.preflight)
        self.assertEqual(response.status_code, 200, response.text)
        plan = response.json()
        self.assertEqual(plan["files"], ["letter.txt"])
        self.request = {
            "action": "resolve_conflict",
            "expected_run_id": plan["run_id"],
            "expected_revision": plan["revision"],
        }
        self.assertEqual(
            self.member.post(self.transition, json=self.request).status_code, 403
        )
        if not enqueue:
            return
        response = self.client.post(self.transition, json=self.request)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            (response.json()["status"], response.json()["test_version"]),
            ("pending", ""),
        )
        self.assertEqual(
            self.client.post(self.transition, json=self.request).status_code, 409
        )
        pi_stub.install(self)

    def decision(self, action="close"):
        version = self.member.get(self.detail).json()["preview"]
        return {
            "action": action,
            "expected_run_id": version["acceptance_run_id"],
            "expected_revision": version["revision"],
        }

    def resolve(self, edit=None, checks=None):
        def invoke(
            runtime, session, images, prompt, *, task, log=None, readonly_git=False
        ):
            self.assertTrue(readonly_git)
            work = task[0] / "client"
            self.assertIn("merge_conflict", prompt)
            self.assertIn("<<<<<<<", (work / "letter.txt").read_text())
            self.assertEqual(
                (work / "paging.txt").read_text(), "新分页\n\n中间行\n\n新页尾\n"
            )
            (work / "letter.txt").write_text(self.combined)
            if edit:
                edit(work)
            return AgentResult(
                report={
                    "status": "modified",
                    "analysis": "保留两处功能",
                    "summary": "已解决冲突",
                    "verification": ["自测通过：验证翻页上限"]
                    if checks is None
                    else checks,
                }
            )

        with patch("bugpilot.repair.pi_agent.invoke", side_effect=invoke):
            [result] = worker.run()
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.tip)
        return result

    def candidate(self):
        self.start_conflict()
        result = self.resolve()
        self.assertEqual(result["result"], "modified", result)
        self.assertTrue(result["unverified"])
        oid = result["commits"][0].split(": ")[1]
        self.assertEqual(
            self.git(self.repo, "show", "-s", "--format=%P", oid),
            f"{self.tip} {self.fix}",
        )
        self.release("新复测版本")
        return oid

    def confirm(self):
        with patch("bugpilot.worker.wake_merges"):
            response = self.member.post(self.transition, json=self.decision())
        self.assertEqual(response.status_code, 200, response.text)

    def test_conflict_preflight_rechecks_historical_evidence_and_revision(self):
        self.start_conflict(enqueue=False)
        with db.connect(write=True) as conn:
            conn.execute("ALTER TABLE merge_authorizations DROP COLUMN failure")
            conn.execute("UPDATE runs SET error='任意历史展示内容' WHERE stage='merge'")
        db.setup()
        self.assertEqual(self.client.get(self.preflight).status_code, 200)
        with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="88"):
            self.assertEqual(
                self.client.post(self.transition, json=self.request).status_code, 409
            )
        self.assertEqual(
            self.client.post(
                self.transition, json={**self.request, "target": "test"}
            ).status_code,
            422,
        )
        self.advance("new.txt", "新版本")
        self.assertEqual(
            self.client.post(self.transition, json=self.request).status_code, 409
        )
        with db.connect(write=True) as conn:
            self.assertIsNone(db.merge_repair(conn, "P0001", self.number))
            conn.execute("UPDATE merge_authorizations SET failure='cancelled'")
        self.assertEqual(self.client.get(self.preflight).status_code, 409)
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM merge_authorizations")
        self.assertEqual(self.client.get(self.preflight).status_code, 409)

    def test_conflict_concurrent_admin_confirmations_create_only_one_task(self):
        self.start_conflict(enqueue=False)

        def submit(_):
            return self.client.post(self.transition, json=self.request).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(submit, range(2))), [200, 409])
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM merge_repairs").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM events WHERE kind='resolve_conflict'"
                ).fetchone()[0],
                1,
            )

    def test_conflict_claim_rechecks_authorization_before_starting_agent(self):
        self.start_conflict()
        with db.connect(write=True) as conn:
            conn.execute("UPDATE merge_authorizations SET revoked=1")
        with patch("bugpilot.agents.resolve") as resolve:
            [result] = worker.run()
        resolve.assert_not_called()
        self.assertEqual(result["result"], "manual")
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)

    def test_conflict_candidate_shared_web_and_mobile_source_validation(self):
        from bugpilot import preview
        from bugpilot.previews import shared, wechat

        oid = self.candidate()
        branch = self.member.get(self.detail).json()["preview"]["branch"]
        home = self.root / "git-home"
        home.mkdir()
        row = {
            "project_id": "P0001",
            "number": self.number,
            "branch": branch,
            "fix": oid,
        }
        repo = wechat._repo(row, home)
        req = preview.Request(40, "P0001", self.number, repo, oid)
        preview._check_snapshot_ref(req, home)
        self.assertEqual(
            set(shared.changed_files(self.repo, oid)), {"letter.txt", "paging.txt"}
        )
        self.assertTrue(shared.watch_missed(self.repo, oid, ["docs"]))
        self.assertFalse(shared.watch_missed(self.repo, oid, ["letter.txt"]))
        with db.connect(write=True) as conn:
            self.assertTrue(shared.conflict_source_matches(conn, row))
            conn.execute("UPDATE merge_repairs SET base=original_fix")
            self.assertFalse(shared.conflict_source_matches(conn, row))
        with self.assertRaises(shared.PreviewError):
            wechat._repo(row, home)
        with self.assertRaises(shared.PreviewError):
            preview._check_snapshot_ref(req, home)

    def test_conflict_confirmation_respects_disabled_auto_merge_and_hides_old_hint(
        self,
    ):
        self.candidate()
        self.assertEqual(
            self.client.patch(
                "/api/projects/P0001", json={"auto_merge": False}
            ).status_code,
            200,
        )
        self.confirm()
        self.assertEqual(len(self.merges()), 1)
        self.assertIsNone(
            self.member.get(self.detail).json()["conflict_progress"]["merge_id"]
        )
        [closed] = self.member.get("/api/bugs", params={"status": "closed"}).json()[
            "bugs"
        ]
        self.assertIsNone(closed.get("merge_hint"))
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.tip)

    def test_conflict_repair_retests_then_advances_original_and_baseline(self):
        oid = self.candidate()
        candidate_branch = self.member.get(self.detail).json()["preview"]["branch"]
        self.assertEqual(
            self.client.post(self.transition, json=self.decision()).status_code, 403
        )
        self.assertEqual(
            self.member.post(self.transition, json=self.old).status_code, 409
        )
        self.confirm()
        [result] = worker.drain_merges()
        self.assertEqual(result["result"], "merged", result)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), oid)
        self.git(self.repo, "merge-base", "--is-ancestor", self.fix, "main")
        self.assertEqual(self.written_repair_oid(), oid)
        commits = self.recorded_commits()
        self.assertIn([f"client: {self.fix}"], commits)
        self.assertIn([f"client: {oid}"], commits)
        self.assert_cleaned(
            branches=[self.original, candidate_branch],
            tasks=["bug-P0001-2", "bug-P0001-3"],
        )
        self.assertEqual((self.repo / "letter.txt").read_text(), self.combined)
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)
        self.assertTrue(
            self.client.get(self.detail).json()["conflict_progress"]["written"]
        )

    def advance(self, name, content):
        (self.repo / name).write_text(content)
        self.git(self.repo, "add", name)
        self.git(self.repo, "commit", "-qm", "baseline changes again")
        return self.git(self.repo, "rev-parse", "main")

    def test_conflict_repair_related_file_needs_failure_and_recheck(self):
        self.start_conflict()

        def edit(work):
            (work / "paging.txt").write_text("新分页兼容翻页限制\n\n中间行\n\n新页尾\n")

        result = self.resolve(edit)
        self.assertEqual(result["result"], "manual", result)
        self.assertIn("补改原因", result["error"])
        self.assertEqual(
            self.client.post(self.transition, json={"action": "retry"}).status_code, 200
        )
        result = self.resolve(
            edit,
            [
                "首次失败：翻页单测失败",
                "补改原因：paging.txt 未检查边界",
                "自测通过：分页用例通过",
            ],
        )
        self.assertEqual(result["result"], "modified", result)

    def test_conflict_repair_refuses_unsafe_changes_and_incomplete_verification(self):
        self.start_conflict()
        for name, edit, checks in (
            ("新增文件", lambda w: (w / "unrelated.txt").write_text("new"), None),
            (
                "遗留标记",
                lambda w: (w / "letter.txt").write_text("<<<<<<< base\n"),
                None,
            ),
            ("删除", lambda w: (w / "letter.txt").unlink(), None),
            ("改了分支", lambda w: self.git(w, "checkout", "-qb", "wrong"), None),
            ("未复验", None, ["测试失败"]),
            ("缺报告", None, []),
        ):
            with self.subTest(name=name):
                result = self.resolve(edit, checks)
                self.assertEqual(
                    (result["result"], result["commits"]), ("manual", []), result
                )
                self.assertFalse(
                    self.member.get(self.detail).json()["preview"]["commit"]
                )
                self.assertEqual(
                    self.client.post(
                        self.transition, json={"action": "retry"}
                    ).status_code,
                    200,
                )

    def test_conflict_repair_rejected_candidate_cannot_authorize_late_release(self):
        self.candidate()
        old = self.decision()
        rejected = self.member.post(
            self.transition, json={**self.decision("reopen"), "text": "仍能翻页"}
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "pending")
        detail = self.member.get(self.detail).json()
        self.assertFalse(detail["preview"]["commit"])
        self.assertIsNone(detail["preview"]["acceptance_run_id"])
        self.assertIn("仍能翻页", detail["events"][-1]["text"])
        self.assertEqual(self.member.post(self.transition, json=old).status_code, 409)
        self.assertEqual(self.resolve()["result"], "modified")
        self.release("重新测试")
        self.assertEqual(self.member.post(self.transition, json=old).status_code, 409)

    def test_conflict_repair_related_drift_queues_exactly_one_clean_retest_without_pi(
        self,
    ):
        oid = self.candidate()
        old = self.decision()
        tip = self.advance("letter.txt", "先合入的功能\n\n中间行\n\n更新页尾\n")
        self.confirm()
        self.assertEqual(worker.drain_merges(), [])
        self.assertEqual(len(self.merges()), 1)
        self.assertIn("重新生成复测版本", self.events()[-1])
        detail = self.client.get(self.detail).json()
        self.assertEqual(detail["bug"]["status"], "pending")
        self.assertIsNone(detail["conflict_progress"]["merge_id"])
        self.assertIsNone(detail["conflict_run_id"])
        with patch("bugpilot.agents.resolve") as resolve:
            [new] = worker.run()
            self.assertEqual(new["result"], "modified", new)
            resolve.assert_not_called()
        new_oid = new["commits"][0].split(": ")[1]
        self.assertEqual(
            self.git(self.repo, "show", "-s", "--format=%P", new_oid), f"{tip} {oid}"
        )
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)
        self.release("已同步")
        candidate_branch = self.member.get(self.detail).json()["preview"]["branch"]
        self.assertEqual(self.member.post(self.transition, json=old).status_code, 409)
        self.confirm()
        [merged] = worker.drain_merges()
        self.assertEqual(merged["result"], "merged", merged)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), new_oid)
        self.git(self.repo, "merge-base", "--is-ancestor", self.fix, "main")
        self.assertEqual(self.written_repair_oid(), new_oid)
        commits = self.recorded_commits()
        self.assertIn([f"client: {self.fix}"], commits)
        self.assertIn([f"client: {oid}"], commits)
        self.assertIn([f"client: {new_oid}"], commits)
        self.assert_cleaned(
            branches=[self.original, candidate_branch],
            tasks=["bug-P0001-2", "bug-P0001-3", "bug-P0001-4"],
        )
        self.assertEqual(
            (self.repo / "letter.txt").read_text(),
            self.combined.replace("页尾", "更新页尾"),
        )

    def test_conflict_repair_reverted_helper_still_invalidates_retest(self):
        self.candidate()
        self.confirm()
        old = (self.repo / "paging.txt").read_text()
        self.advance("paging.txt", "临时变更\n")
        self.advance("paging.txt", old)
        [result] = worker.drain_merges()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("重新复测", self.merges()[-1]["summary"])
        self.assertEqual(
            self.member.get(self.detail).json()["bug"]["status"], "pending"
        )
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)

    def test_conflict_repair_unrelated_drift_keeps_acceptance(self):
        oid = self.candidate()
        candidate_branch = self.member.get(self.detail).json()["preview"]["branch"]
        tip = self.advance("elsewhere.txt", "无关更新")
        self.confirm()
        [result] = worker.drain_merges()
        self.assertEqual(result["result"], "merged", result)
        self.assertEqual(
            self.git(self.repo, "show", "-s", "--format=%P", "main"), f"{tip} {oid}"
        )
        self.git(self.repo, "merge-base", "--is-ancestor", self.fix, "main")
        self.assertEqual(self.written_repair_oid(), oid)
        commits = self.recorded_commits()
        self.assertIn([f"client: {self.fix}"], commits)
        self.assertIn([f"client: {oid}"], commits)
        self.assert_cleaned(
            branches=[self.original, candidate_branch],
            tasks=["bug-P0001-2", "bug-P0001-3"],
        )

    def test_conflict_repair_new_conflict_requires_most_recent_admin_decision(self):
        self.candidate()
        tip = self.advance("letter.txt", "又有新变动\n")
        self.confirm()
        [result] = worker.drain_merges()
        self.assertEqual(result["result"], "manual", result)
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(self.client.get(self.preflight).status_code, 409)
        self.assertEqual(
            self.client.post(self.transition, json=self.request).status_code, 409
        )
        response = self.client.get(
            f"{self.detail}/merge-conflict?run_id={result['run_id']}"
        )
        self.assertEqual(response.status_code, 200, response.text)
        plan = response.json()
        self.assertEqual(plan["branch"], self.original)
        again = self.client.post(
            self.transition,
            json={
                "action": "resolve_conflict",
                "expected_run_id": plan["run_id"],
                "expected_revision": plan["revision"],
            },
        )
        self.assertEqual(again.status_code, 200, again.text)
        self.tip = tip
        self.combined = "又有新变动 + " + self.combined
        new = self.resolve()
        self.assertEqual(new["result"], "modified", new)
        new_oid = new["commits"][0].split(": ")[1]
        self.release("再次解决冲突")
        candidate_branch = self.member.get(self.detail).json()["preview"]["branch"]
        self.confirm()
        [merged] = worker.drain_merges()
        self.assertEqual(merged["result"], "merged", merged)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), new_oid)
        self.git(self.repo, "merge-base", "--is-ancestor", self.fix, "main")
        self.assertEqual(self.written_repair_oid(), new_oid)
        commits = self.recorded_commits()
        self.assertIn([f"client: {self.fix}"], commits)
        self.assertIn([f"client: {new_oid}"], commits)
        self.assert_cleaned(
            branches=[self.original, candidate_branch],
            tasks=["bug-P0001-2", "bug-P0001-3", "bug-P0001-4"],
        )

    def test_conflict_repair_moved_candidate_cannot_close(self):
        self.candidate()
        branch = self.member.get(self.detail).json()["preview"]["branch"]
        self.git(self.repo, "update-ref", f"refs/heads/{branch}", self.tip)
        self.assertEqual(
            self.member.post(self.transition, json=self.decision()).status_code, 409
        )
        self.assertEqual(len(self.merges()), 1)

    def test_conflict_repair_dirty_original_preserved(self):
        self.candidate()
        path = self.root / "worktrees" / "bug-P0001-2" / "client" / "letter.txt"
        path.write_text("草稿")
        self.confirm()
        [result] = worker.drain_merges()
        self.assertEqual(result["result"], "manual")
        self.assertEqual(path.read_text(), "草稿")
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), self.fix)

    def test_conflict_repair_revocation_between_writes_blocks_baseline(self):
        oid = self.candidate()
        self.confirm()
        uid = self.member.get("/api/me").json()["id"]
        apply = worker.mergeback._apply

        def revoke_then_apply(*args):
            self.assertEqual(
                self.client.delete(f"/api/team/members/{uid}").status_code, 200
            )
            return apply(*args)

        with patch.object(worker.mergeback, "_apply", side_effect=revoke_then_apply):
            [result] = worker.drain_merges()
        self.assertEqual(result["result"], "manual")
        self.assertIn("授权", result["error"])
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), oid)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.tip)

    def test_conflict_repair_records_partial_success(self):
        oid = self.candidate()
        self.confirm()
        with patch("bugpilot.mergeback._apply", side_effect=OSError("blocked")):
            [result] = worker.drain_merges()
        self.assertEqual(result["result"], "manual", result)
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), oid)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.tip)
        self.assertTrue(
            self.client.get(self.detail).json()["conflict_progress"]["written"]
        )

    def interrupt_merge(self, after_both):
        oid = self.candidate()
        self.confirm()
        job = worker._claim_merge()
        apply = worker.mergeback._apply

        def interrupt(*args, **kwargs):
            if after_both:
                apply(*args, **kwargs)
            raise KeyboardInterrupt

        with (
            patch("bugpilot.mergeback._apply", side_effect=interrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            worker._execute_merge(job)
        self.assertEqual(self.git(self.repo, "rev-parse", self.original), oid)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET heartbeat=0 WHERE id=?", (job["id"],))
            if not after_both:
                conn.execute("UPDATE merge_repairs SET written='',planned_tip=''")
            worker.recover(conn, scope="merge")
        self.assertEqual(worker.drain_merges(), [])
        self.assertEqual(
            self.git(self.repo, "rev-parse", "main"), oid if after_both else self.tip
        )
        self.assertTrue(
            self.client.get(self.detail).json()["conflict_progress"]["written"]
        )
        self.assertEqual(
            self.merges()[-1]["result"], "merged" if after_both else "manual"
        )

    def test_conflict_repair_recovers_only_origin(self):
        self.interrupt_merge(False)

    def test_conflict_repair_recovers_both_writes(self):
        self.interrupt_merge(True)

    def queue_nonconflicting_draft(self):
        path = self.repo / "notes.txt"
        base = "修复前\n\n第二段\n\n第三段\n\n草稿前\n"
        path.write_text(base)
        self.git(self.repo, "add", "notes.txt")
        self.git(self.repo, "commit", "-qm", "Add notes")
        tip = self.git(self.repo, "rev-parse", "main")
        self.fix = self.repair("notes.txt", base.replace("修复前", "已修复"), round=2)
        draft = base.replace("草稿前", "开发者草稿")
        path.write_text(draft)
        self.enable()
        self.release()
        self.close().assert_called_once()
        return path, tip, draft

    def test_nonconflicting_draft_waits_and_automatically_merges_after_commit(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        index = self.repo / ".git/index"
        before_index = index.read_bytes(), index.stat().st_mtime_ns
        with patch.object(worker, "repair") as repair:
            results = worker.run(scheduled=True)
            self.assertEqual(
                (index.read_bytes(), index.stat().st_mtime_ns), before_index
            )
            self.assertEqual([item["result"] for item in results], ["waiting"])
            [waiting] = self.merges()
            self.assertEqual(waiting["result"], "waiting")
            self.assertEqual(
                (results[0]["run_id"], results[0]["project_id"], results[0]["stage"]),
                (waiting["id"], "P0001", "merge"),
            )
            self.assertEqual(waiting["finished_at"], "")
            self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
            self.assertEqual(self.git(self.repo, "diff", "--cached", "--name-only"), "")
            self.assertEqual(self.git(self.repo, "stash", "list"), "")
            self.assertEqual(path.read_text(), draft)
            events = self.events()
            self.assertTrue(any("等待合入" in text for text in events))
            with patch.object(
                worker.mergeback, "merge", wraps=worker.mergeback.merge
            ) as merge:
                self.assertEqual(worker.run(scheduled=True), [])
                merge.assert_called_once()
            self.assertEqual(self.events(), events)

            self.git(self.repo, "add", "notes.txt")
            self.git(self.repo, "commit", "-qm", "Developer commit")
            self.assertEqual(
                [item["result"] for item in worker.run(scheduled=True)], ["merged"]
            )
            repair.assert_not_called()
        [merged] = self.merges()
        self.assertEqual(merged["id"], waiting["id"])
        self.assertEqual(merged["result"], "merged")
        self.assertEqual(path.read_text(), draft.replace("修复前", "已修复"))
        self.git(self.repo, "merge-base", "--is-ancestor", self.fix, "main")

    def test_waiting_merge_enqueues_merge_waiting_only_once(self):
        from bugpilot import notify

        self.queue_nonconflicting_draft()
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, True)
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(?,?,?)",
                (admin_id, "woar_admin_001", "管理员"),
            )
            conn.execute("DELETE FROM notifications")
        with (
            patch.object(worker, "repair"),
            patch.object(notify, "drain"),
            patch.object(notify, "wake") as wake,
        ):
            results = worker.run(scheduled=True)
            self.assertEqual([item["result"] for item in results], ["waiting"])
            self.assertEqual(worker.run(scheduled=True), [])
        wake.assert_called_once()
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT event, chat_id, content FROM notifications ORDER BY id"
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "merge.waiting")
        self.assertEqual(rows[0]["chat_id"], "woar_admin_001")
        self.assertIn("等待合入", rows[0]["content"])

    def test_waiting_merge_respects_auto_merge_switch_when_retried(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        [waiting] = worker.drain_requests(wait=False)
        self.assertEqual(waiting["result"], "waiting")
        off = self.client.patch("/api/projects/P0001", json={"auto_merge": False})
        self.assertEqual(off.status_code, 200, off.text)
        [stopped] = worker.drain_requests(wait=False)
        self.assertEqual(stopped["result"], "manual")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(path.read_text(), draft)
        self.assertEqual(worker.drain_requests(wait=False), [])

    def test_waiting_reporter_merge_cannot_revive_after_regrant(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        [waiting] = worker.drain_merges(wait=False)
        self.assertEqual(waiting["result"], "waiting")
        other = projects.register(self.base.fixture("other"), [], allow_model_data=True)
        uid = self.member.get("/api/me").json()["id"]
        for granted in ([other.id], [other.id, "P0001"]):
            saved = self.client.put(
                f"/api/team/members/{uid}/projects", json={"projects": granted}
            )
            self.assertEqual(saved.status_code, 200, saved.text)
        with patch.object(
            worker.mergeback, "merge", side_effect=AssertionError
        ) as merge:
            [result] = worker.drain_merges(wait=False)
            merge.assert_not_called()
        self.assertEqual(result["result"], "manual")
        self.assertIn("授权", result["error"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(path.read_text(), draft)

    def test_claimed_merge_rechecks_reporter_membership_before_writing_git(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        job = worker._claim_merge()
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM members WHERE project_id='P0001'")
        with patch.object(
            worker.mergeback, "merge", side_effect=AssertionError
        ) as merge:
            result = worker._execute_merge(job)
            merge.assert_not_called()
        self.assertEqual(result["result"], "manual")
        self.assertIn("授权", result["error"])

    def test_revocation_during_git_preflight_stops_the_final_baseline_write(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        uid = self.member.get("/api/me").json()["id"]
        before = self.git(self.repo, "rev-parse", "main")
        apply = worker.mergeback._apply
        revoked = []

        def revoke_then_apply(*args, **kwargs):
            revoked.append(self.client.delete(f"/api/team/members/{uid}").status_code)
            return apply(*args, **kwargs)

        with patch.object(worker.mergeback, "_apply", side_effect=revoke_then_apply):
            [result] = worker.drain_merges(wait=False)
        self.assertEqual(revoked, [200])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)
        self.assertFalse((self.repo / "fix.txt").exists())
        self.assertEqual(result["result"], "manual")
        self.assertIn("授权", result["error"])

    def test_revoking_reporter_does_not_cancel_an_explicit_admin_merge(self):
        info = self.client.get(self.detail).json()["preview"]
        with patch.object(worker, "wake_merges"):
            response = self.client.post(
                self.transition,
                json={
                    "action": "close",
                    "merge": True,
                    "expected_revision": info["revision"],
                },
            )
        self.assertEqual(response.status_code, 200, response.text)
        uid = self.member.get("/api/me").json()["id"]
        self.assertEqual(
            self.client.delete(f"/api/team/members/{uid}").status_code, 200
        )
        [result] = worker.drain_merges(wait=False)
        self.assertEqual(result["result"], "merged")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.fix)

    def test_worker_rejects_invalidated_release_even_when_commit_matches(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='failed' WHERE stage='release'")
        with patch.object(
            worker.mergeback, "merge", side_effect=AssertionError
        ) as merge:
            [result] = worker.drain_merges(wait=False)
            merge.assert_not_called()
        self.assertEqual(result["result"], "manual")
        self.assertIn("验收", result["error"])

    def test_waiting_merge_blocks_retarget_until_admin_cancels_exact_run(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        worker.drain_merges(wait=False)
        [waiting] = self.merges()
        self.git(self.repo, "branch", "develop")
        project = "/api/projects/P0001"
        unchanged = self.client.patch(project, json={"main_branch": "main"})
        self.assertEqual(unchanged.status_code, 200, unchanged.text)
        change = {"main_branch": "develop"}
        self.assertEqual(self.client.patch(project, json=change).status_code, 409)
        with self.assertRaisesRegex(ValueError, "等待合入"):
            projects.register(self.repo, [], main_branch="develop")
        cancel = {"action": "cancel_merge", "expected_run_id": waiting["id"]}
        self.assertEqual(
            self.member.post(self.transition, json=cancel).status_code, 403
        )
        for rid in (None, waiting["id"] + 1):
            stale = self.client.post(
                self.transition, json={**cancel, "expected_run_id": rid}
            )
            self.assertEqual(stale.status_code, 409)
        self.assertEqual(
            self.client.post(self.transition, json=cancel).status_code, 200
        )
        self.assertEqual(
            self.client.post(self.transition, json=cancel).status_code, 409
        )
        self.assertEqual(self.merges()[0]["result"], "manual")
        self.assertEqual(self.client.patch(project, json=change).status_code, 200)
        self.assertEqual(worker.drain_merges(wait=False), [])
        self.assertEqual(self.git(self.repo, "rev-parse", "develop"), tip)
        self.assertEqual(path.read_text(), draft)

    def test_cli_switch_off_cannot_be_undone_for_an_existing_waiter(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        worker.drain_merges(wait=False)
        self.assertFalse(projects.register(self.repo, [], auto_merge=False).auto_merge)
        self.enable()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET analysis='管理员关闭时确认合入' WHERE stage='merge'"
            )
        with patch.object(worker.mergeback, "merge") as merge:
            [stopped] = worker.drain_merges(wait=False)
            merge.assert_not_called()
        self.assertEqual(stopped["result"], "manual")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(path.read_text(), draft)

    def test_switch_off_cannot_race_an_already_claimed_reporter_merge(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        job = worker._claim_merge()
        self.assertIsNotNone(job)
        project = "/api/projects/P0001"
        blocked = self.client.patch(project, json={"auto_merge": False})
        self.assertEqual(blocked.status_code, 409, blocked.text)
        self.assertTrue(self.client.get(project).json()["auto_merge"])
        self.assertEqual(worker._execute_merge(job)["result"], "merged")
        self.assertEqual(
            self.client.patch(project, json={"auto_merge": False}).status_code, 200
        )

    def test_replaced_checkout_at_same_path_cannot_inherit_merge(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        before = self.git(self.repo, "rev-parse", "main")
        original = self.repo / ".git"
        saved = self.repo / ".original-git"
        original.rename(saved)
        try:
            original.mkdir()
            with patch.object(worker.mergeback, "merge") as merge:
                [stopped] = worker.drain_merges(wait=False)
                merge.assert_not_called()
            self.assertEqual(stopped["result"], "manual")
            self.assertIn("仓库", stopped["error"])
        finally:
            original.rmdir()
            saved.rename(original)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)

    def test_missing_or_stale_revision_cannot_publish_or_merge_another_repair(self):
        old = self.client.get(self.detail).json()["preview"]
        self.fix = self.repair("more.txt", "new\n", round=2)
        for body in (
            {"action": "close", "merge": True, "expected_run_id": None},
            {"action": "release", "version": "test"},
        ):
            for expected in ({}, {"expected_revision": old["revision"]}):
                with self.subTest(body=body, expected=expected):
                    response = self.client.post(
                        self.transition, json={**body, **expected}
                    )
                    self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.merges(), [])
        current = self.client.get(self.detail).json()
        self.assertEqual(current["bug"]["status"], "modified")
        self.assertFalse(any(run["stage"] == "release" for run in current["runs"]))

    def test_reporter_cannot_merge_if_target_changed_after_view(self):
        self.enable()
        self.release()
        seen = self.member.get(self.detail).json()["preview"]
        self.git(self.repo, "branch", "develop")
        self.assertEqual(
            self.client.patch(
                "/api/projects/P0001", json={"main_branch": "develop"}
            ).status_code,
            200,
        )
        for expected in ({}, {"expected_revision": seen["revision"]}):
            stale = self.member.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_run_id": seen["acceptance_run_id"],
                    **expected,
                },
            )
            self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.member.get(self.detail).json()["bug"]["status"], "retest")

    def test_waiting_merge_rechecks_target_even_if_settings_guard_is_bypassed(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        worker.drain_merges(wait=False)
        self.git(self.repo, "branch", "develop")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET repos=json_set(repos,'$[0].branch','develop') WHERE id='P0001'"
            )
        with patch.object(worker.mergeback, "merge") as merge:
            [result] = worker.drain_merges(wait=False)
            merge.assert_not_called()
        self.assertEqual(result["result"], "manual")
        self.assertEqual(self.git(self.repo, "rev-parse", "develop"), tip)
        self.assertEqual(path.read_text(), draft)

    def test_legacy_queue_or_forged_admin_note_is_not_authorization(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM merge_authorizations")
            conn.execute(
                "UPDATE runs SET analysis='管理员关闭时确认合入' WHERE stage='merge'"
            )
        with patch.object(worker.mergeback, "merge") as merge:
            [result] = worker.drain_merges(wait=False)
            merge.assert_not_called()
        self.assertEqual(result["result"], "manual")
        self.assertIn("授权", result["error"])

    def test_upgrade_terminalizes_old_waiting_and_queued_merges_before_unlock(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        with db.connect(write=True) as conn:
            conn.execute("PRAGMA user_version=0")
            conn.execute("DROP TABLE merge_authorizations")
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,analysis) "
                "SELECT project_id,number,stage,'waiting',started_at,heartbeat,branch,'管理员关闭时确认合入' "
                "FROM runs WHERE stage='merge'"
            )
        db.setup()
        db.setup()
        stopped = self.merges()
        self.assertEqual([row["result"] for row in stopped], ["manual", "manual"])
        self.assertTrue(all(row["finished_at"] for row in stopped))
        self.assertEqual(sum("缺少可核对的授权" in msg for msg in self.events()), 2)
        self.assertEqual(worker.drain_merges(wait=False), [])
        self.assertNotEqual(self.git(self.repo, "rev-parse", "main"), self.fix)

    def test_draft_during_an_unfinished_git_operation_is_manual(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        marker = self.repo / ".git/MERGE_HEAD"
        marker.write_text(f"{self.fix}\n")
        [stopped] = worker.drain_requests(wait=False)
        self.assertEqual(stopped["result"], "manual")
        self.assertIn("未完成的 Git 操作", stopped["error"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(marker.read_text(), f"{self.fix}\n")
        self.assertEqual(path.read_text(), draft)

    def test_waiting_merge_refuses_a_changed_repair_head(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        [waiting] = worker.drain_requests(wait=False)
        self.assertEqual(waiting["result"], "waiting")
        work = self.root / "repair-2"
        (work / "notes.txt").write_text("改动发生在验收之后\n")
        self.git(work, "commit", "-qam", "Changed after acceptance")
        [stopped] = worker.drain_requests(wait=False)
        self.assertEqual(stopped["result"], "manual")
        self.assertIn("验收提交不一致", stopped["error"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assertEqual(path.read_text(), draft)
        self.assertEqual(worker.drain_requests(wait=False), [])

    def test_switch_is_off_by_default_and_admin_only(self):
        project = self.client.get("/api/projects/P0001").json()
        self.assertFalse(project["auto_merge"])
        denied = self.member.patch("/api/projects/P0001", json={"auto_merge": True})
        self.assertEqual(denied.status_code, 403)
        self.enable()
        self.assertTrue(self.client.get("/api/projects/P0001").json()["auto_merge"])
        off = self.client.patch("/api/projects/P0001", json={"auto_merge": False})
        self.assertFalse(off.json()["auto_merge"])

    def test_bound_test_version_merges_after_reporter_closes(self):
        self.enable()
        self.release()
        with db.connect() as conn:
            bound = conn.execute(
                "SELECT * FROM runs WHERE number=? AND stage='release'", (self.number,)
            ).fetchone()
        self.assertEqual(bound["result"], "released")
        self.assertEqual(bound["summary"], "1.4.2-beta.1")
        self.assertEqual(json.loads(bound["commits"]), [self.fix])
        acceptance = self.member.get(self.detail).json()["preview"]
        self.assertFalse(acceptance["enabled"])  # no isolated preview for this repo
        self.assertTrue(acceptance["auto_merge"])
        self.assertTrue(acceptance["merge_on_close"])
        self.assertEqual(acceptance["target_branch"], "main")
        self.close().assert_called_once()
        [merge] = self.merges()
        self.assertEqual(merge["result"], "queued")
        self.assertEqual(json.loads(merge["commits"]), [self.fix])
        results = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.fix)
        self.assertIsNone(self.client.get(self.detail).json().get("merge_hint"))
        # The developer's uncommitted draft in the business checkout survives.
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)
        self.assertTrue((self.repo / "fix.txt").is_file())

    def test_baseline_that_moved_on_gets_a_merge_commit(self):
        self.enable()
        self.release()
        (self.repo / "notes.txt").write_text("developer kept working\n")
        self.git(self.repo, "add", "notes.txt")
        self.git(self.repo, "commit", "-qm", "Developer change after the repair")
        moved = self.git(self.repo, "rev-parse", "main")
        self.close().assert_called_once()
        results = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        tip = self.git(self.repo, "rev-parse", "main")
        self.assertEqual(
            self.git(self.repo, "show", "-s", "--format=%P", tip).split(),
            [moved, self.fix],
        )
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)

    def test_switch_off_closes_without_merging(self):
        self.release()
        self.assertFalse(self.member.get(self.detail).json()["preview"]["auto_merge"])
        self.close().assert_not_called()
        self.assertEqual(self.merges(), [])
        self.assertNotEqual(self.git(self.repo, "rev-parse", "main"), self.fix)

    def test_manual_merge_on_paused_project_updates_views_but_keeps_history(self):
        self.start_conflict(enqueue=False)
        [run] = self.merges()
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET enabled=0 WHERE id='P0001'")
            # Historical conflicts predate the structured failure code.
            conn.execute("UPDATE merge_authorizations SET failure=''")
        before = self.client.get(self.detail).json()
        self.assertIsNone(before["conflict_run_id"])
        self.assertEqual(before.get("merge_hint"), "manual")
        original = self.client.get("/api/runs/page").json()["runs"][0]
        self.assertEqual(original["id"], run["id"])
        self.assertEqual(original["result"], "manual")
        self.assertIn("合并冲突", original["error"])
        self.assertNotIn("merge_hint", original)
        self.git(self.repo, "merge", "-q", "--no-edit", "-X", "theirs", self.fix)
        self.git(self.repo, "commit", "-q", "--allow-empty", "-m", "later change")
        for client in (self.client, self.member):
            for params in ({}, {"project_id": "P0001"}):
                page = client.get("/api/bugs", params={"status": "closed", **params})
                [item] = page.json()["bugs"]
                self.assertEqual(item.get("merge_hint"), "manually_merged")
                runs = client.get("/api/runs/page", params=params).json()["runs"]
                self.assertEqual(runs[0], original | {"merge_hint": "manually_merged"})
                self.assertFalse(any("merge_hint" in row for row in runs[1:]))
            detail = client.get(self.detail).json()
            self.assertEqual(detail.get("merge_hint"), "manually_merged")
            self.assertEqual(detail["bug"], before["bug"])
            self.assertEqual(detail["events"], before["events"])
            self.assertIsNone(detail["conflict_run_id"])
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET enabled=1 WHERE id='P0001'")
        self.assertIsNone(self.client.get(self.detail).json()["conflict_run_id"])
        self.assertEqual([dict(r) for r in self.merges()], [dict(run)])
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)
        with patch("bugpilot.mergeback._git_result", side_effect=OSError):
            self.assertEqual(
                self.client.get(self.detail).json()["merge_hint"], "manual"
            )
            self.assertEqual(
                self.client.get("/api/runs/page").json()["runs"][0], original
            )
        with db.connect(write=True) as conn:
            conn.execute("UPDATE merge_authorizations SET target_branch='old-target'")
        self.assertEqual(self.client.get(self.detail).json()["merge_hint"], "manual")

    def test_manual_fast_forward_without_a_merge_run_uses_the_registered_branch(self):
        self.release()
        self.close().assert_not_called()
        self.git(self.repo, "checkout", "-qb", "unrelated")
        self.git(self.repo, "merge", "-q", "--ff-only", self.fix)
        self.assertIsNone(self.client.get(self.detail).json().get("merge_hint"))
        old = self.git(self.repo, "rev-parse", "main")
        self.git(self.repo, "branch", "-f", "main", self.fix)
        self.assertEqual(
            self.member.get(self.detail).json().get("merge_hint"), "manually_merged"
        )
        with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="isolated"):
            self.assertIsNone(self.member.get(self.detail).json().get("merge_hint"))
        self.git(self.repo, "branch", "-f", "main", old)
        self.assertIsNone(self.member.get(self.detail).json().get("merge_hint"))
        self.assertEqual(self.merges(), [])

    def test_newer_repair_after_release_is_not_merged(self):
        self.enable()
        self.release()
        self.repair("other.txt", "second attempt\n", round=2)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest',test_version='1.4.2-beta.1' WHERE number=?",
                (self.number,),
            )
        self.assertFalse(
            self.member.get(self.detail).json()["preview"]["merge_on_close"]
        )
        self.close().assert_not_called()
        self.assertEqual(self.merges(), [])
        self.assertTrue(any("没有与当前修复提交绑定" in text for text in self.events()))

    def test_test_version_released_before_upgrade_is_not_merged(self):
        self.enable()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest',test_version='manual-build' WHERE number=?",
                (self.number,),
            )
        self.close().assert_not_called()
        self.assertEqual(self.merges(), [])
        self.assertTrue(any("请手动合并分支" in text for text in self.events()))

    def test_multi_commit_repair_is_left_for_a_human(self):
        self.enable()
        self.record("bugpilot/bug-P0001-1", [f"{self.repo.name}: {self.fix}"] * 2)
        self.release()
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM runs WHERE number=? AND stage='release'",
                    (self.number,),
                ).fetchone()
            )
        self.close().assert_not_called()
        self.assertEqual(self.merges(), [])
        self.assertTrue(any("需手动合并" in text for text in self.events()))

    def test_multi_repo_project_is_left_for_a_human(self):
        backend = self.base.fixture("backend")
        before = self.git(backend, "rev-parse", "main")
        self.enable()
        updated = projects.register(
            self.repo, [backend], "测试项目", allow_model_data=True
        )
        self.assertFalse(updated.auto_merge)
        denied = self.client.patch("/api/projects/P0001", json={"auto_merge": True})
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertIn("多仓库", denied.text)
        self.assertFalse(self.client.get("/api/projects/P0001").json()["auto_merge"])
        # Old installations could persist this combination. Closing must still refuse to merge.
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET auto_merge=1 WHERE id='P0001'")
        self.assertTrue(self.client.get("/api/projects/P0001").json()["auto_merge"])
        self.release()
        self.close().assert_not_called()
        self.assertEqual(self.merges(), [])
        self.assertNotEqual(self.git(self.repo, "rev-parse", "main"), self.fix)
        self.assertEqual(self.git(backend, "rev-parse", "main"), before)
        self.assertTrue(any("多仓库" in text for text in self.events()))

    def test_fix_touching_a_dirty_checkout_goes_manual(self):
        self.enable()
        self.fix = self.repair(
            "pagination.py", "def pages(s, c):\n    return -(-s // c)\n", round=2
        )
        before = self.git(self.repo, "rev-parse", "main")
        self.release()
        self.close().assert_called_once()
        results = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in results], ["manual"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT status FROM bugs WHERE number=?", (self.number,)
                ).fetchone()[0],
                "closed",
            )
        self.git(self.repo, "restore", "--", "pagination.py")
        self.assertEqual(worker.drain_requests(wait=False), [])
        [merge] = self.merges()
        self.assertEqual(merge["result"], "manual")
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)

    def test_preview_copies_never_queue_merges(self):
        self.enable()
        self.release()
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "preview-token"}):
            self.assertFalse(
                self.member.get(self.detail).json()["preview"]["auto_merge"]
            )
            self.close().assert_not_called()
        self.assertEqual(self.merges(), [])

    def test_main_branch_choice_moves_the_merge_target(self):
        self.git(self.repo, "branch", "develop")
        before = self.git(self.repo, "rev-parse", "main")
        self.assertEqual(
            self.client.get("/api/projects/P0001/branches").json(),
            {"branches": ["develop", "main"], "default": "develop"},
        )
        self.assertEqual(
            self.member.get("/api/projects/P0001/branches").status_code, 403
        )
        chosen = self.client.patch(
            "/api/projects/P0001", json={"main_branch": "develop"}
        )
        self.assertEqual(chosen.status_code, 200, chosen.text)
        self.assertEqual(
            (chosen.json()["main_branch"], chosen.json()["repos"][0]["branch"]),
            ("develop", "develop"),
        )
        # 成员看不到主分支与仓库登记，但合入目标对成员可见。
        self.assertFalse(self.member.get("/api/projects/P0001").json()["main_branch"])
        self.fix = self.repair("fix.txt", "accepted fix\n", round=2, base="develop")
        self.enable()
        self.release()
        acceptance = self.member.get(self.detail).json()["preview"]
        self.assertEqual(
            (acceptance["target_branch"], acceptance["merge_on_close"]),
            ("develop", True),
        )
        self.close().assert_called_once()
        results = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        self.assertEqual(self.git(self.repo, "rev-parse", "develop"), self.fix)
        # develop 没有检出：只更新引用，检出的 main 及其未提交草稿都不动。
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)
        self.assertFalse((self.repo / "fix.txt").exists())

    def test_renamed_literal_branch_cannot_become_a_different_merge_target(self):
        self.git(self.repo, "branch", "refs/heads/release")
        chosen = self.client.patch(
            "/api/projects/P0001", json={"main_branch": "refs/heads/release"}
        )
        self.assertEqual(chosen.status_code, 200, chosen.text)
        self.enable()
        self.release()
        self.assertEqual(
            self.member.get(self.detail).json()["preview"]["target_branch"],
            "refs/heads/release",
        )
        self.close().assert_called_once()
        self.git(self.repo, "branch", "-m", "refs/heads/release", "release")
        before = self.git(self.repo, "rev-parse", "release")
        results = worker.drain_requests(wait=False)
        self.assertEqual(self.git(self.repo, "rev-parse", "release"), before)
        self.assertEqual([item["result"] for item in results], ["manual"])

    def test_main_branch_must_be_a_local_branch_and_can_return_to_default(self):
        self.git(self.repo, "branch", "release")
        unknown = self.client.patch("/api/projects/P0001", json={"main_branch": "nope"})
        self.assertEqual(unknown.status_code, 409)
        self.assertIn("没有可用作主分支的本地分支 nope", unknown.json()["detail"])
        self.git(self.repo, "branch", "bugpilot/bug-P0001-9")
        repair = self.client.patch(
            "/api/projects/P0001", json={"main_branch": "bugpilot/bug-P0001-9"}
        )
        self.assertEqual(repair.status_code, 409)
        chosen = self.client.patch(
            "/api/projects/P0001", json={"main_branch": "release"}
        )
        self.assertEqual(
            (chosen.json()["main_branch"], chosen.json()["repos"][0]["branch"]),
            ("release", "release"),
        )
        self.git(self.repo, "branch", "develop")
        auto = self.client.patch("/api/projects/P0001", json={"main_branch": ""})
        self.assertEqual(auto.status_code, 200, auto.text)
        self.assertEqual(
            (auto.json()["main_branch"], auto.json()["repos"][0]["branch"]),
            ("", "develop"),
        )
        self.assertEqual(
            self.client.get("/api/projects/P0001/branches").json(),
            {"branches": ["develop", "main", "release"], "default": "develop"},
        )

    def test_admin_can_explicitly_merge_on_close_even_without_auto_merge_or_retest(
        self,
    ):
        # 项目 auto_merge 默认关闭且问题停留在 modified（未发布复测）：
        # 管理员传 merge=True 关闭后，Worker 仍能把单仓唯一修复提交合入本地主分支。
        self.assertFalse(self.client.get("/api/projects/P0001").json()["auto_merge"])
        info = self.client.get(self.detail).json()["preview"]
        self.assertTrue(info["can_merge_on_close"])
        self.assertFalse(info["auto_merge"])
        with patch("bugpilot.worker.wake_merges") as wake:
            closed = self.client.post(
                self.transition,
                json={
                    "action": "close",
                    "expected_run_id": None,
                    "merge": True,
                    "expected_revision": info["revision"],
                },
            )
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["status"], "closed")
        wake.assert_called_once()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET analysis='展示文案已更新' WHERE stage='merge'"
            )
        results = worker.drain_merges(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.fix)
        self.assertEqual((self.repo / "pagination.py").read_text(), self.draft)

    def test_admin_retest_close_defaults_to_no_merge_even_with_auto_merge_enabled(
        self,
    ):
        self.enable()
        self.release()
        before = self.git(self.repo, "rev-parse", "main")
        acceptance_id = self.client.get(self.detail).json()["preview"][
            "acceptance_run_id"
        ]
        with patch("bugpilot.worker.wake_merges") as wake:
            closed = self.client.post(
                self.transition,
                json={"action": "close", "expected_run_id": acceptance_id},
            )
        self.assertEqual(closed.status_code, 200, closed.text)
        wake.assert_not_called()
        self.assertEqual(self.merges(), [])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), before)

    def test_merge_runs_immediately_while_repair_holds_worker_lock(self):
        self.enable()
        self.release()
        # 模拟同一项目的另一个问题正在执行长耗时 AI 修复并长期占用 worker.lock。
        other = self.base.submit(description="并发修复中的问题")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='fixing' WHERE project_id='P0001' AND number=?",
                (other,),
            )
            repair_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',?,'agent','running',?,?,'bugpilot/bug-P0001-99')",
                (other, db.now(), int(worker.time.time())),
            ).lastrowid
        self.close().assert_called_once()
        # 仅修复在跑时 scan-schedule 为 running=True；即使锁住 worker.lock，合并也能立即执行。
        with (db.home() / "worker.lock").open("a") as lock:
            worker.fcntl.flock(lock, worker.fcntl.LOCK_EX | worker.fcntl.LOCK_NB)
            results = worker.drain_merges(wait=False)
        self.assertEqual([item["result"] for item in results], ["merged"])
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), self.fix)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE id=?", (repair_id,)
                ).fetchone()[0],
                "running",
            )

    def test_scheduled_run_still_retries_waiting_merge_when_worker_lock_is_busy(self):
        path, tip, draft = self.queue_nonconflicting_draft()
        with (db.home() / "worker.lock").open("a") as lock:
            worker.fcntl.flock(lock, worker.fcntl.LOCK_EX | worker.fcntl.LOCK_NB)
            first = worker.run(scheduled=True)
            self.assertEqual([item["result"] for item in first], ["waiting"])
            self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
            self.git(self.repo, "add", "notes.txt")
            self.git(self.repo, "commit", "-qm", "Developer commit")
            second = worker.run(scheduled=True)
            self.assertEqual([item["result"] for item in second], ["merged"])
        self.assertEqual(path.read_text(), draft.replace("修复前", "已修复"))
        self.git(self.repo, "merge-base", "--is-ancestor", self.fix, "main")

    def test_merges_remain_globally_serial_under_merge_lock_and_index(self):
        self.enable()
        self.release()
        self.close().assert_called_once()
        with (db.home() / "merge.lock").open("a") as lock:
            worker.fcntl.flock(lock, worker.fcntl.LOCK_EX | worker.fcntl.LOCK_NB)
            self.assertEqual(worker.drain_merges(wait=False), [])
        # 手动把合入标记为 running，校验同库无法并发插入第二条 running 合入，且 _claim_merge 返回空。
        merge_id = self.merges()[0]["id"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET result='running', heartbeat=? WHERE id=?",
                (int(worker.time.time()), merge_id),
            )
            with self.assertRaises(worker.sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                    "VALUES('P0001',?,'merge','running',?,?,'bugpilot/bug-P0001-1')",
                    (self.number, db.now(), int(worker.time.time())),
                )
        self.assertIsNone(worker._claim_merge())
        # 仅 merge 处于 running 时，scan-schedule 不误判为修复运行中。
        self.assertFalse(self.client.get("/api/scan-schedule").json()["running"])
        # 并且不影响 AI 修复正常领取任务。
        other = self.base.submit(description="合并运行中仍可领取修复")
        claimed = worker.claim()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["ticket"]["number"], other)

    def test_merged_fast_forward_cleans_managed_worktree_and_branch_keeping_commits(
        self,
    ):
        self.use_fresh_bug("单仓快进合入后自动清理受管工作树与分支")
        fix, branch, task_dir = self.managed_repair(
            "ff_clean.txt", "fast-forward fix\n", round=2
        )
        self.assert_preserved(branch=branch, fix=fix, task_dir=task_dir)
        self.enable()
        self.release()
        self.close().assert_called_once()
        [result] = worker.drain_merges(wait=False)
        self.assertEqual(result["result"], "merged", result)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), fix)
        self.assertEqual((self.repo / "ff_clean.txt").read_text(), "fast-forward fix\n")
        self.assert_cleaned(branches=[branch], tasks=["bug-P0001-2"])
        commits = self.recorded_commits()
        self.assertIn([f"{self.repo.name}: {fix}"], commits)
        self.assertIn([fix], commits)
        self.assertEqual(self.git(self.repo, "cat-file", "-t", fix), "commit")

    def test_merged_three_way_drift_cleans_managed_worktree_and_branch_keeping_commits(
        self,
    ):
        self.use_fresh_bug("单仓主分支漂移三方合并后自动清理受管工作树与分支")
        fix, branch, task_dir = self.managed_repair(
            "drift_clean.txt", "three-way fix\n", round=2
        )
        self.assert_preserved(branch=branch, fix=fix, task_dir=task_dir)
        self.enable()
        self.release()
        moved = self.advance("other_module.txt", "concurrent baseline commit\n")
        self.close().assert_called_once()
        [result] = worker.drain_merges(wait=False)
        self.assertEqual(result["result"], "merged", result)
        tip = self.git(self.repo, "rev-parse", "main")
        self.assertNotEqual(tip, fix)
        self.assertEqual(
            self.git(self.repo, "show", "-s", "--format=%P", tip).split(),
            [moved, fix],
        )
        self.git(self.repo, "merge-base", "--is-ancestor", fix, "main")
        self.assert_cleaned(branches=[branch], tasks=["bug-P0001-2"])
        commits = self.recorded_commits()
        self.assertIn([f"{self.repo.name}: {fix}"], commits)
        self.assertIn([fix], commits)

    def test_waiting_draft_preserves_managed_worktree_and_branch_until_merged(self):
        path = self.repo / "draft_wait.txt"
        base = "第一段修复前\n\n第二段\n\n第三段\n\n第四段草稿前\n"
        path.write_text(base)
        self.git(self.repo, "add", "draft_wait.txt")
        self.git(self.repo, "commit", "-qm", "Seed draft_wait")
        tip = self.git(self.repo, "rev-parse", "main")
        self.use_fresh_bug("本地未暂存草稿等待合入期间保留工作树与分支")
        fix, branch, task_dir = self.managed_repair(
            "draft_wait.txt", base.replace("第一段修复前", "第一段已修复"), round=2
        )
        draft = base.replace("第四段草稿前", "第四段开发者草稿")
        path.write_text(draft)
        self.enable()
        self.release()
        self.close().assert_called_once()
        [waiting] = worker.drain_merges(wait=False)
        self.assertEqual(waiting["result"], "waiting", waiting)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), tip)
        self.assert_preserved(branch=branch, fix=fix, task_dir=task_dir)

        self.git(self.repo, "add", "draft_wait.txt")
        self.git(self.repo, "commit", "-qm", "Commit local draft")
        [merged] = worker.drain_merges(wait=False)
        self.assertEqual(merged["result"], "merged", merged)
        self.git(self.repo, "merge-base", "--is-ancestor", fix, "main")
        self.assert_cleaned(branches=[branch], tasks=["bug-P0001-2"])

    def test_manual_merges_preserve_managed_worktree_and_branch(self):
        self.enable()

        # 1. 内容冲突导致 manual：保留受管工作树与修复分支
        conflict_file = self.repo / "conflict_keep.txt"
        conflict_file.write_text("原始行\n")
        self.git(self.repo, "add", "conflict_keep.txt")
        self.git(self.repo, "commit", "-qm", "Seed conflict_keep")
        self.use_fresh_bug("内容冲突转人工保留受管工作树与分支")
        fix_conflict, br_conflict, dir_conflict = self.managed_repair(
            "conflict_keep.txt", "修复改动行\n", round=2
        )
        self.advance("conflict_keep.txt", "基线冲突改动行\n")
        self.release("1.5.0-rc.1")
        self.close().assert_called_once()
        [res_conflict] = worker.drain_merges(wait=False)
        self.assertEqual(res_conflict["result"], "manual", res_conflict)
        self.assert_preserved(
            branch=br_conflict, fix=fix_conflict, task_dir=dir_conflict
        )

        # 2. _apply 异常导致 manual：保留受管工作树与修复分支
        self.use_fresh_bug("底层写入异常转人工保留受管工作树与分支")
        fix_err, br_err, dir_err = self.managed_repair(
            "apply_err.txt", "apply failure fix\n", round=3
        )
        self.release("1.5.0-rc.2")
        self.close().assert_called_once()
        with patch("bugpilot.mergeback._apply", side_effect=OSError("disk blocked")):
            [res_err] = worker.drain_merges(wait=False)
        self.assertEqual(res_err["result"], "manual", res_err)
        self.assert_preserved(branch=br_err, fix=fix_err, task_dir=dir_err)

        # 3. 提报人撤权导致 manual：保留受管工作树与修复分支
        self.use_fresh_bug("成员撤权转人工保留受管工作树与分支")
        fix_rev, br_rev, dir_rev = self.managed_repair(
            "revoked_keep.txt", "revoked fix\n", round=4
        )
        self.release("1.5.0-rc.3")
        self.close().assert_called_once()
        uid = self.member.get("/api/me").json()["id"]
        self.assertEqual(
            self.client.delete(f"/api/team/members/{uid}").status_code, 200
        )
        [res_rev] = worker.drain_merges(wait=False)
        self.assertEqual(res_rev["result"], "manual", res_rev)
        self.assertIn("授权", res_rev["error"])
        self.assert_preserved(branch=br_rev, fix=fix_rev, task_dir=dir_rev)

    def test_multi_round_repairs_clean_old_worktrees_and_merged_branch_but_keep_unmerged_branch(
        self,
    ):
        self.use_fresh_bug(
            "多轮重修后清理最新已合入分支与该单旧工作树但保留未合入旧分支"
        )
        fix_old, br_old, dir_old = self.managed_repair(
            "abandoned_round.txt", "unmerged first attempt\n", round=2
        )
        fix_final, br_final, dir_final = self.managed_repair(
            "accepted_round.txt", "accepted second attempt\n", round=3
        )
        self.assert_preserved(branch=br_old, fix=fix_old, task_dir=dir_old)
        self.assert_preserved(branch=br_final, fix=fix_final, task_dir=dir_final)

        self.enable()
        self.release("2.0.0-beta.1")
        self.close().assert_called_once()
        [result] = worker.drain_merges(wait=False)
        self.assertEqual(result["result"], "merged", result)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), fix_final)
        self.assertFalse((self.repo / "abandoned_round.txt").exists())

        # 最新已合入分支与该已关闭问题的全部受管工作树均被清理，但未合入的旧轮次分支完整保留
        self.assert_cleaned(branches=[br_final], tasks=["bug-P0001-2", "bug-P0001-3"])
        self.assertTrue(self.branch_exists(br_old))
        self.assertEqual(self.git(self.repo, "rev-parse", br_old), fix_old)
        commits = self.recorded_commits()
        self.assertIn([f"{self.repo.name}: {fix_old}"], commits)
        self.assertIn([f"{self.repo.name}: {fix_final}"], commits)

    def test_symlink_worktree_and_cleanup_errors_never_escape_or_rollback_merge_done(
        self,
    ):
        from bugpilot import notify

        self.enterContext(patch.object(notify, "drain"))
        self.enterContext(patch.object(notify, "wake"))
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, True)
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) "
                "VALUES(?,?,?)",
                (admin_id, "woar_admin_001", "管理员"),
            )
            conn.execute("DELETE FROM notifications")
        self.enable()

        # 1. 符号链接指向越界目录：拒绝越界删除，且不影响合入成功与 merge.done
        outside = self.root / "outside-protected"
        outside.mkdir()
        sentinel = outside / "keep.txt"
        sentinel.write_text("precious data\n")
        outside_old = self.root / "outside-old-round"
        outside_old.mkdir()
        old_sentinel = outside_old / "keep_old.txt"
        old_sentinel.write_text("precious old data\n")

        self.use_fresh_bug("符号链接越界工作树拒绝删除且不回滚合入")
        self.record("bugpilot/bug-P0001-2", [f"{self.repo.name}: {'0' * 40}"])
        tmp_wt = self.root / "tmp-detached-wt"
        br_sym = "bugpilot/bug-P0001-3"
        self.git(self.repo, "worktree", "add", "-q", "-b", br_sym, str(tmp_wt), "main")
        (tmp_wt / "sym_ok.txt").write_text("merged safely\n")
        self.git(tmp_wt, "add", "sym_ok.txt")
        self.git(tmp_wt, "commit", "-qm", "Fix with symlinked task dir")
        fix_sym = self.git(tmp_wt, "rev-parse", "HEAD")
        self.git(self.repo, "worktree", "remove", "--force", str(tmp_wt))
        self.record(br_sym, [f"{self.repo.name}: {fix_sym}"])

        wt_root = self.root / "worktrees"
        wt_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        (wt_root / "bug-P0001-2").symlink_to(outside_old)
        (wt_root / "bug-P0001-3").symlink_to(outside)

        self.release("1.6.0-rc.1")
        self.close().assert_called_once()
        with patch.object(notify, "drain"), patch.object(notify, "wake") as wake:
            [res_sym] = worker.drain_merges(wait=False)
        self.assertEqual(res_sym["result"], "merged", res_sym)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), fix_sym)
        self.assertTrue(outside.is_dir())
        self.assertEqual(sentinel.read_text(), "precious data\n")
        self.assertTrue(outside_old.is_dir())
        self.assertEqual(old_sentinel.read_text(), "precious old data\n")
        self.assertEqual(self.merges()[-1]["result"], "merged")
        self.assertTrue(any("修复已合入" in text for text in self.events()))
        wake.assert_called_once()

        # 2. 清理阶段抛出 OSError：容错记录日志，绝不回滚 merged 结果或丢失 merge.done
        import shutil as _shutil

        orig_rmtree = _shutil.rmtree
        self.use_fresh_bug("清理异常不回滚已合入结果与通知事件")
        fix_err, br_err, dir_err = self.managed_repair(
            "cleanup_err_ok.txt", "merged despite cleanup failure\n", round=4
        )
        blocked_target = dir_err.resolve()

        def fail_on_worktree(target, *args, **kwargs):
            if os.path.abspath(target) == str(blocked_target):
                raise OSError("rmtree denied")
            return orig_rmtree(target, *args, **kwargs)

        self.release("1.6.0-rc.2")
        self.close().assert_called_once()
        with (
            patch("bugpilot.repair.shutil.rmtree", side_effect=fail_on_worktree),
            patch.object(notify, "drain"),
            patch.object(notify, "wake") as wake_err,
        ):
            [res_err] = worker.drain_merges(wait=False)
        self.assertEqual(res_err["result"], "merged", res_err)
        self.assertEqual(self.git(self.repo, "rev-parse", "main"), fix_err)
        self.assertEqual(self.merges()[-1]["result"], "merged")
        self.assertTrue(any("修复已合入" in text for text in self.events()))
        wake_err.assert_called_once()
        self.assertTrue((dir_err / self.repo.name).is_dir())
        self.assertTrue(self.branch_exists(br_err))

        with db.connect() as conn:
            done_events = [
                row["event"]
                for row in conn.execute(
                    "SELECT event FROM notifications WHERE event='merge.done' ORDER BY id"
                ).fetchall()
            ]
        self.assertEqual(done_events, ["merge.done", "merge.done"])


class AutoMergeMigrationTest(unittest.TestCase):
    def setUp(self):
        from test_worker import WorkerTest

        self.base = WorkerTest()
        try:
            self.base.setUp()
        except Exception:
            self.base.doCleanups()
            raise
        self.addCleanup(self.base.doCleanups)
        self.repo = self.base.repo

    def upgrade_old_database(self):
        with db.connect(write=True) as conn:
            conn.execute("ALTER TABLE projects DROP COLUMN auto_merge")
        db.setup()
        with db.connect() as conn:
            return conn.execute(
                "SELECT auto_merge FROM projects WHERE id='P0001'"
            ).fetchone()[0]

    def test_business_projects_start_with_the_switch_off(self):
        self.assertEqual(self.upgrade_old_database(), 0)

    def test_bugpilot_itself_keeps_merging_after_upgrade(self):
        (self.repo / "src/bugpilot").mkdir(parents=True)
        (self.repo / "web").mkdir()
        (self.repo / "src/bugpilot/__main__.py").write_text("# fixture\n")
        (self.repo / "web/package.json").write_text('{"name":"bugpilot-web"}\n')
        (self.repo / "web/package-lock.json").write_text("{}\n")
        self.assertEqual(self.upgrade_old_database(), 1)


class MainBranchMigrationTest(unittest.TestCase):
    def setUp(self):
        from test_worker import WorkerTest

        self.base = WorkerTest()
        try:
            self.base.setUp()
        except Exception:
            self.base.doCleanups()
            raise
        self.addCleanup(self.base.doCleanups)
        self.repo = self.base.repo
        self.git = self.base.git

    def register_as_legacy(self, branch, path=None):
        """Drop the column and leave the project registered on `branch` like an old database."""
        with db.connect(write=True) as conn:
            conn.execute("ALTER TABLE projects DROP COLUMN main_branch")
            repos = json.loads(
                conn.execute("SELECT repos FROM projects WHERE id='P0001'").fetchone()[
                    0
                ]
            )
            repos[0]["branch"] = branch
            if path:
                repos[0]["path"] = path
            conn.execute(
                "UPDATE projects SET repos=? WHERE id='P0001'",
                (json.dumps(repos, ensure_ascii=False),),
            )
        db.setup()
        with db.connect() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id='P0001'").fetchone()
            return row["main_branch"], json.loads(row["repos"])[0]["branch"]

    def test_existing_projects_take_the_default_main_branch(self):
        self.git(self.repo, "branch", "develop")
        self.assertEqual(self.register_as_legacy("feature/old"), ("", "develop"))

    def test_projects_whose_repository_cannot_be_read_keep_their_registration(self):
        self.git(self.repo, "branch", "develop")
        self.assertEqual(
            self.register_as_legacy("feature/old", path=str(self.repo / "missing")),
            ("", "feature/old"),
        )

    def test_legacy_serial_worker_index_splits_into_repair_and_merge_slots(self):
        with db.connect(write=True) as conn:
            conn.execute("DROP INDEX IF EXISTS serial_worker")
            conn.execute("DROP INDEX IF EXISTS serial_merge")
            conn.execute(
                "CREATE UNIQUE INDEX serial_worker ON runs(result) WHERE result='running'"
            )
        db.setup()
        n1 = self.base.submit(description="旧库升级并发校验一")
        n2 = self.base.submit(description="旧库升级并发校验二")
        now = db.now()
        hb = int(worker.time.time())
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',?,'agent','running',?,?,'bugpilot/bug-P0001-1')",
                (n1, now, hb),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',?,'merge','running',?,?,'bugpilot/bug-P0001-2')",
                (n2, now, hb),
            )
            with self.assertRaises(worker.sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                    "VALUES('P0001',?,'agent','running',?,?,'bugpilot/bug-P0001-3')",
                    (n2, now, hb),
                )
            with self.assertRaises(worker.sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                    "VALUES('P0001',?,'merge','running',?,?,'bugpilot/bug-P0001-4')",
                    (n1, now, hb),
                )


if __name__ == "__main__":
    unittest.main()
