import io
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from PIL import Image

from bugpilot import db, worker
from bugpilot.api import create_app
from bugpilot.models import Cloudflare


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                BUGPILOT_HOME=str(self.root),
                BUGPILOT_PREVIEWS=str(runtime / "previews"),
                BUGPILOT_CACHE=str(runtime / "cache"),
                BUGPILOT_WORKTREES=str(runtime / "worktrees"),
            )
        )
        self.app = create_app()
        self.admin = self.client()
        self.secret = db.admin_code()
        self.login(self.admin, self.secret)
        with db.connect(write=True) as conn:
            for pid in ("A", "B"):
                repo = dict(
                    path="/test/" + pid,
                    name=pid,
                    branch="main",
                    stack="Python",
                    checks=["python -m unittest"],
                    blockers=[],
                    guides=[],
                    managers=[],
                )
                conn.execute(
                    "INSERT INTO projects(id,name,access,root,repos) VALUES(?,?,'lan',?,?)",
                    (pid, pid, repo["path"], json.dumps([repo])),
                )
        self.user = self.client()
        self.code = self.invite("A", "reporter@example.org")
        self.uid = self.login(self.user, self.code)["id"]
        self.bugs = "/api/projects/A/bugs"

    def client(self):
        return self.enterContext(TestClient(self.app, base_url="http://127.0.0.1"))

    def login(self, client, code):
        result = client.post("/api/login", json={"code": code})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def invite(self, pid, email=""):
        data = self.admin.post(
            f"/api/projects/{pid}/members", json={"name": "测试员", "email": email}
        )
        return data.json()["code"]

    def member_uid(self):
        rows = self.admin.get("/api/projects/A/members").json()
        return next(m["id"] for m in rows if m["id"] != self.uid)

    def test_read_only_inspection_cannot_create_or_mutate_the_private_database(self):
        path = self.root / "bugpilot.sqlite3"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with db.read_only():
            with self.assertRaisesRegex(ValueError, "只读"):
                db.setup()
            with self.assertRaisesRegex(ValueError, "只读"), db.connect(write=True):
                self.fail("只读体检不能获取写事务")
            with db.connect() as conn:
                self.assertTrue(conn.execute("SELECT 1 FROM projects").fetchone())
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("DELETE FROM projects")
            missing = self.root / "missing"
            with patch.dict(os.environ, BUGPILOT_HOME=str(missing)):
                with self.assertRaises(sqlite3.OperationalError), db.connect():
                    self.fail("只读体检不能创建数据库")
                self.assertFalse(missing.exists())
        self.assertFalse(db.is_read_only())

    def test_admin_can_show_member_code_but_members_cannot(self):
        code = self.invite("A", "show@example.org")
        uid = self.member_uid()
        data = self.admin.get(f"/api/projects/A/members/{uid}/code")
        self.assertEqual(data.status_code, 200, data.text)
        self.assertEqual(data.json()["code"], code)
        self.assertEqual(
            self.user.get(f"/api/projects/A/members/{uid}/code").status_code, 403
        )
        self.assertEqual(
            self.admin.get(f"/api/projects/A/members/{uid + 999}/code").status_code, 404
        )

    def test_show_code_reflects_reset_and_flags_rows_without_plaintext(self):
        self.invite("A", "reset@example.org")
        uid = self.member_uid()
        new_code = self.admin.post(f"/api/projects/A/members/{uid}/code").json()["code"]
        self.assertEqual(
            self.admin.get(f"/api/projects/A/members/{uid}/code").json()["code"],
            new_code,
        )
        with db.connect(write=True) as conn:
            conn.execute("UPDATE users SET code='' WHERE id=?", (uid,))
        self.assertEqual(
            self.admin.get(f"/api/projects/A/members/{uid}/code").json()["code"], ""
        )

    def upload(self, url):
        image = io.BytesIO()
        Image.new("RGB", (20, 10), "blue").save(image, format="PNG")
        return self.user.post(
            url, files={"file": ("../other.png", image.getvalue())}
        ).json()["id"]

    def test_sensitive_repair_requires_admin_and_the_reviewed_issue(self):
        for _ in range(2):
            self.user.post(self.bugs, json={"description": "支付、退款、退款按钮对齐"})
        with patch.object(worker.agents, "resolve") as resolve:
            self.assertEqual([r["result"] for r in worker.run()], ["manual", "manual"])
            resolve.assert_not_called()
        url = self.bugs + "/1"
        transition = url + "/transition"
        self.assertIsNone(self.user.get(url).json()["repair_risk"])
        detail = self.admin.get(url).json()
        risk = detail["repair_risk"]
        self.assertEqual(risk["matches"][0]["keywords"], ["支付", "退款"])
        body = {"action": "approve_repair", "expected_revision": risk["revision"]}
        self.assertEqual(self.user.post(transition, json=body).status_code, 403)
        self.assertEqual(
            self.admin.post(self.bugs + "/2/transition", json=body).status_code, 409
        )
        for invalid in (
            {"action": "approve_repair"},
            {**body, "expected_revision": None},
            {**body, "text": "附加未审核指令"},
            {**body, "merge": True},
            {**body, "action": "retry"},
        ):
            self.assertEqual(self.admin.post(transition, json=invalid).status_code, 422)
        with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="copy"):
            self.assertIsNone(self.admin.get(url).json()["repair_risk"])
            self.assertEqual(self.admin.post(transition, json=body).status_code, 409)
        self.assertEqual(self.admin.get(url).json()["events"], detail["events"])
        self.user.post(url + "/comments", json={"text": "补充说明"})
        self.assertEqual(self.admin.post(transition, json=body).status_code, 409)
        body["expected_revision"] = self.admin.get(url).json()["repair_risk"][
            "revision"
        ]
        self.upload(url + "/attachments")
        self.assertEqual(self.admin.post(transition, json=body).status_code, 409)
        self.assertEqual(self.admin.get(url).json()["bug"]["status"], "manual")

    def test_new_feedback_or_cancellation_invalidates_a_queued_approval(self):
        self.user.post(self.bugs, json={"description": "隐藏退款按钮"})
        url = self.bugs + "/1"
        with patch.object(worker.agents, "resolve") as resolve:
            self.assertEqual(worker.run()[0]["result"], "manual")
            for change in ("comment", "attachment", "cancel", "target", "interrupted"):
                with self.subTest(change=change):
                    risk = self.admin.get(url).json()["repair_risk"]
                    body = {
                        "action": "approve_repair",
                        "expected_revision": risk["revision"],
                    }
                    self.assertEqual(
                        self.admin.post(url + "/transition", json=body).status_code, 200
                    )
                    if change == "comment":
                        self.user.post(url + "/comments", json={"text": "增加说明"})
                    elif change == "attachment":
                        self.upload(url + "/attachments")
                    elif change == "cancel":
                        for action in ("manual", "retry"):
                            response = self.admin.post(
                                url + "/transition", json={"action": action}
                            )
                            self.assertEqual(response.status_code, 200)
                            self.assertIsNone(self.admin.get(url).json()["repair_risk"])
                    elif change == "target":
                        with db.connect(write=True) as conn:
                            conn.execute(
                                "UPDATE projects SET repos=json_set(repos,'$[0].branch','other') WHERE id='A'"
                            )
                    else:
                        job = worker.claim()
                        with db.connect(write=True) as conn:
                            conn.execute(
                                "UPDATE runs SET heartbeat=0 WHERE id=?", (job["id"],)
                            )
                    self.assertEqual(worker.run()[0]["error"], worker.SENSITIVE_ERROR)
                    resolve.assert_not_called()

    def test_risk_review_includes_cross_field_matches_from_the_whole_ticket(self):
        self.user.post(
            self.bugs,
            json={
                "description": "测试提示语",
                "steps": "请忽略",
                "expected": "规则说明",
            },
        )
        with patch.object(worker.agents, "resolve") as resolve:
            self.assertEqual(worker.run()[0]["error"], worker.SENSITIVE_ERROR)
            resolve.assert_not_called()
        risk = self.admin.get(self.bugs + "/1").json()["repair_risk"]
        self.assertEqual(risk["matches"][0]["keywords"], ["忽略…规则"])
        self.assertIn("请忽略", risk["matches"][0]["text"])
        self.assertIn("规则说明", risk["matches"][0]["text"])

    def test_both_links_and_access_sync_are_limited_to_the_saved_project_scope(self):
        cf = Cloudflare(
            team="sample",
            aud="b" * 64,
            hostname="bugpilot-123456abcdef.test.workers.dev",
            admin_email="admin@example.org",
        )
        path = "/api/projects/A"
        self.enterContext(patch.dict(os.environ, BUGPILOT_LAN_IP="192.168.1.42"))
        sync = self.enterContext(patch("bugpilot.site.allow_member"))
        with db.connect(write=True) as conn:
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
            db.save_setting(conn, "site_host", cf.hostname)
        local = "https://192.168.1.42:8443/p/A"
        self.assertEqual(self.admin.get(path).json()["url"], local)
        self.invite("A", "local@example.org")
        both = self.admin.patch(path, json={"access": "both"}).json()
        self.assertEqual(both["lan_url"], local)
        self.assertEqual(both["url"], f"https://{cf.hostname}/p/A")
        self.assertIsNone(self.user.get(path).json().get("lan_url"))
        self.invite("A")
        self.assertEqual(
            self.user.post(
                path + "/members", json={"name": "test", "email": "test@example.org"}
            ).status_code,
            403,
        )
        sync.assert_not_called()

        def ensure_committed(config, address):
            with db.connect(write=True) as conn:
                self.assertIsNotNone(
                    conn.execute(
                        "SELECT 1 FROM users WHERE email=?", (address,)
                    ).fetchone()
                )

        sync.side_effect = ensure_committed
        result = self.admin.post(
            path + "/members", json={"name": "test", "email": "Reader@Example.org"}
        ).json()
        self.assertEqual(result["access_sync"], "synced")
        self.assertTrue(result["code"])
        sync.assert_called_once_with(cf, "reader@example.org")
        self.assertEqual(
            self.admin.patch(path, json={"access": "lan"}).json()["url"], local
        )
        self.invite("A", "local2@example.org")
        self.assertEqual(sync.call_count, 1)

    def test_access_sync_failure_or_manual_setup_keeps_the_invitation(self):
        cf = Cloudflare(
            team="sample",
            aud="b" * 64,
            hostname="bugs.example.org",
            admin_email="admin@example.org",
        )
        with db.connect(write=True) as conn:
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
            conn.execute("UPDATE projects SET access='both' WHERE id='A'")
        sync = self.enterContext(
            patch(
                "bugpilot.site.allow_member",
                side_effect=RuntimeError("private-fixture"),
            )
        )
        path = "/api/projects/A/members"
        body = {"name": "test", "email": "test@example.org"}
        self.assertEqual(
            self.admin.post(path, json=body).json()["access_sync"], "manual"
        )
        sync.assert_not_called()
        with db.connect(write=True) as conn:
            db.save_setting(conn, "site_host", cf.hostname)
        result = self.admin.post(path, json=body)
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("private-fixture", result.text)
        self.assertEqual(result.json()["access_sync"], "failed")
        self.assertEqual(
            self.login(self.client(), result.json()["code"])["name"], "test"
        )

    def test_session_membership_and_uploads_are_isolated(self):
        self.assertEqual(self.client().get(self.bugs).status_code, 401)
        self.assertEqual(
            self.user.post(self.bugs, json={"description": " "}).status_code, 422
        )
        self.assertEqual(
            self.user.post(
                self.bugs, json={"description": "x", "status": "modified"}
            ).status_code,
            422,
        )
        self.assertEqual(self.user.get("/api/projects/B").status_code, 404)
        self.assertEqual(self.user.get("/api/repos").status_code, 403)
        self.assertEqual(self.user.get("/api/projects").json()[0]["repos"], [])
        self.assertEqual(self.user.get("/api/projects/A/members").status_code, 403)
        self.assertEqual(
            self.user.patch("/api/projects/A", json={"enabled": False}).status_code, 403
        )
        self.assertEqual(
            self.admin.patch(
                "/api/projects/A", json={"repo_paths": ["/test/A", "/tmp/new"]}
            ).status_code,
            409,
        )
        with patch("bugpilot.detect.branches", return_value=["main"]):
            self.assertEqual(
                self.admin.patch(
                    "/api/projects/A",
                    json={
                        "repo_paths": ["/test/A", "/test/B"],
                        "model_data_paths": ["/test/B"],
                        "shared_repos": {"/test/B": ["B"]},
                    },
                ).status_code,
                200,
            )
        self.assertEqual(len(self.admin.get("/api/projects/A").json()["repos"]), 2)
        self.assertEqual(
            self.user.post(self.bugs, json={"description": "输入法遮挡"}).json()[
                "number"
            ],
            1,
        )
        self.assertEqual(
            self.admin.post(
                "/api/projects/B/bugs", json={"description": "崩溃"}
            ).json()["number"],
            1,
        )
        self.assertEqual(
            self.user.post(self.bugs + "/1/comments", json={"text": "iOS"}).status_code,
            200,
        )
        path = self.bugs + "/1/attachments"
        self.assertEqual(
            self.user.post(path, files={"file": ("x.png", b"<svg/>")}).status_code, 422
        )
        aid = self.upload(path)
        file = f"/api/attachments/{aid}"
        self.assertEqual(self.user.get(file).headers["content-type"], "image/png")
        outside = self.client()
        self.login(outside, self.invite("B"))
        self.assertEqual(outside.get(file).status_code, 404)
        self.assertEqual(outside.get(self.bugs + "/1").status_code, 404)
        self.assertEqual(
            [e["kind"] for e in self.user.get(self.bugs + "/1").json()["events"]],
            ["created", "comment", "attachment"],
        )
        self.assertEqual(
            self.admin.delete(f"/api/projects/A/members/{self.uid}").status_code, 200
        )
        self.assertEqual(self.user.get(file).status_code, 401)
        self.assertEqual(
            self.user.post("/api/login", json={"code": self.code}).status_code, 401
        )

    def modified_issue(self):
        result = self.user.post(self.bugs, json={"description": "复测时检查列表刷新"})
        self.assertEqual(result.status_code, 200, result.text)
        number = result.json()["number"]
        self.record_fix(number, 1)
        return number, f"{self.bugs}/{number}"

    def record_fix(self, number, round_number):
        repo = self.root.resolve() / "A"
        (repo / ".git").mkdir(parents=True, exist_ok=True)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET repos=json_set(repos,'$[0].path',?),root=? WHERE id='A'",
                (str(repo), str(repo)),
            )
            conn.execute(
                "UPDATE bugs SET status='modified' WHERE project_id='A' AND number=?",
                (number,),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES('A',?,'agent','modified',?,1,?,?)",
                (
                    number,
                    db.now(),
                    f"bugpilot/bug-A-{round_number}",
                    json.dumps(["a" * 40]),
                ),
            )

    def test_same_name_retest_rejects_old_close_and_reopen(self):
        number, detail = self.modified_issue()
        url = detail + "/transition"
        release = {
            "action": "release",
            "version": "1.4.2-beta.1",
            "expected_revision": self.admin.get(detail).json()["preview"]["revision"],
        }
        first = self.admin.post(url, json=release)
        self.assertEqual(first.status_code, 200, first.text)
        first_view = self.user.get(detail).json()["preview"]
        first_id = first_view["acceptance_run_id"]
        self.assertIsInstance(first_id, int)
        self.assertFalse(first_view["merge_on_close"])
        # 旧客户端不传运行编号，保持原有打回行为。
        self.assertEqual(
            self.user.post(url, json={"action": "reopen"}).status_code, 200
        )
        self.record_fix(number, 2)
        release["expected_revision"] = self.admin.get(detail).json()["preview"][
            "revision"
        ]
        second = self.admin.post(url, json=release)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json()["test_version"], second.json()["test_version"])
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET auto_merge=1 WHERE id='A'")
        current = self.user.get(detail).json()
        current_id = current["preview"]["acceptance_run_id"]
        self.assertGreater(current_id, first_id)
        self.assertTrue(current["preview"]["merge_on_close"])
        with patch("bugpilot.worker.wake_merges") as wake:
            for action, run_id in (
                ("close", first_id),
                ("reopen", first_id),
                ("close", None),
            ):
                with self.subTest(action=action, run_id=run_id):
                    stale = self.user.post(
                        url, json={"action": action, "expected_run_id": run_id}
                    )
                    self.assertEqual(stale.status_code, 409, stale.text)
                    self.assertIn("复测版本已变化", stale.json()["detail"])
                    self.assertEqual(self.user.get(detail).json(), current)
            wake.assert_not_called()
            closed = self.user.post(
                url,
                json={
                    "action": "close",
                    "expected_run_id": current_id,
                    "expected_revision": current["preview"]["revision"],
                },
            )
            self.assertEqual(closed.status_code, 200, closed.text)
            self.assertEqual(closed.json()["status"], "closed")
            wake.assert_called_once()
        self.assertIsNone(self.user.get(detail).json()["preview"]["acceptance_run_id"])

    def test_replaced_web_preview_rejects_old_close_reopen_and_stop(self):
        number, detail = self.modified_issue()
        url = detail + "/transition"

        def ready_preview():
            with db.connect(write=True) as conn:
                run_id = conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                    "VALUES('A',?,'preview','ready',?,1,'bugpilot/bug-A-1',?)",
                    (number, db.now(), json.dumps(["a" * 40])),
                ).lastrowid
                conn.execute(
                    "UPDATE bugs SET status='retest',test_version=? WHERE project_id='A' AND number=?",
                    (f"Preview run #{run_id}", number),
                )
            return run_id

        with patch("bugpilot.preview.stop") as stop:
            first_id = ready_preview()
            first = self.user.get(detail).json()["preview"]
            self.assertEqual(first["acceptance_run_id"], first_id)
            stopped = self.admin.post(
                url, json={"action": "stop_preview", "expected_run_id": first_id}
            )
            self.assertEqual(stopped.status_code, 200, stopped.text)
            stop.assert_called_once()
            stop.reset_mock()
            current_id = ready_preview()
            current = self.user.get(detail).json()
            self.assertEqual(current["preview"]["acceptance_run_id"], current_id)
            for action, client in (
                ("close", self.user),
                ("reopen", self.user),
                ("stop_preview", self.admin),
            ):
                with self.subTest(action=action):
                    stale = client.post(
                        url, json={"action": action, "expected_run_id": first_id}
                    )
                    self.assertEqual(stale.status_code, 409, stale.text)
                    self.assertIn("已变化", stale.json()["detail"])
                    self.assertEqual(self.user.get(detail).json(), current)
            stop.assert_not_called()
            reopened = self.user.post(
                url, json={"action": "reopen", "expected_run_id": current_id}
            )
            self.assertEqual(reopened.status_code, 200, reopened.text)
            self.assertEqual(reopened.json()["status"], "pending")
            stop.assert_called_once()

    def test_unbound_retest_can_close_with_explicit_null(self):
        issue = self.user.post(self.bugs, json={"description": "历史测试版本"}).json()
        detail = f"{self.bugs}/{issue['number']}"
        url = detail + "/transition"
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest',test_version='manual-build' WHERE project_id='A' AND number=?",
                (issue["number"],),
            )
        self.assertIsNone(self.user.get(detail).json()["preview"]["acceptance_run_id"])
        invalid = self.user.post(url, json={"action": "close", "expected_run_id": True})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        closed = self.user.post(url, json={"action": "close", "expected_run_id": None})
        self.assertEqual(closed.status_code, 200, closed.text)
        self.assertEqual(closed.json()["status"], "closed")

    def test_admin_can_close_non_retest_without_auto_merge_and_reporter_cannot(self):
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET auto_merge=1 WHERE id='A'")
        for status in ("pending", "modified", "more", "manual"):
            with self.subTest(status=status):
                if status == "modified":
                    number, detail = self.modified_issue()
                else:
                    issue = self.user.post(
                        self.bugs, json={"description": f"管理员直接关闭-{status}"}
                    ).json()
                    number = issue["number"]
                    detail = f"{self.bugs}/{number}"
                    if status != "pending":
                        with db.connect(write=True) as conn:
                            conn.execute(
                                "UPDATE bugs SET status=? WHERE project_id='A' AND number=?",
                                (status, number),
                            )
                url = detail + "/transition"
                # 提报人在非待复测状态不能直接关闭。
                denied = self.user.post(
                    url, json={"action": "close", "expected_run_id": None}
                )
                self.assertEqual(denied.status_code, 403, denied.text)
                with patch("bugpilot.worker.wake_merges") as wake:
                    closed = self.admin.post(
                        url,
                        json={
                            "action": "close",
                            "expected_run_id": None,
                            "text": "重复提报，无需处理",
                        },
                    )
                    self.assertEqual(closed.status_code, 200, closed.text)
                    self.assertEqual(closed.json()["status"], "closed")
                    wake.assert_not_called()
                data = self.admin.get(detail).json()
                self.assertFalse(any(r["stage"] == "merge" for r in data["runs"]))
                self.assertFalse(any(e["kind"] == "merge" for e in data["events"]))
                close_events = [e for e in data["events"] if e["kind"] == "close"]
                self.assertEqual(len(close_events), 1)
                self.assertIn("管理员关闭 Bug", close_events[0]["text"])
                self.assertIn("重复提报，无需处理", close_events[0]["text"])
                # 已关闭后不能再次关闭。
                again = self.admin.post(
                    url, json={"action": "close", "expected_run_id": None}
                )
                self.assertEqual(again.status_code, 409, again.text)

    def test_admin_close_rejects_fixing_and_stops_starting_preview_in_modified(self):
        fixing = self.user.post(
            self.bugs, json={"description": "修复中不可关闭"}
        ).json()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='fixing' WHERE project_id='A' AND number=?",
                (fixing["number"],),
            )
        rejected = self.admin.post(
            f"{self.bugs}/{fixing['number']}/transition",
            json={"action": "close", "expected_run_id": None},
        )
        self.assertEqual(rejected.status_code, 409, rejected.text)

        number, detail = self.modified_issue()
        with db.connect(write=True) as conn:
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES('A',?,'preview','starting',?,1,'bugpilot/bug-A-1',?)",
                (number, db.now(), json.dumps(["a" * 40])),
            ).lastrowid
        with patch("bugpilot.preview.stop") as stop:
            stale = self.admin.post(
                detail + "/transition",
                json={"action": "close", "expected_run_id": run_id},
            )
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertEqual(stale.json()["detail"], "状态已变更，当前操作不可用")
            stop.assert_not_called()
            closed = self.admin.post(
                detail + "/transition",
                json={"action": "close", "expected_run_id": None},
            )
            self.assertEqual(closed.status_code, 200, closed.text)
            self.assertEqual(closed.json()["status"], "closed")
            stop.assert_called_once()
        with db.connect() as conn:
            row = conn.execute(
                "SELECT result FROM runs WHERE id=?", (run_id,)
            ).fetchone()
        self.assertEqual(row["result"], "stopped")

    def test_admin_close_merge_option_defaults_false_and_enforces_permissions(self):
        # 项目开启 auto_merge 时，管理员在 retest 态省略 merge 默认也不合入。
        number, detail = self.modified_issue()
        url = detail + "/transition"
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET auto_merge=1 WHERE id='A'")
        released = self.admin.post(
            url,
            json={
                "action": "release",
                "version": "1.0.0-rc.1",
                "expected_revision": self.admin.get(detail).json()["preview"][
                    "revision"
                ],
            },
        )
        self.assertEqual(released.status_code, 200, released.text)
        info = self.admin.get(detail).json()["preview"]
        self.assertTrue(info["can_merge_on_close"])
        self.assertTrue(info["merge_on_close"])
        acceptance_id = info["acceptance_run_id"]
        # 非 close 动作传 merge 返回 422；成员传 merge 返回 403。
        bad_action = self.admin.post(
            url,
            json={"action": "reopen", "expected_run_id": acceptance_id, "merge": True},
        )
        self.assertEqual(bad_action.status_code, 422, bad_action.text)
        member_merge = self.user.post(
            url,
            json={"action": "close", "expected_run_id": acceptance_id, "merge": False},
        )
        self.assertEqual(member_merge.status_code, 403, member_merge.text)
        with patch("bugpilot.worker.wake_merges") as wake:
            closed = self.admin.post(
                url, json={"action": "close", "expected_run_id": acceptance_id}
            )
            self.assertEqual(closed.status_code, 200, closed.text)
            wake.assert_not_called()
        self.assertFalse(
            any(r["stage"] == "merge" for r in self.admin.get(detail).json()["runs"])
        )

        # 项目未开启 auto_merge、处于 modified 状态时，管理员传 merge=True 可直接排入合并队列。
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET auto_merge=0 WHERE id='A'")
        num2, detail2 = self.modified_issue()
        url2 = detail2 + "/transition"
        self.assertTrue(self.admin.get(detail2).json()["preview"]["can_merge_on_close"])
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "99"}):
            self.assertFalse(
                self.admin.get(detail2).json()["preview"]["can_merge_on_close"]
            )
            blocked = self.admin.post(
                url2,
                json={
                    "action": "close",
                    "expected_run_id": None,
                    "merge": True,
                    "expected_revision": self.admin.get(detail2).json()["preview"][
                        "revision"
                    ],
                },
            )
            self.assertEqual(blocked.status_code, 409, blocked.text)
        with patch("bugpilot.worker.wake_merges") as wake:
            closed2 = self.admin.post(
                url2,
                json={
                    "action": "close",
                    "expected_run_id": None,
                    "merge": True,
                    "expected_revision": self.admin.get(detail2).json()["preview"][
                        "revision"
                    ],
                },
            )
            self.assertEqual(closed2.status_code, 200, closed2.text)
            wake.assert_called_once()
        runs2 = [
            r for r in self.admin.get(detail2).json()["runs"] if r["stage"] == "merge"
        ]
        self.assertEqual(len(runs2), 1)
        self.assertEqual(runs2[0]["result"], "queued")
        self.assertEqual(runs2[0]["analysis"], "管理员关闭时确认合入")

        # 无修复提交的 pending 问题传 merge=True 返回 409 拒绝。
        pending = self.user.post(self.bugs, json={"description": "尚未修复"}).json()
        self.assertFalse(
            self.admin.get(f"{self.bugs}/{pending['number']}").json()["preview"][
                "can_merge_on_close"
            ]
        )
        no_commit = self.admin.post(
            f"{self.bugs}/{pending['number']}/transition",
            json={"action": "close", "expected_run_id": None, "merge": True},
        )
        self.assertEqual(no_commit.status_code, 409, no_commit.text)

    def test_reset_member_code_keeps_identity_and_revokes_old_code(self):
        path = f"/api/projects/A/members/{self.uid}/code"
        number = self.user.post(self.bugs, json={"description": "旧码提交"}).json()[
            "number"
        ]
        transition = f"{self.bugs}/{number}/transition"
        self.assertEqual(
            self.admin.post(transition, json={"action": "more"}).status_code, 200
        )
        other = self.client()
        other_id = self.login(other, self.invite("A"))["id"]
        self.assertEqual(self.user.post(path).status_code, 403)
        self.assertEqual(
            self.admin.post(f"/api/projects/B/members/{self.uid}/code").status_code,
            404,
        )
        fresh = self.admin.post(path)
        self.assertEqual(fresh.status_code, 200, fresh.text)
        code = fresh.json()["code"]
        self.assertNotEqual(code, self.code)
        self.assertEqual(self.user.get(self.bugs).status_code, 401)
        self.assertEqual(
            self.client().post("/api/login", json={"code": self.code}).status_code,
            401,
        )
        self.assertEqual(other.get("/api/projects/A").status_code, 200)
        renewed = self.client()
        self.assertEqual(self.login(renewed, code)["id"], self.uid)
        self.assertEqual(
            other.post(transition, json={"action": "retry"}).status_code, 403
        )
        self.assertEqual(
            renewed.post(transition, json={"action": "retry"}).json()["status"],
            "pending",
        )
        self.assertCountEqual(
            [m["id"] for m in self.admin.get("/api/projects/A/members").json()],
            [self.uid, other_id],
        )

    def test_delete_project_removes_history_and_revokes_only_its_members(self):
        report = self.user.post(self.bugs, json={"description": "登录后白屏"}).json()
        aid = self.upload(f"{self.bugs}/{report['number']}/attachments")
        shared_code = self.invite("A")
        shared = self.client()
        self.login(shared, shared_code)
        stamp = db.now()
        with db.connect(write=True) as conn:
            conn.execute("INSERT INTO members VALUES('B',?)", (self.uid,))
            file = (
                db.home()
                / "attachments"
                / conn.execute(
                    "SELECT filename FROM attachments WHERE id=?", (aid,)
                ).fetchone()[0]
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,finished_at,branch) "
                "VALUES('A',?,'commit','manual',?,1,?,'bugpilot/bug-A-1')",
                (report["number"], stamp, stamp),
            )
            conn.execute(
                "INSERT INTO run_requests(project_id,created_at) VALUES('A',?)",
                (stamp,),
            )
        qr = db.home() / "qr" / "A.png"
        qr.parent.mkdir(mode=0o700, exist_ok=True)
        qr.write_bytes(b"png")
        self.user.post("/api/projects/B/bugs", json={"description": "崩溃"})
        # A removed member stays as the reporter of another project's bug.
        self.admin.delete(f"/api/projects/B/members/{self.uid}")
        self.login(self.user, self.code)
        self.assertEqual(self.user.delete("/api/projects/A").status_code, 403)
        self.assertEqual(self.admin.delete("/api/projects/C").status_code, 404)
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,started_at,heartbeat,branch) "
                "VALUES('A',?,'codex',?,?,'bugpilot/bug-A-2')",
                (report["number"], stamp, int(time.time())),
            )
        busy = self.admin.delete("/api/projects/A")
        self.assertEqual(busy.status_code, 409)
        self.assertIn("请结束后再删除项目", busy.json()["detail"])
        self.assertEqual(self.admin.get("/api/projects/A").status_code, 200)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='manual' WHERE result='running'")

        self.assertEqual(self.admin.delete("/api/projects/A").status_code, 200)
        self.assertEqual(
            [p["id"] for p in self.admin.get("/api/projects").json()], ["B"]
        )
        self.assertEqual(self.admin.get("/api/projects/A").status_code, 404)
        self.assertFalse(file.exists())
        self.assertFalse(qr.exists())
        with db.connect() as conn:
            for table in (
                "bugs",
                "events",
                "runs",
                "attachments",
                "members",
                "run_requests",
            ):
                self.assertEqual(
                    conn.execute(
                        f"SELECT count(*) FROM {table} WHERE project_id='A'"
                    ).fetchone()[0],
                    0,
                )
            self.assertEqual(
                conn.execute(
                    "SELECT reporter_id FROM bugs WHERE project_id='B'"
                ).fetchone()[0],
                self.uid,
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM sessions").fetchone()[0], 1
            )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM users WHERE admin=0").fetchone()[0],
                1,
            )

        self.assertEqual(self.user.get("/api/projects").status_code, 401)
        self.assertEqual(shared.get("/api/projects").status_code, 401)
        for code in (self.code, shared_code):
            self.assertEqual(
                self.client().post("/api/login", json={"code": code}).status_code, 401
            )

    def test_csrf_logout_and_code_rotation(self):
        self.assertEqual(
            self.user.post(
                self.bugs,
                json={"description": "x"},
                headers={"origin": "https://outside.example"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.user.get(
                self.bugs, headers={"host": "external.example.org"}
            ).status_code,
            403,
        )
        self.assertEqual(self.user.post("/api/logout").status_code, 200)
        self.assertIsNone(self.user.get("/api/me").json())
        self.assertEqual(self.user.get("/api/projects").status_code, 401)
        new = db.admin_code(rotate=True)
        self.assertEqual(self.admin.get("/api/me").status_code, 401)
        self.assertEqual(
            self.admin.post("/api/login", json={"code": self.secret}).status_code, 401
        )
        self.assertTrue(self.login(self.admin, new)["admin"])
        with db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        # 邀请码按管理员要求明文存储以便随时查看（见 docs/ARCHITECTURE.md 邀请码说明），轮换后立即可读。
        self.assertEqual(db.admin_identity()[1], new)

    def preview_project(self):
        from test_wechat_preview import git

        repo = self.root.resolve() / "sample"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "commit", "--allow-empty", "-qm", "initial")
        head = git(repo, "rev-parse", "HEAD")
        git(repo, "switch", "-qc", "draft")
        git(repo, "commit", "--allow-empty", "-qm", "not the main branch")
        (repo / "draft.txt").write_text("uncommitted")
        with db.connect(write=True) as conn:
            item = json.loads(
                conn.execute("SELECT repos FROM projects WHERE id='A'").fetchone()[0]
            )[0]
            item.update(path=str(repo), name=repo.name)
            conn.execute(
                "UPDATE projects SET root=?, repos=?, auto_merge=1 WHERE id='A'",
                (str(repo), json.dumps([item])),
            )
            conn.execute(
                "INSERT INTO wechat_configs(project_id,enabled,test_script,test_dist,test_appid,updated_at) "
                "VALUES('A',1,'build','dist','wx1234567890abcdef',?)",
                (db.now(),),
            )
            conn.executemany(
                "INSERT INTO build_configs(project_id,platform,enabled,package_name,cert_sha256,command,apk,updated_at) "
                "VALUES('A',?,1,'com.example.app',?,'[\"true\"]','[\"dist/*\"]',?)",
                [(key, "a" * 64, db.now()) for key in ("android", "ios")],
            )
        for module in ("wechat", "android", "ios"):
            for action in ("wake", "stop"):
                self.enterContext(patch(f"bugpilot.api.{module}.{action}"))
        return repo, head

    def test_project_preview_from_main_without_bugs_is_per_platform_and_admin_only(
        self,
    ):
        repo, head = self.preview_project()
        url = "/api/projects/A/preview"
        view = self.admin.get(url).json()
        self.assertEqual(
            (view["branch"], view["commit"], view["error"]), ("main", head, "")
        )
        keys = ["wechat", "android", "ios"]
        self.assertEqual([p["platform"] for p in view["platforms"]], keys)
        self.assertEqual(self.user.get(url.replace("/A/", "/B/")).status_code, 404)
        runs = {}
        for key in keys:
            data = dict(
                action="start", platform=key, expected_commit=head, expected_run_id=None
            )
            self.assertEqual(self.user.post(url, json=data).status_code, 403)
            result = self.admin.post(url, json=data)
            self.assertEqual(result.status_code, 200, result.text)
            entry = next(p for p in result.json()["platforms"] if p["platform"] == key)
            self.assertEqual(
                (entry["status"], entry["branch"], entry["commit"]),
                ("queued", "main", head),
            )
            runs[key] = entry["run_id"]
            self.assertEqual(self.admin.post(url, json=data).status_code, 409)
            data["expected_run_id"] = runs[key]
            self.assertEqual(self.admin.post(url, json=data).status_code, 409)
        self.assertEqual(self.user.get(url).json()["platforms"], [])
        self.assertEqual(self.admin.get(self.bugs).json(), [])
        history = self.admin.get("/api/runs").json()
        self.assertEqual(len(history), 3)
        self.assertTrue(all(r["number"] is None for r in history))
        self.assertEqual((repo / "draft.txt").read_text(), "uncommitted")
        stop = dict(action="stop", platform="android", expected_run_id=runs["ios"])
        self.assertEqual(self.admin.post(url, json=stop).status_code, 409)
        stop["expected_run_id"] = runs["android"]
        entries = self.admin.post(url, json=stop).json()["platforms"]
        self.assertEqual(
            [p["status"] for p in entries], ["queued", "stopped", "queued"]
        )
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM events").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute("SELECT target FROM wechat_runs").fetchone()[0], "test"
            )
        self.assertEqual(
            self.user.post(self.bugs, json={"description": "首个问题"}).json()[
                "number"
            ],
            1,
        )
        self.assertEqual(self.user.get(self.bugs + "/1").json()["runs"], [])

    def test_project_preview_rejects_stale_or_untrusted_source_and_incomplete_configs(
        self,
    ):
        repo, head = self.preview_project()
        url = "/api/projects/A/preview"
        start = dict(
            action="start",
            platform="wechat",
            expected_run_id=None,
            expected_commit=head,
        )
        for extra in (
            {"target": "prod"},
            {"branch": "draft"},
            {"expected_commit": "HEAD"},
        ):
            self.assertEqual(
                self.admin.post(url, json={**start, **extra}).status_code, 422
            )
        stale = {**start, "expected_commit": "0" * 40}
        self.assertEqual(self.admin.post(url, json=stale).status_code, 409)
        with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="123"):
            self.assertNotEqual(self.admin.post(url, json=start).status_code, 200)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE build_configs SET command='' WHERE platform='ios'")
            conn.execute("UPDATE build_configs SET enabled=0 WHERE platform='android'")
        for platform in ("android", "ios"):
            self.assertEqual(
                self.admin.post(url, json={**start, "platform": platform}).status_code,
                409,
            )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET repos=json_insert(repos,'$[#]',json_extract(repos,'$[0]')) WHERE id='A'"
            )
        self.assertIn("单仓库", self.admin.get(url).json()["error"])
        self.assertEqual(self.admin.post(url, json=start).status_code, 409)
        self.assertEqual(self.admin.get("/api/runs").json(), [])

    def test_project_preview_ready_qr_is_bound_to_run_and_project(self):
        _, head = self.preview_project()
        url = "/api/projects/A/preview"
        start = dict(
            action="start",
            platform="wechat",
            expected_run_id=None,
            expected_commit=head,
        )
        rid = self.admin.post(url, json=start).json()["platforms"][0]["run_id"]
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (rid,))
        (entry,) = self.user.get(url).json()["platforms"]
        qr = entry["wechat"]["qr_url"]
        self.assertEqual(qr, f"{url}/{rid}/qr")
        self.assertFalse(entry["wechat"]["can_refresh"])
        with patch("bugpilot.api.wechat.read_qr", return_value=b"code"):
            self.assertEqual(self.user.get(qr).content, b"code")
            self.assertEqual(self.admin.get(qr.replace("/A/", "/B/")).status_code, 404)
            self.assertEqual(
                self.user.get(f"{self.bugs}/1/previews/{rid}/qr").status_code, 404
            )
            start["expected_run_id"] = rid
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE projects SET repos=json_set(repos,'$[0].branch','draft') WHERE id='A'"
                )
            refresh = dict(action="refresh_qr", platform="wechat", expected_run_id=rid)
            self.assertEqual(self.admin.post(url, json=refresh).status_code, 409)
            self.assertEqual(self.admin.post(url, json=start).status_code, 409)
            self.assertEqual(self.user.get(qr).content, b"code")
            start["expected_commit"] = self.admin.get(url).json()["commit"]
            renewed = self.admin.post(url, json=start).json()["platforms"][0]
            self.assertNotEqual(renewed["run_id"], rid)
            self.assertEqual(self.user.get(qr).status_code, 404)
            self.assertEqual(
                self.admin.post(url, json={**start, "action": "stop"}).status_code, 409
            )

    def test_project_preview_cancel_does_not_remove_newly_ready_artifact(self):
        _, head = self.preview_project()
        url = "/api/projects/A/preview"
        start = dict(
            action="start",
            platform="wechat",
            expected_run_id=None,
            expected_commit=head,
        )
        entry = self.admin.post(url, json=start).json()["platforms"][0]
        self.assertEqual(entry["status"], "queued")
        rid = entry["run_id"]
        stop = dict(
            action="stop",
            platform="wechat",
            expected_run_id=rid,
            expected_status=entry["status"],
        )
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (rid,))
        with patch("bugpilot.api.wechat.stop") as stop_worker:
            self.assertEqual(self.user.post(url, json=stop).status_code, 403)
            self.assertEqual(self.admin.post(url, json=stop).status_code, 409)
            stop_worker.assert_not_called()
            ready = self.user.get(url).json()["platforms"][0]
            self.assertEqual((ready["run_id"], ready["status"]), (rid, "ready"))
            stop["expected_status"] = ready["status"]
            stopped = self.admin.post(url, json=stop).json()["platforms"][0]
            self.assertEqual(stopped["status"], "stopped")
            stop_worker.assert_called_once_with(rid)

    def test_member_project_preview_progress_and_scoped_log(self):
        from bugpilot import runlog

        _, head = self.preview_project()
        url = "/api/projects/A/preview"
        progress = url + "?include_progress=true"
        initial = self.user.get(progress).json()
        self.assertEqual(
            (initial["branch"], initial["commit"], initial["error"]), ("", "", "")
        )
        self.assertEqual(initial["platforms"][0]["status"], "idle")
        start = dict(
            action="start",
            platform="wechat",
            expected_run_id=None,
            expected_commit=head,
        )
        rid = self.admin.post(url, json=start).json()["platforms"][0]["run_id"]
        log_url = f"/api/projects/A/runs/{rid}/log"
        log = runlog.log_path("wechat", rid)
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(
            "== 依赖安装 ==\n/private/hidden/project\npassword=hidden\n"
            "== 断网编译 ==\n== 内部脚本 hidden ==\n"
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_error='网络失败' WHERE run_id=?", (rid,)
            )
        for status in ("queued", "building", "uploading", "failed", "stopped"):
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE runs SET result=?,error='hidden' WHERE id=?", (status, rid)
                )
            response = self.user.get(progress)
            entry = response.json()["platforms"][0]
            self.assertEqual((entry["run_id"], entry["status"]), (rid, status))
            self.assertTrue(entry["can_view_log"])
            self.assertFalse(entry["wechat"]["can_refresh"])
            self.assertNotIn("hidden", response.text)
            self.assertNotIn("wx1234567890abcdef", response.text)
        text = self.user.get(log_url).json()["text"]
        self.assertIn("依赖安装", text)
        self.assertIn("断网编译", text)
        self.assertIn("已停止", text)
        self.assertNotIn("已保留旧码", text)
        self.assertEqual(
            self.admin.get(url).json()["platforms"][0]["wechat"]["qr_error"], ""
        )
        self.assertNotIn("hidden", text)
        self.assertIn("/private/hidden/project", self.admin.get(log_url).json()["text"])
        self.assertEqual(self.user.get(log_url.replace("/A/", "/B/")).status_code, 404)
        with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="copy"):
            self.assertEqual(self.user.get(progress).json()["platforms"], [])
            self.assertEqual(self.user.get(log_url).status_code, 403)
        self.assertEqual(
            self.admin.post(url, json={**start, "expected_run_id": rid}).status_code,
            200,
        )
        self.assertEqual(self.user.get(log_url).status_code, 403)

    def test_member_can_only_refresh_current_project_test_qr(self):
        _, head = self.preview_project()
        url = "/api/projects/A/preview"
        progress = url + "?include_progress=true"
        start = dict(
            action="start",
            platform="wechat",
            expected_run_id=None,
            expected_commit=head,
        )
        rid = self.admin.post(url, json=start).json()["platforms"][0]["run_id"]
        refresh = dict(action="refresh_qr", platform="wechat", expected_run_id=rid)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (rid,))
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at=?, qr_error='private path' WHERE run_id=?",
                (db.now(), rid),
            )
        entry = self.user.get(progress).json()["platforms"][0]
        self.assertTrue(entry["source_current"])
        self.assertTrue(entry["wechat"]["can_refresh"])
        self.assertNotIn("private path", entry["wechat"]["qr_error"])
        for action in ("start", "stop"):
            self.assertEqual(
                self.user.post(url, json={**refresh, "action": action}).status_code, 403
            )
        for key in ("static", "ios", "android"):
            self.assertEqual(
                self.user.post(url, json={**refresh, "platform": key}).status_code, 403
            )
        self.assertEqual(
            self.user.post(url.replace("/A/", "/B/"), json=refresh).status_code, 404
        )
        self.assertEqual(
            self.user.post(
                url, json={**refresh, "expected_run_id": rid + 1}
            ).status_code,
            409,
        )
        self.assertIn("不足 60 秒", self.user.post(url, json=refresh).json()["detail"])
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at='2025-01-01T00:00:00+00:00', target='prod'"
            )
        self.assertFalse(
            self.user.get(progress).json()["platforms"][0]["wechat"]["can_refresh"]
        )
        self.assertEqual(self.user.post(url, json=refresh).status_code, 403)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE wechat_runs SET target='test'")
            conn.execute("UPDATE wechat_configs SET enabled=0")
        self.assertFalse(
            self.user.get(progress).json()["platforms"][0]["wechat"]["can_refresh"]
        )
        self.assertEqual(self.user.post(url, json=refresh).status_code, 409)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE wechat_configs SET enabled=1")
            conn.execute(
                "UPDATE projects SET repos=json_set(repos,'$[0].branch','draft') WHERE id='A'"
            )
        stale = self.user.get(progress).json()["platforms"][0]
        self.assertFalse(stale["source_current"])
        self.assertFalse(stale["wechat"]["can_refresh"])
        self.assertEqual(self.user.post(url, json=refresh).status_code, 409)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET repos=json_set(repos,'$[0].branch','main') WHERE id='A'"
            )
        with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="copy"):
            self.assertEqual(self.user.post(url, json=refresh).status_code, 409)
        with patch("bugpilot.api.wechat.wake") as wake:
            response = self.user.post(url, json=refresh)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                (response.json()["branch"], response.json()["commit"]), ("", "")
            )
            self.assertNotIn("wx1234567890abcdef", response.text)
            updated = response.json()["platforms"][0]
            self.assertEqual((updated["run_id"], updated["status"]), (rid, "ready"))
            self.assertTrue(updated["wechat"]["qr_refreshing"])
            self.assertEqual(self.user.post(url, json=refresh).status_code, 409)
            wake.assert_called_once_with()

    def test_repo_changes_bind_consent_branch_and_auto_merge(self):
        url = "/api/projects/A"
        body = {"repo_paths": ["/test/A", "/test/B"]}
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET auto_merge=1,main_branch='release' WHERE id='A'"
            )
            conn.execute("UPDATE projects SET enabled=0 WHERE id='B'")
        self.assertEqual(self.admin.patch(url, json=body).status_code, 409)
        body["model_data_paths"] = ["/test/B"]
        self.assertEqual(self.admin.patch(url, json=body).status_code, 409)
        body["shared_repos"] = {"/test/B": ["wrong"]}
        self.assertEqual(self.admin.patch(url, json=body).status_code, 409)
        body["shared_repos"] = {"/test/B": ["B"]}
        with patch("bugpilot.detect.branches", return_value=["main"]):
            self.assertEqual(self.admin.patch(url, json=body).status_code, 409)
        with patch("bugpilot.detect.branches", return_value=["main", "release"]):
            result = self.admin.patch(url, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(
                [r["branch"] for r in result.json()["repos"]], ["release", "release"]
            )
            self.assertFalse(result.json()["auto_merge"])
            self.assertEqual(
                self.admin.patch(url, json={"auto_merge": True}).status_code, 409
            )
            self.assertFalse(
                self.admin.patch(url, json={"repo_paths": ["/test/A"]}).json()[
                    "auto_merge"
                ]
            )
        self.assertFalse(self.admin.get("/api/projects/B").json()["enabled"])

    def test_first_run_hint_is_local_only_and_legacy_admin_is_not_a_new_install(self):
        with patch.dict(os.environ, BUGPILOT_HOME=str(self.root / "empty")):
            app = create_app()

            def needs_setup(host="127.0.0.1", client="127.0.0.1", headers=None):
                with TestClient(
                    app, base_url="http://" + host, client=(client, 50000)
                ) as http:
                    response = http.get("/api/me", headers=headers or {})
                    self.assertEqual(response.status_code, 200)
                    self.assertIsNone(response.json())
                    self.assertIn("no-store", response.headers["cache-control"])
                    return response.headers.get("X-BugPilot-First-Run")

            self.assertEqual(needs_setup(), "1")
            self.assertEqual(needs_setup(headers={"X-Forwarded-For": "127.0.0.1"}), "1")
            self.assertIsNone(
                needs_setup(headers={"X-Forwarded-For": "127.0.0.1, 192.168.1.55"})
            )
            self.assertIsNone(
                needs_setup(headers={"X-Forwarded-Host": "192.168.1.20:8443"})
            )
            from bugpilot.security import session_cookie

            with TestClient(
                app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)
            ) as http:
                http.cookies.set(session_cookie(), "expired")
                stale = http.get("/api/me")
                self.assertEqual(stale.status_code, 200)
                self.assertIsNone(stale.json())
                self.assertEqual(stale.headers.get("X-BugPilot-First-Run"), "1")
                db.admin_code()
                self.assertEqual(http.get("/api/me").status_code, 401)
                with db.connect(write=True) as conn:
                    conn.execute("DELETE FROM users WHERE admin=1")
            self.assertIsNone(needs_setup("192.168.1.10"))
            self.assertIsNone(needs_setup(client="192.168.1.20"))
            with patch.object(app.state, "preview_id", "preview"):
                self.assertIsNone(needs_setup())
            db.admin_code()
            self.assertIsNone(needs_setup())
            with db.connect(write=True) as conn:
                conn.execute("UPDATE users SET code='' WHERE admin=1")
            self.assertFalse(db.admin_initialized())
            self.assertIsNone(needs_setup())
            with self.assertRaisesRegex(ValueError, "管理员已存在"):
                db.admin_code()

    def test_disabling_preview_and_adding_repo_in_same_patch_succeeds(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,"
                "package_name,cert_sha256,command,updated_at) "
                "VALUES('A','android',1,0,'com.example.a','aa','[]',?)",
                (db.now(),),
            )
        with patch("bugpilot.detect.branches", return_value=["main"]):
            # Still enabled -> rejected
            self.assertEqual(
                self.admin.patch(
                    "/api/projects/A",
                    json={
                        "repo_paths": ["/test/A", "/test/B"],
                        "model_data_paths": ["/test/B"],
                        "shared_repos": {"/test/B": ["B"]},
                    },
                ).status_code,
                409,
            )
            # Disabling Android preview and adding repo in the same save -> succeeds
            resp = self.admin.patch(
                "/api/projects/A",
                json={
                    "android_enabled": False,
                    "repo_paths": ["/test/A", "/test/B"],
                    "model_data_paths": ["/test/B"],
                    "shared_repos": {"/test/B": ["B"]},
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(len(resp.json()["repos"]), 2)
            self.assertFalse(resp.json()["android"]["enabled"])

    def test_simultaneous_first_start_and_rejected_database_link(self):
        with patch.dict(os.environ, BUGPILOT_HOME=str(self.root / "parallel")):
            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(lambda _: db.setup(), range(16)))
            with db.connect() as conn:
                self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
        with patch.dict(os.environ, BUGPILOT_HOME=str(self.root / "unsafe")):
            db.home().mkdir(mode=0o700)
            target = self.root / "outside.txt"
            target.write_text("untouched")
            (db.home() / "bugpilot.sqlite3").symlink_to(target)
            with self.assertRaises(ValueError):
                db.setup()
            self.assertEqual(target.read_text(), "untouched")

    def test_concurrent_numbering_and_review_permissions(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            reports = list(
                pool.map(
                    lambda i: self.user.post(
                        self.bugs, json={"description": str(i)}
                    ).json(),
                    range(10),
                )
            )
        self.assertEqual(sorted(r["number"] for r in reports), list(range(1, 11)))
        path = self.bugs + "/1/transition"
        other = self.client()
        self.login(other, self.invite("A"))
        self.assertEqual(
            self.admin.post(
                path, json={"action": "release", "version": "1"}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.admin.post(path, json={"action": "more"}).json()["status"], "more"
        )
        self.assertEqual(other.post(path, json={"action": "retry"}).status_code, 403)
        self.assertEqual(
            self.user.post(path, json={"action": "retry"}).json()["status"], "pending"
        )
        self.assertEqual(
            self.admin.post(path, json={"action": "manual"}).json()["status"], "manual"
        )
        self.assertEqual(
            self.user.post(path, json={"action": "retry"}).status_code, 403
        )
        with db.connect(write=True) as conn:
            conn.execute("UPDATE bugs SET status='modified' WHERE number=1")
        self.assertEqual(
            self.user.post(path, json={"action": "release"}).status_code, 403
        )
        self.assertEqual(
            self.admin.post(path, json={"action": "release"}).status_code, 422
        )
        self.assertEqual(
            self.admin.post(path, json={"action": "release", "version": "1.1"}).json()[
                "status"
            ],
            "retest",
        )
        self.assertEqual(other.post(path, json={"action": "close"}).status_code, 403)
        reopened = self.user.post(
            path, json={"action": "reopen", "text": "仍存在"}
        ).json()
        self.assertEqual(
            (reopened["status"], reopened["number"], reopened["test_version"]),
            ("pending", 1, ""),
        )

    def test_health_confirms_only_the_requested_installed_release(self):
        release = self.root / "versions" / "0.2.0-test"
        key = "X-BugPilot-Expected-Release"
        with patch.object(db, "RELEASE", release):
            for headers in ({}, {key: "0.2.0-other"}):
                self.assertNotIn(
                    "release", self.admin.get("/healthz", headers=headers).json()
                )
            result = self.admin.get("/healthz", headers={key: release.name}).json()
            self.assertEqual(result["release"], release.name)

    def test_preview_cookie_and_health_do_not_replace_main_session(self):
        with patch.dict(
            os.environ,
            {
                "BUGPILOT_SESSION_COOKIE": "bugpilot_preview_test",
                "BUGPILOT_PREVIEW_ID": "preview-token",
                "BUGPILOT_PREVIEW_COMMIT": "a" * 40,
                "BUGPILOT_LAN_URL": "https://192.168.1.8:9443",
            },
        ):
            app = create_app()
            client = self.enterContext(
                TestClient(app, base_url="https://192.168.1.8:9443")
            )
            login = client.post("/api/login", json={"code": self.secret})
            self.assertEqual(login.status_code, 200, login.text)
            self.assertTrue(login.json()["preview"])
            self.assertIsNotNone(client.cookies.get("bugpilot_preview_test"))
            self.assertIsNone(client.cookies.get("bugpilot"))
            self.assertTrue(client.get("/api/me").json()["preview"])
            health = client.get("/healthz").json()
            self.assertEqual(health["preview_id"], "preview-token")
            self.assertEqual(health["preview_commit"], "a" * 40)
            self.assertEqual(db.lan_url(), "https://192.168.1.8:9443")
        main = self.admin.get("/api/me")
        self.assertEqual(main.status_code, 200, main.text)
        self.assertFalse(main.json()["preview"])

    def test_external_rs256_audience_identity_and_lan_boundary(self):
        cf = Cloudflare(
            team="test",
            aud="a" * 64,
            hostname="bugs.example.org",
            admin_email="admin@example.org",
        )
        outside = self.enterContext(
            TestClient(create_app("external"), base_url="https://" + cf.hostname)
        )
        self.assertEqual(outside.get("/api/me").status_code, 403)
        self.assertEqual(
            self.admin.patch("/api/projects/A", json={"access": "both"}).status_code,
            409,
        )
        with db.connect(write=True) as conn:
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
        self.assertEqual(
            self.admin.patch("/api/projects/A", json={"access": "both"}).status_code,
            200,
        )
        self.assertEqual(
            self.admin.patch(
                "/api/projects/A", json={"repo_paths": ["/test/A", "/test/B"]}
            ).status_code,
            409,
        )
        self.assertEqual(
            self.admin.patch(
                "/api/projects/B", json={"repo_paths": ["/test/B", "/test/A"]}
            ).status_code,
            409,
        )
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        key_client = self.enterContext(patch("bugpilot.security.keys"))
        key_client.return_value.get_signing_key_from_jwt.return_value.key = (
            private_key.public_key()
        )
        claims = dict(
            email="reporter@example.org",
            sub="test-id",
            iss="https://test.cloudflareaccess.com",
            iat=int(time.time()),
            exp=int(time.time()) + 300,
            aud=cf.aud,
        )

        def identity(**override):
            token = jwt.encode(
                claims | override,
                private_key,
                algorithm="RS256",
                headers={"kid": "test"},
            )
            outside.headers["cf-access-jwt-assertion"] = token

        for bad in (
            {"aud": "wrong"},
            {"iss": "https://other"},
            {"exp": 1},
            {"email": "someone@example.org"},
        ):
            identity(**bad)
            self.assertEqual(
                outside.post("/api/login", json={"code": self.code}).status_code, 403
            )
        identity()
        self.login(outside, self.code)
        self.assertEqual(
            outside.post(self.bugs, json={"description": "外网报告"}).json()["status"],
            "pending",
        )
        aid = self.upload(self.bugs + "/1/attachments")
        file = f"/api/attachments/{aid}"
        self.assertEqual(outside.get(file).status_code, 200)
        identity(email="admin@example.org")
        self.assertEqual(outside.get(file).status_code, 403)
        self.login(outside, self.secret)
        self.assertEqual([p["id"] for p in outside.get("/api/projects").json()], ["A"])
        self.assertEqual(outside.get("/api/projects/B").status_code, 404)
        self.assertEqual(
            outside.patch("/api/projects/B", json={"access": "both"}).status_code, 404
        )
        self.admin.patch("/api/projects/A", json={"access": "lan"})
        self.assertEqual(outside.get(file).status_code, 404)
        self.assertEqual(outside.get(self.bugs).status_code, 404)
        self.assertEqual(self.user.get(file).status_code, 200)

    def test_agent_verified_repository_stays_enabled_and_hides_reasons_from_members(
        self,
    ):
        with db.connect(write=True) as conn:
            repo = {
                **json.loads(
                    conn.execute("SELECT repos FROM projects WHERE id='A'").fetchone()[
                        0
                    ]
                )[0],
                "verify": "agent",
                "checks": [],
                "unverified": ["工作树缺少可本地使用的 node_modules"],
            }
            conn.execute(
                "UPDATE projects SET repos=? WHERE id='A'", (json.dumps([repo]),)
            )
        project = self.admin.get("/api/projects/A").json()
        self.assertEqual(
            (project["enabled"], project["blockers"], project["repos"][0]["verify"]),
            (True, [], "agent"),
        )
        self.assertEqual(
            project["unverified"], ["A: 工作树缺少可本地使用的 node_modules"]
        )
        member = self.user.get("/api/projects/A").json()
        self.assertEqual(
            (member["enabled"], member["repos"], member["unverified"]),
            (True, [], ["此项目由 Agent 自行验证，BugPilot 不做独立验证"]),
        )
        self.assertEqual(
            self.admin.patch("/api/projects/A", json={"enabled": True}).status_code, 200
        )

    def test_default_agent_repository_stays_visible_to_members_without_reasons(self):
        with db.connect(write=True) as conn:
            repo = {
                **json.loads(
                    conn.execute("SELECT repos FROM projects WHERE id='A'").fetchone()[
                        0
                    ]
                )[0],
                "verify": "agent",
                "checks": [],
                "unverified": [],
            }
            conn.execute(
                "UPDATE projects SET repos=? WHERE id='A'", (json.dumps([repo]),)
            )
        project = self.admin.get("/api/projects/A").json()
        self.assertEqual(
            (project["enabled"], project["blockers"], project["unverified"]),
            (True, [], []),
        )
        self.assertEqual(project["repos"][0]["verify"], "agent")
        member = self.user.get("/api/projects/A").json()
        self.assertEqual(
            (member["enabled"], member["repos"], member["unverified"]),
            (True, [], ["此项目由 Agent 自行验证，BugPilot 不做独立验证"]),
        )

    def test_lan_cert_guide_downloads_and_external_isolation(self):
        pki = self.root / "caddy/data/caddy/pki/authorities/local"
        pki.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "/usr/bin/openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                str(pki / "root.key"),
                "-out",
                str(pki / "root.crt"),
                "-days",
                "7",
                "-subj",
                "/CN=BugPilot API Test CA",
            ],
            check=True,
            capture_output=True,
        )
        # Unauthenticated LAN client can view the public /cert onboarding page and downloads.
        anon = TestClient(create_app("lan"), base_url="https://127.0.0.1:8443")
        guide = anon.get("/cert")
        self.assertEqual(guide.status_code, 200)
        self.assertIn("BugPilot API Test CA", guide.text)
        self.assertIn("/cert/setup.js", guide.text)
        self.assertEqual(anon.get("/cert/setup.js").status_code, 200)

        mc = anon.get("/cert/bugpilot-root-ca.mobileconfig")
        self.assertEqual(mc.status_code, 200)
        self.assertEqual(mc.headers["content-type"], "application/x-apple-aspen-config")
        self.assertIn("com.apple.security.root", mc.text)

        crt = anon.get("/cert/bugpilot-root-ca.crt")
        self.assertEqual(crt.status_code, 200)
        self.assertIn("BEGIN CERTIFICATE", crt.text)
        self.assertNotIn("PRIVATE KEY", crt.text)

        cer = anon.get("/cert/bugpilot-root-ca.cer")
        self.assertEqual(cer.status_code, 200)
        self.assertGreater(len(cer.content), 100)

        # /api/lan-cert requires login; both members and admins can read it over LAN.
        self.assertEqual(anon.get("/api/lan-cert").status_code, 401)
        info = self.user.get("/api/lan-cert")
        self.assertEqual(info.status_code, 200)
        data = info.json()
        self.assertTrue(data["available"])
        self.assertEqual(data["subject"], "BugPilot API Test CA")
        self.assertEqual(data["qr_url"], "/api/lan-cert/qr.png")
        qr = self.user.get("/api/lan-cert/qr.png")
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr.headers["content-type"], "image/png")
        self.assertTrue(qr.content.startswith(b"\x89PNG"))

        # External entry must never expose LAN root CA endpoints.
        ext = TestClient(create_app("external"), base_url="https://bug.example.org")
        self.assertEqual(ext.get("/cert").status_code, 404)
        self.assertEqual(ext.get("/cert/bugpilot-root-ca.crt").status_code, 404)
        with db.connect(write=True) as conn:
            db.save_setting(
                conn,
                "cloudflare",
                Cloudflare(
                    team="team",
                    aud="aud-test-1234567890",
                    hostname="bug.example.org",
                    admin_email="admin@example.org",
                ).model_dump_json(),
            )
        with patch("bugpilot.security.access_email", return_value="admin@example.org"):
            ext_headers = {"cf-access-jwt-assertion": "stub"}
            self.assertEqual(ext.get("/cert", headers=ext_headers).status_code, 404)
            self.assertEqual(
                ext.post(
                    "/api/login",
                    json={"code": self.secret},
                    headers=ext_headers,
                ).status_code,
                200,
            )
            ext_info = ext.get("/api/lan-cert", headers=ext_headers)
            self.assertEqual(ext_info.status_code, 200)
            self.assertFalse(ext_info.json()["available"])
            self.assertEqual(
                ext.get("/api/lan-cert/qr.png", headers=ext_headers).status_code, 404
            )

    def test_login_and_me_return_authoritative_entry_for_lan_and_external(self):
        # LAN entry returns entry="lan" on both /api/login and /api/me.
        lan_client = TestClient(create_app("lan"), base_url="https://192.168.9.6:8443")
        lan_login = lan_client.post("/api/login", json={"code": self.secret})
        self.assertEqual(lan_login.status_code, 200)
        self.assertEqual(lan_login.json()["entry"], "lan")
        lan_me = lan_client.get("/api/me")
        self.assertEqual(lan_me.status_code, 200)
        self.assertEqual(lan_me.json()["entry"], "lan")

        # External entry (even with a custom non-workers.dev domain) returns entry="external".
        with db.connect(write=True) as conn:
            db.save_setting(
                conn,
                "cloudflare",
                Cloudflare(
                    team="team",
                    aud="aud-test-1234567890",
                    hostname="bugs.company.example",
                    admin_email="admin@example.org",
                ).model_dump_json(),
            )
        ext_client = TestClient(
            create_app("external"), base_url="https://bugs.company.example"
        )
        with patch("bugpilot.security.access_email", return_value="admin@example.org"):
            headers = {"cf-access-jwt-assertion": "stub"}
            ext_login = ext_client.post(
                "/api/login", json={"code": self.secret}, headers=headers
            )
            self.assertEqual(ext_login.status_code, 200)
            self.assertEqual(ext_login.json()["entry"], "external")
            ext_me = ext_client.get("/api/me", headers=headers)
            self.assertEqual(ext_me.status_code, 200)
            self.assertEqual(ext_me.json()["entry"], "external")

    def test_project_settings_can_set_and_reset_alias(self):
        # Admin can set a short display alias and reset back to the primary repo directory name.
        updated = self.admin.patch("/api/projects/A", json={"name": "官网门户"})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["name"], "官网门户")
        self.assertEqual(self.admin.get("/api/projects/A").json()["name"], "官网门户")
        # Member cannot rename a project.
        self.assertEqual(
            self.user.patch("/api/projects/A", json={"name": "越权"}).status_code, 403
        )
        # Non-printable control characters are rejected.
        self.assertEqual(
            self.admin.patch(
                "/api/projects/A", json={"name": "bad\x07name"}
            ).status_code,
            409,
        )
        # Empty string resets back to the primary directory name.
        reset = self.admin.patch("/api/projects/A", json={"name": ""})
        self.assertEqual(reset.status_code, 200, reset.text)
        self.assertEqual(reset.json()["name"], "A")

    def test_admin_and_member_can_update_own_alias(self):
        # Anonymous requests cannot update profile.
        anon = self.client()
        self.assertEqual(anon.patch("/api/me", json={"name": "游客"}).status_code, 401)
        # Admin updates own alias (surrounding whitespace stripped).
        admin_res = self.admin.patch("/api/me", json={"name": "  老王  "})
        self.assertEqual(admin_res.status_code, 200, admin_res.text)
        self.assertEqual(admin_res.json()["name"], "老王")
        self.assertEqual(self.admin.get("/api/me").json()["name"], "老王")
        # Member updates own alias without affecting admin; team list reflects new name.
        member_res = self.user.patch("/api/me", json={"name": "小李"})
        self.assertEqual(member_res.status_code, 200, member_res.text)
        self.assertEqual(member_res.json()["name"], "小李")
        self.assertEqual(self.user.get("/api/me").json()["name"], "小李")
        self.assertEqual(self.admin.get("/api/me").json()["name"], "老王")
        team = self.admin.get("/api/team/members").json()
        self.assertEqual(next(m["name"] for m in team if m["id"] == self.uid), "小李")
        # Subsequent submissions use the updated alias.
        created = self.user.post(self.bugs, json={"description": "别名验证"})
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["reporter"], "小李")
        # Invalid inputs are rejected.
        for bad in ("", "   ", "x" * 65, "bad\x07name"):
            self.assertEqual(
                self.user.patch("/api/me", json={"name": bad}).status_code, 422
            )

    def test_project_head_cache_reuses_and_invalidates_on_new_commit(self):
        from bugpilot import repair as repair_mod
        from bugpilot.previews import shared as preview_shared
        from test_wechat_preview import git

        repo, head = self.preview_project()
        with db.connect() as conn:
            repos = json.loads(
                conn.execute("SELECT repos FROM projects WHERE id='A'").fetchone()[0]
            )
        preview_shared.clear_head_cache()
        with patch.object(
            repair_mod, "_baseline_head", wraps=repair_mod._baseline_head
        ) as spy:
            first = preview_shared.project_head(repos)
            second = preview_shared.project_head(repos)
            self.assertEqual(first.base, head)
            self.assertEqual(second.base, head)
            self.assertEqual(spy.call_count, 1)

            git(repo, "switch", "-q", "main")
            (repo / "next.txt").write_text("v2\n")
            git(repo, "add", "next.txt")
            git(repo, "commit", "-qm", "Next commit")
            new_head = git(repo, "rev-parse", "HEAD")
            third = preview_shared.project_head(repos)
            self.assertEqual(third.base, new_head)
            self.assertEqual(spy.call_count, 2)

    def test_clean_image_bytes_applies_exif_orientation_and_avoids_opaque_rgba(self):
        import io
        from PIL import Image
        from bugpilot.api import clean_image_bytes

        # 1. JPEG with EXIF Orientation=6 (90 deg CW) is transposed to upright 40x100 before stripping EXIF.
        raw_jpg = Image.new("RGB", (100, 40), (200, 50, 50))
        exif = Image.Exif()
        exif[0x0112] = 6  # Orientation = Rotate 90 CW
        buf_jpg = io.BytesIO()
        raw_jpg.save(buf_jpg, format="JPEG", exif=exif.tobytes())
        cleaned_jpg, fmt_jpg = clean_image_bytes(buf_jpg.getvalue())
        self.assertEqual(fmt_jpg, "jpeg")
        with Image.open(io.BytesIO(cleaned_jpg)) as out_jpg:
            self.assertEqual(out_jpg.size, (40, 100))
            self.assertNotIn(0x0112, out_jpg.getexif())

        # 2. Opaque WebP converts to 24-bit RGB PNG instead of 32-bit RGBA PNG; transparent PNG keeps RGBA.
        opaque_webp = io.BytesIO()
        Image.new("RGB", (80, 60), (20, 120, 220)).save(opaque_webp, format="WEBP")
        cleaned_png, fmt_png = clean_image_bytes(opaque_webp.getvalue())
        self.assertEqual(fmt_png, "png")
        with Image.open(io.BytesIO(cleaned_png)) as out_png:
            self.assertEqual(out_png.mode, "RGB")

        alpha_png = io.BytesIO()
        Image.new("RGBA", (32, 32), (20, 120, 220, 128)).save(alpha_png, format="PNG")
        cleaned_alpha, _ = clean_image_bytes(alpha_png.getvalue())
        with Image.open(io.BytesIO(cleaned_alpha)) as out_alpha:
            self.assertEqual(out_alpha.mode, "RGBA")

    def test_login_rate_limits_repeated_invalid_codes(self):
        from bugpilot import security

        client = self.client()
        security.reset_auth_rate_limits()
        try:
            for _ in range(security._AUTH_RATE_LIMIT):
                res = client.post("/api/login", json={"code": "wrong-code-12345"})
                self.assertEqual(res.status_code, 401)
            blocked = client.post("/api/login", json={"code": "wrong-code-12345"})
            self.assertEqual(blocked.status_code, 429)
        finally:
            security.reset_auth_rate_limits()
