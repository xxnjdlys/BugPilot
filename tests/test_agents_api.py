import json
import fcntl
import os
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import agents, db, pi_agent, schedule, worker
import pi_stub
from bugpilot.__main__ import main
from bugpilot.api import create_app


def utc(hour, minute=0, second=0):
    return datetime(2026, 12, 17, hour, minute, second, tzinfo=UTC)


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class AgentsApiWorkerTest(unittest.TestCase):
    default = "pi/zai-coding-cn/glm-5.4"
    mock = "pi/mock/mock-1"
    assist = "/api/projects/A/description-assist"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.bin = self.home / "bin"
        self.bin.mkdir(parents=True)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.root / "data"),
                    "HOME": str(self.home),
                    "PATH": str(self.bin),
                },
            )
        )
        for key in ("CODEX_HOME", "BUGPILOT_CODEX_AUTH_FILE", "BUGPILOT_CODEX"):
            os.environ.pop(key, None)
        self.clock = Clock(utc(10, 7, 20))
        self.enterContext(patch.object(schedule, "_now", self.clock))
        self.agent_dir = pi_stub.install(self)
        self.app = create_app()
        self.admin = self.client()
        self.login(self.admin, db.admin_code())
        with db.connect(write=True) as conn:
            repo = {
                "path": "/test/A",
                "name": "A",
                "branch": "main",
                "stack": "Python",
                "checks": [],
                "blockers": [],
                "guides": [],
                "managers": [],
            }
            conn.execute(
                "INSERT INTO projects(id,name,access,root,repos) VALUES('A','A','lan','/test/A',?)",
                (json.dumps([repo]),),
            )
        self.member = self.client()
        self.login(self.member, self.invite())
        self.url = "/api/agents"

    def client(self, app=None):
        return self.enterContext(
            TestClient(app or self.app, base_url="http://127.0.0.1")
        )

    def login(self, client, code):
        result = client.post("/api/login", json={"code": code})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def invite(self):
        result = self.admin.post(
            "/api/projects/A/members",
            json={"name": "成员", "email": "member@example.org"},
        )
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()["code"]

    def submit(self, description="分页尾页显示不全"):
        result = self.admin.post(
            "/api/projects/A/bugs", json={"description": description}
        )
        self.assertEqual(result.status_code, 200, result.text)
        number = result.json()["number"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET updated_at=? WHERE project_id='A' AND number=?",
                ("2020-01-01T00:00:00.000+00:00", number),
            )
        return number

    def test_description_only_save_does_not_pin_a_default_repair_model(self):
        saved = self.admin.patch(self.url, json={"description_model": self.mock})
        self.assertEqual(saved.status_code, 200, saved.text)
        pi_stub.not_ready(self.agent_dir, "zai-coding-cn")
        changed = self.admin.get(self.url + "?refresh=1").json()
        self.assertEqual(changed["active"], self.mock)
        self.assertEqual(changed["description_model"], self.mock)

    def test_description_model_defaults_and_independent_selection(self):
        flash = "pi/deepseek/deepseek-v4-flash"
        (self.agent_dir / "catalogue").write_text(
            pi_stub.CATALOGUE
            + "deepseek deepseek-v4-pro 1M 64K yes no\n"
            + "deepseek deepseek-v4-flash 1M 64K yes no\n"
        )
        current = self.admin.get(self.url).json()
        self.assertEqual(current["description_model"], flash)
        self.assertEqual(current["active"], self.default)
        self.assertEqual(self.member.get(self.assist).json(), "deepseek")
        # Saving unrelated settings does not pin an automatically selected model.
        self.admin.patch(self.url, json={"thinking_level": "high"})
        pi_stub.not_ready(self.agent_dir, "deepseek")
        pi_stub.not_ready(self.agent_dir, "zai-coding-cn")
        self.assertEqual(
            self.admin.get(self.url + "?refresh=1").json()["description_model"],
            self.mock,
        )
        for invalid in (None, "pi/mock/gone", flash):
            self.assertEqual(
                self.admin.patch(
                    self.url, json={"description_model": invalid}
                ).status_code,
                422,
            )
        saved = self.admin.patch(
            self.url, json={"description_model": "pi/other/other-1"}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["active"], current["active"])
        self.assertEqual(saved.json()["thinking_level"], "high")
        self.assertEqual(saved.json()["next_scan_at"], current["next_scan_at"])
        (self.agent_dir / "not-ready").write_text("")
        self.assertEqual(
            self.admin.get(self.url + "?refresh=1").json()["description_model"],
            "pi/other/other-1",
        )
        self.assertEqual(self.member.get(self.assist).json(), "other")
        pi_stub.not_ready(self.agent_dir, "other")
        pi_stub.forget()
        self.assertIsNone(self.member.get(self.assist).json())

    def test_description_assist_is_project_scoped_and_does_not_submit(self):
        self.admin.patch(self.url, json={"description_model": self.mock})
        body = {"description": "只发了一次却收到两条", "provider": "mock"}
        with patch.object(
            pi_agent, "draft_description", return_value={"description": "消息重复"}
        ) as draft:
            self.assertEqual(self.member.get(self.assist).json(), "mock")
            self.assertEqual(
                self.client().post(self.assist, json=body).status_code, 401
            )
            other = self.assist.replace("/A/", "/B/")
            self.assertEqual(self.member.get(other).status_code, 404)
            self.assertEqual(self.member.post(other, json=body).status_code, 404)
            for extra in (
                {"description": " "},
                {"description": "x" * 12001},
                {"model": "other"},
                {"images": []},
            ):
                self.assertEqual(
                    self.member.post(self.assist, json=body | extra).status_code, 422
                )
            self.assertEqual(
                self.member.post(
                    self.assist, json=body | {"provider": "old"}
                ).status_code,
                409,
            )
            draft.assert_not_called()
            result = self.member.post(self.assist, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["description"], "消息重复")
            runtime, description = draft.call_args.args
            self.assertEqual(runtime.profile.id, self.mock)
            self.assertEqual(runtime.effective_thinking, "off")
            self.assertEqual(description, body["description"])
            self.assertEqual(self.member.get("/api/projects/A/bugs").json(), [])
            with patch.object(self.app.state, "preview_id", "isolated"):
                self.assertIsNone(self.member.get(self.assist).json())
                self.assertEqual(
                    self.member.post(self.assist, json=body).status_code, 409
                )
            draft.assert_called_once()

    def test_paused_project_allows_explicit_drafts_without_starting_repairs(self):
        self.admin.patch(self.url, json={"description_model": self.mock})
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET enabled=0 WHERE id='A'")
        body = {"provider": "mock", "description": "只发了一次却收到两条"}
        with (
            patch.object(
                pi_agent, "draft_description", return_value={"description": "消息重复"}
            ) as draft,
            patch.object(worker, "wake_requests") as wake,
        ):
            self.assertEqual(self.member.get(self.assist).json(), "mock")
            self.assertEqual(
                self.client().post(self.assist, json=body).status_code, 401
            )
            with patch.object(self.app.state, "preview_id", "isolated"):
                self.assertIsNone(self.member.get(self.assist).json())
                self.assertEqual(
                    self.member.post(self.assist, json=body).status_code, 409
                )
            blocked = self.member.post(
                self.assist, json=body | {"description": "token=example_private_value"}
            )
            self.assertEqual(blocked.status_code, 422)
            draft.assert_not_called()
            result = self.member.post(self.assist, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["description"], "消息重复")
            draft.assert_called_once()
            self.assertEqual(draft.call_args.args[1], body["description"])
            wake.assert_not_called()
        self.assertEqual(self.member.get("/api/projects/A/bugs").json(), [])
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT enabled FROM projects WHERE id='A'").fetchone()[0],
                0,
            )
            self.assertIsNone(conn.execute("SELECT 1 FROM run_requests").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM runs").fetchone())

    def test_description_assist_rejects_secrets_and_unusable_model_output(self):
        body = {
            "provider": self.member.get(self.assist).json(),
            "description": "加载失败",
        }
        secret = "token=example_private_value"
        with patch.object(pi_agent, "draft_description") as draft:
            blocked = self.member.post(self.assist, json=body | {"description": secret})
            self.assertEqual(blocked.status_code, 422)
            self.assertNotIn(secret, blocked.text)
            draft.assert_not_called()

        for output in (
            "not json",
            '{"description": " "}',
            '{"description": "ok", "question": {"text": "?"}}',
            json.dumps({"description": secret}),
            json.dumps({"description": "标题\n\n" + secret}),
        ):
            event = {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "stopReason": "stop",
                    "content": [{"type": "text", "text": output}],
                },
            }
            with (
                self.subTest(output=output),
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        [], 0, json.dumps(event).encode()
                    ),
                ) as run,
            ):
                result = self.member.post(self.assist, json=body)
                self.assertEqual(result.status_code, 502)
                self.assertNotIn(secret, result.text)
                self.assertNotIn(body["description"], str(run.call_args.args))
                self.assertIn("--no-tools", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["timeout"], 30)
        with patch.object(
            subprocess, "run", side_effect=subprocess.TimeoutExpired("pi", 30)
        ):
            self.assertEqual(self.member.post(self.assist, json=body).status_code, 504)
        self.assertEqual(self.member.get("/api/projects/A/bugs").json(), [])

    def test_permissions_defaults_and_pi_options(self):
        anonymous = self.client()
        self.assertEqual(anonymous.get(self.url).status_code, 401)
        self.assertEqual(
            anonymous.patch(self.url, json={"favorites": []}).status_code, 401
        )
        self.assertEqual(self.member.get(self.url).status_code, 403)
        self.assertEqual(
            self.member.patch(self.url, json={"favorites": []}).status_code, 403
        )
        self.assertEqual(self.member.get(self.url + "?refresh=1").status_code, 403)
        body = self.admin.get(self.url).json()
        self.assertEqual(
            (body["active"], body["favorites"], body["interval_minutes"]),
            (self.default, [], 30),
        )
        self.assertTrue(body["next_scan_at"])
        options = {item["id"]: item for item in body["options"]}
        self.assertEqual(
            sorted(options),
            [self.mock, "pi/mock/mock-plain", "pi/other/other-1", self.default],
        )
        self.assertEqual(
            (options[self.default]["cli"], options[self.default]["ready"]),
            ("Pi", True),
        )
        self.assertEqual(
            (
                options["pi/mock/mock-plain"]["ready"],
                options["pi/mock/mock-plain"]["images"],
            ),
            (True, False),
        )
        self.assertNotIn("installed", options[self.default])
        self.assertNotIn("configured", options[self.default])
        saved = self.admin.patch(
            self.url, json={"active": self.mock, "favorites": [self.default, self.mock]}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(
            (saved.json()["active"], saved.json()["favorites"]),
            (self.mock, [self.default, self.mock]),
        )

    def test_refresh_rereads_the_catalogue_and_readiness(self):
        self.assertEqual(self.admin.get(self.url).status_code, 200)
        (self.agent_dir / "catalogue").write_text(
            pi_stub.CATALOGUE + "late  late-1  1M  1K  no  no\n"
        )
        (self.agent_dir / "not-ready").write_text("other\n")
        cached = self.admin.get(self.url).json()
        self.assertNotIn("pi/late/late-1", {item["id"] for item in cached["options"]})
        self.assertTrue(
            next(i for i in cached["options"] if i["id"] == "pi/other/other-1")["ready"]
        )
        refreshed = self.admin.get(self.url + "?refresh=1").json()
        options = {item["id"]: item for item in refreshed["options"]}
        self.assertIn("pi/late/late-1", options)
        self.assertFalse(options["pi/other/other-1"]["ready"])
        self.assertTrue(options[self.default]["ready"])

    def test_invalid_updates_are_rejected_without_changing_config(self):
        before = self.admin.get(self.url).json()
        invalid = [
            {},
            {"active": None},
            {"favorites": None},
            {"interval_minutes": None},
            {"active": ""},
            {"active": " "},
            {"active": "pi/mock/unknown"},
            {"active": "codex/openai/default"},
            {"active": 1},
            {"favorites": [""]},
            {"favorites": ["unknown/id"]},
            {"favorites": [self.default, self.default]},
            {"interval_minutes": 0},
            {"interval_minutes": -1},
            {"interval_minutes": 1441},
            {"interval_minutes": 30.0},
            {"interval_minutes": True},
            {"interval_minutes": "30"},
            {"active": self.default, "extra": True},
            {"api_key": "x"},
        ]
        for payload in invalid:
            with self.subTest(payload=payload):
                response = self.admin.patch(self.url, json=payload)
                self.assertEqual(response.status_code, 422, response.text)
        after = self.admin.get(self.url).json()
        self.assertEqual(
            (
                after["active"],
                after["favorites"],
                after["interval_minutes"],
                after["next_scan_at"],
            ),
            (
                before["active"],
                before["favorites"],
                before["interval_minutes"],
                before["next_scan_at"],
            ),
        )

    def test_save_restart_switch_and_missing_pi_409(self):
        saved = self.admin.patch(
            self.url,
            json={
                "active": self.mock,
                "favorites": [self.default, self.mock],
                "interval_minutes": 15,
            },
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        body = saved.json()
        self.assertEqual(
            (body["active"], body["favorites"], body["interval_minutes"]),
            (self.mock, [self.default, self.mock], 15),
        )
        self.assertEqual(body["next_scan_at"], "2026-12-17T10:22:00+00:00")

        admin = self.client(create_app())
        self.login(admin, db.admin_identity()[1])
        restarted = admin.get(self.url).json()
        self.assertEqual(
            (
                restarted["active"],
                restarted["favorites"],
                restarted["interval_minutes"],
                restarted["next_scan_at"],
            ),
            (
                self.mock,
                [self.default, self.mock],
                15,
                "2026-12-17T10:22:00+00:00",
            ),
        )

        self.clock.value = utc(10, 9)
        switched = admin.patch(self.url, json={"active": self.default})
        self.assertEqual(switched.status_code, 200, switched.text)
        self.assertEqual(switched.json()["next_scan_at"], "2026-12-17T10:22:00+00:00")
        changed = admin.patch(self.url, json={"interval_minutes": 10})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["next_scan_at"], "2026-12-17T10:19:00+00:00")

        with patch.object(agents, "_program", return_value=None):
            failed = admin.patch(self.url, json={"active": self.mock})
        self.assertEqual(failed.status_code, 409, failed.text)
        self.assertIn("Pi", failed.json()["detail"])
        (self.agent_dir / "catalogue").write_text(
            pi_stub.CATALOGUE.replace("mock-1", "gone")
        )
        pi_stub.forget()
        # A model Pi no longer lists is simply not a valid choice any more.
        failed = admin.patch(self.url, json={"active": self.mock})
        self.assertEqual(failed.status_code, 422, failed.text)
        with self.assertRaises(agents.Unavailable) as gone:
            agents.resolve(self.mock)
        self.assertIn("模型目录", str(gone.exception))
        # The vanished favourite has to go with it.
        self.assertEqual(
            admin.patch(
                self.url, json={"active": self.default, "favorites": [self.default]}
            ).status_code,
            200,
        )

        current = admin.get(self.url).json()
        self.assertEqual(
            (current["active"], current["interval_minutes"], current["next_scan_at"]),
            (self.default, 10, "2026-12-17T10:19:00+00:00"),
        )

    def test_retired_favorites_are_dropped_and_a_retired_active_id_blocks_the_worker(
        self,
    ):
        with db.connect(write=True) as conn:
            db.save_setting(
                conn,
                "agents",
                json.dumps(
                    {
                        "active": "codex/openai/default",
                        "favorites": ["codex/openai/default", self.default],
                        "interval_minutes": 30,
                    }
                ),
            )
        body = self.admin.get(self.url).json()
        self.assertEqual(
            (body["active"], body["favorites"]),
            ("codex/openai/default", [self.default]),
        )
        self.submit()
        job = worker.claim()
        self.assertEqual(job["active"], "codex/openai/default")
        outcome = worker.execute(job)
        self.assertEqual(outcome.result, "manual")
        self.assertIn("请在 Agents 页面重新选择模型后 resume", outcome.error)
        worker.finish(job["id"], outcome)
        with db.connect() as conn:
            fault = conn.execute("SELECT fault FROM projects WHERE id='A'").fetchone()[
                0
            ]
        self.assertIn("Agents 页面", fault)
        self.assertEqual(worker.run(), [])

    def test_worker_claim_pins_agent_choice(self):
        self.submit()
        job = worker.claim()
        self.assertIsNotNone(job)
        self.assertEqual(job["active"], self.default)
        switched = self.admin.patch(self.url, json={"active": self.mock})
        self.assertEqual(switched.status_code, 200, switched.text)
        seen = []

        def stub(**kwargs):
            seen.append(kwargs["runtime"].profile.id)
            return {"result": "manual", "summary": "stub"}

        with patch.object(worker, "repair", side_effect=stub):
            outcome = worker.execute(job)
            worker.finish(job["id"], outcome)
        self.assertEqual(outcome.result, "manual")
        self.assertEqual(seen, [self.default])
        self.assertEqual(self.admin.get(self.url).json()["active"], self.mock)

    def test_agents_page_reports_a_missing_pi_as_a_conflict_not_a_crash(self):
        with patch.object(agents, "_program", return_value=None):
            pi_stub.forget()
            failed = self.admin.get(self.url)
        self.assertEqual(failed.status_code, 409, failed.text)
        self.assertIn("Pi", failed.json()["detail"])

    def test_unreachable_readiness_check_only_marks_providers_not_ready(self):
        self.assertEqual(self.admin.get(self.url).status_code, 200)
        (self.agent_dir / "auth-fails").write_text("1")
        body = self.admin.get(self.url + "?refresh=1")
        self.assertEqual(body.status_code, 200, body.text)
        self.assertTrue(body.json()["options"])
        self.assertTrue(all(not item["ready"] for item in body.json()["options"]))
        saved = self.admin.patch(self.url, json={"interval_minutes": 20})
        self.assertEqual(saved.status_code, 200, saved.text)
        # Readiness is cached per provider, so a later wider set never misses a key.
        (self.agent_dir / "auth-fails").unlink()
        states = agents.readiness(["mock", "zai-coding-cn"], refresh=True)
        self.assertEqual(states["mock"], (True, "api_key"))
        self.assertEqual(states["zai-coding-cn"][0], True)
        # A provider not seen before is checked on its own without disturbing the others.
        self.assertEqual(
            agents.readiness(["mock", "brand-new"])["brand-new"], (True, "api_key")
        )

    def test_doctor_reports_pi_and_provider_readiness(self):
        import contextlib
        import io

        from bugpilot.__main__ import doctor

        (self.agent_dir / "not-ready").write_text("other\n")
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            code = doctor()
        # git, caddy and sandbox-exec are missing from the test PATH, so only the Agent lines matter.
        self.assertEqual(code, 1)
        self.assertIn("Pi 1.10.0-stand-in", captured.getvalue())
        self.assertIn("服务商 other： 未就绪", captured.getvalue())
        self.assertIn("服务商 zai-coding-cn： 就绪", captured.getvalue())

    def test_worker_manual_run_and_scheduled_turns(self):
        changed = self.admin.patch(self.url, json={"interval_minutes": 15})
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["next_scan_at"], "2026-12-17T10:22:00+00:00")
        first = self.submit()
        seen = []

        def stub(**kwargs):
            seen.append(kwargs["ticket"]["number"])
            return {"result": "manual", "summary": "stub"}

        with patch.object(worker, "repair", side_effect=stub):
            manual = worker.run()
            self.assertEqual(
                [(item["task"], item["number"], item["result"]) for item in manual],
                [("bug-A-1", first, "manual")],
            )
            self.assertEqual(seen, [first])
            self.assertEqual(
                self.admin.get(self.url).json()["next_scan_at"],
                "2026-12-17T10:22:00+00:00",
            )
            second = self.submit()
            self.clock.value = utc(10, 10)
            self.assertEqual(worker.run(scheduled=True), [])
            self.assertEqual(seen, [first])
            with db.connect() as conn:
                status = conn.execute(
                    "SELECT status FROM bugs WHERE project_id='A' AND number=?",
                    (second,),
                ).fetchone()[0]
            self.assertEqual(status, "pending")
            self.clock.value = utc(10, 22)
            due = worker.run(scheduled=True)
            self.assertEqual(
                [(item["task"], item["number"], item["result"]) for item in due],
                [("bug-A-2", second, "manual")],
            )
            self.assertEqual(seen, [first, second])
            self.assertEqual(
                self.admin.get(self.url).json()["next_scan_at"],
                "2026-12-17T10:37:00+00:00",
            )
            self.assertEqual(worker.run(scheduled=True), [])
            self.assertEqual(seen, [first, second])
        detail = self.admin.get(f"/api/projects/A/bugs/{second}").json()
        self.assertEqual(
            (detail["bug"]["status"], len(detail["runs"]), detail["runs"][0]["result"]),
            ("manual", 1, "manual"),
        )

    def test_manual_request_is_admin_only_allows_paused_and_respects_blockers(
        self,
    ):
        url = "/api/projects/A/run"
        with patch.object(worker, "wake_requests") as wake:
            self.assertEqual(self.member.post(url).status_code, 403)
            empty = self.admin.post(url)
            self.assertEqual(empty.status_code, 409, empty.text)
            self.assertIn("没有待处理", empty.json()["detail"])
            number = self.submit()
            before = self.admin.get(self.url).json()["next_scan_at"]
            accepted = self.admin.post(url)
            self.assertEqual(accepted.status_code, 202, accepted.text)
            self.assertEqual(accepted.json(), {"queued": True})
            self.assertEqual(self.admin.post(url).status_code, 202)
            wake.assert_called_once_with()
            with db.connect() as conn:
                rows = conn.execute("SELECT project_id FROM run_requests").fetchall()
            self.assertEqual([row[0] for row in rows], ["A"])
            self.assertEqual(self.admin.get(self.url).json()["next_scan_at"], before)
            self.assertEqual(self.admin.post("/api/projects/NOPE/run").status_code, 404)

        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM run_requests")
        paused = self.admin.patch("/api/projects/A", json={"enabled": False})
        self.assertEqual(paused.status_code, 200, paused.text)
        # 暂停自动修复后，定时扫描与全局 --all 仍跳过该项目，但管理员手动请求可以按需执行。
        with patch.object(worker, "repair") as repair_mock:
            self.assertEqual(worker.run(scheduled=True), [])
            self.assertEqual(worker.run(), [])
            repair_mock.assert_not_called()
        with self.assertRaises(ValueError):
            worker.claim(None, allow_paused=True)
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "preview-1"}):
            preview_denied = self.admin.post(url)
            self.assertEqual(preview_denied.status_code, 409, preview_denied.text)
            self.assertIn("隔离预览副本", preview_denied.json()["detail"])
        with patch.object(worker, "wake_requests") as wake:
            manual_paused = self.admin.post(url)
            self.assertEqual(manual_paused.status_code, 202, manual_paused.text)
            self.assertEqual(manual_paused.json(), {"queued": True})
            wake.assert_called_once_with()
        with patch.object(
            worker, "repair", return_value={"result": "manual", "summary": "stub"}
        ):
            drained = worker.drain_requests()
        self.assertEqual(
            [(item["number"], item["result"]) for item in drained],
            [(number, "manual")],
        )
        # 手动执行后项目仍保持暂停状态，新增待处理问题不会被定时扫描自动领取。
        second = self.submit()
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT enabled FROM projects WHERE id='A'").fetchone()[0],
                0,
            )
        with patch.object(worker, "repair") as repair_mock:
            self.assertEqual(worker.run(scheduled=True), [])
            repair_mock.assert_not_called()

        with db.connect(write=True) as conn:
            repos = json.loads(
                conn.execute("SELECT repos FROM projects WHERE id='A'").fetchone()[0]
            )
            repos[0]["blockers"] = ["依赖无法隔离"]
            conn.execute(
                "UPDATE projects SET enabled=1,repos=? WHERE id='A'",
                (json.dumps(repos),),
            )
        with patch.object(worker, "wake_requests") as wake:
            blocked = self.admin.post(url)
            self.assertEqual(blocked.status_code, 409, blocked.text)
            self.assertIn("依赖无法隔离", blocked.json()["detail"])
            wake.assert_not_called()
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT number,status FROM bugs WHERE project_id='A' AND number=?",
                    (second,),
                ).fetchone()[:],
                (second, "pending"),
            )

    def test_scheduled_worker_drains_a_manual_request_before_its_due_turn(self):
        self.assertEqual(
            self.admin.patch(self.url, json={"interval_minutes": 15}).status_code, 200
        )
        for _ in range(4):
            self.submit()
        with patch.object(worker, "wake_requests") as wake:
            self.assertEqual(self.admin.post("/api/projects/A/run").status_code, 202)
            wake.assert_called_once_with()
        before = self.admin.get(self.url).json()["next_scan_at"]
        seen = []

        def stub(**kwargs):
            seen.append(kwargs["ticket"]["number"])
            return {"result": "manual", "summary": "stub"}

        with patch.object(worker, "repair", side_effect=stub):
            result = worker.run(scheduled=True)
        self.assertEqual(seen, [1, 2, 3])
        self.assertEqual([item["number"] for item in result], seen)
        self.assertEqual(self.admin.get(self.url).json()["next_scan_at"], before)
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM run_requests WHERE project_id='A'"
                ).fetchone()
            )
            self.assertEqual(
                conn.execute(
                    "SELECT number FROM bugs WHERE project_id='A' AND status='pending'"
                ).fetchone()[0],
                4,
            )

    def test_drain_requests_waits_for_the_worker_lock_without_moving_schedule(self):
        self.assertEqual(
            self.admin.patch(self.url, json={"interval_minutes": 15}).status_code, 200
        )
        self.submit()
        before = self.admin.get(self.url).json()["next_scan_at"]
        with db.connect(write=True) as conn:
            self.assertTrue(worker.queue_request(conn, "A"))
        lock = (db.home() / "worker.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        thread = threading.Thread(
            target=lambda: (time.sleep(0.05), fcntl.flock(lock, fcntl.LOCK_UN))
        )
        thread.start()
        try:
            self.assertEqual(worker.drain_requests(wait=False), [])
            with patch.object(
                worker, "repair", return_value={"result": "manual", "summary": "stub"}
            ):
                result = worker.drain_requests()
        finally:
            thread.join()
            lock.close()
        self.assertEqual(
            [(item["number"], item["result"]) for item in result], [(1, "manual")]
        )
        self.assertEqual(self.admin.get(self.url).json()["next_scan_at"], before)
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM run_requests WHERE project_id='A'"
                ).fetchone()
            )

    def test_queued_request_for_a_newly_blocked_project_is_dropped_without_model(self):
        self.submit()
        with db.connect(write=True) as conn:
            self.assertTrue(worker.queue_request(conn, "A"))
            repos = json.loads(
                conn.execute("SELECT repos FROM projects WHERE id='A'").fetchone()[0]
            )
            repos[0]["blockers"] = ["依赖无法隔离"]
            conn.execute(
                "UPDATE projects SET repos=? WHERE id='A'", (json.dumps(repos),)
            )
        with patch.object(worker, "repair") as repair:
            self.assertEqual(worker.drain_requests(), [])
        repair.assert_not_called()
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM run_requests WHERE project_id='A'"
                ).fetchone()
            )
            self.assertEqual(
                conn.execute("SELECT status FROM bugs WHERE project_id='A'").fetchone()[
                    0
                ],
                "pending",
            )

    def test_web_wake_uses_detached_drain_entry_and_cli_drains_without_a_schedule(self):
        with patch.object(worker.subprocess, "Popen") as popen:
            worker.wake_requests()
        self.assertEqual(
            popen.call_args.args[0][1:],
            ["-P", "-m", "bugpilot", "run", "--drain-requests"],
        )
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertTrue((db.home() / "logs/manual-runs.log").is_file())
        with patch.object(worker, "drain_requests", return_value=[]) as drain:
            self.assertEqual(main(["run", "--drain-requests"]), 0)
        drain.assert_called_once_with()

    def test_web_request_wakes_a_real_detached_worker_without_calling_model(self):
        self.submit("修改支付规则")
        launched = []
        wake = worker.wake_requests

        def track():
            process = wake()
            launched.append(process)
            return process

        with patch.object(worker, "wake_requests", track):
            accepted = self.admin.post("/api/projects/A/run")
            self.assertEqual(accepted.status_code, 202, accepted.text)
        deadline = time.monotonic() + 8
        row = None
        while time.monotonic() < deadline:
            with db.connect() as conn:
                row = conn.execute(
                    "SELECT result,error FROM runs WHERE project_id='A' AND number=1"
                ).fetchone()
                pending = conn.execute(
                    "SELECT 1 FROM run_requests WHERE project_id='A'"
                ).fetchone()
            if row and not pending:
                break
            time.sleep(0.05)
        self.assertTrue(launched)
        launched[0].wait(timeout=5)
        log = db.home() / "logs/manual-runs.log"
        detail = log.read_text() if log.is_file() else "未生成手动运行日志"
        self.assertIsNotNone(row, detail)
        self.assertEqual(row["result"], "manual", detail)
        self.assertIn("敏感", row["error"], detail)

    def test_default_model_dynamically_picks_first_ready_provider_without_hardcoding(
        self,
    ):
        (self.agent_dir / "catalogue").write_text(
            "provider         model        context  max-out  thinking  images\n"
            "anthropic        claude-4     200K     64K      yes       yes\n"
            "openai           gpt-5        400K     128K     yes       yes\n"
        )
        pi_stub.not_ready(self.agent_dir, "anthropic")
        pi_stub.forget()
        body = self.admin.get(self.url).json()
        self.assertEqual(body["active"], "pi/openai/gpt-5")
        with db.connect() as conn:
            self.assertEqual(agents.config(conn).active, "pi/openai/gpt-5")
        # When no provider is ready, fall back to the first model listed by Pi.
        (self.agent_dir / "not-ready").write_text("anthropic\nopenai\n")
        pi_stub.forget()
        body = self.admin.get(self.url + "?refresh=1").json()
        self.assertEqual(body["active"], "pi/anthropic/claude-4")
        self.assertEqual(body["description_model"], "")
        self.assertIsNone(self.member.get(self.assist).json())
        # When Pi is missing, config returns "" and resolve() reports a clear Pi error.
        with patch.object(agents, "_program", return_value=None):
            pi_stub.forget()
            with db.connect() as conn:
                self.assertEqual(agents.config(conn).active, "")
            with self.assertRaises(agents.Unavailable) as missing:
                agents.resolve("")
            self.assertIn("Pi", str(missing.exception))

    def test_shared_snapshot_cli_refresh_and_background_warm(self):
        import contextlib
        import io

        # 1. Warm populates both memory and the data-root shared snapshot.
        self.assertTrue(agents.warm())
        cache_file = db.home() / "agents-cache.json"
        self.assertTrue(cache_file.is_file())
        self.assertEqual(cache_file.stat().st_mode & 0o777, 0o600)

        # 2. Simulate a CLI refresh updating the catalogue & readiness in another process.
        (self.agent_dir / "catalogue").write_text(
            pi_stub.CATALOGUE + "cli-added  cli-1  1M  1K  yes  yes\n"
        )
        (self.agent_dir / "not-ready").write_text("other\n")
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            code = main(["agents", "refresh", "--plain"])
        self.assertEqual(code, 0)
        self.assertIn("已刷新", captured.getvalue())
        self.assertIn("服务商 other： 未就绪", captured.getvalue())

        # Simulate a sibling web process (empty memory + empty consumed nonce map)
        # reading the shared snapshot without re-invoking Pi.
        agents._models.clear()
        agents._states.clear()
        agents._snapshot_nonces.clear()
        with patch.object(
            agents, "_pi", side_effect=AssertionError("should use snapshot")
        ):
            body = self.admin.get(self.url).json()
        options = {item["id"]: item for item in body["options"]}
        self.assertIn("pi/cli-added/cli-1", options)
        self.assertFalse(options["pi/other/other-1"]["ready"])

        # 3. Transient Pi failure in warm() returns False and preserves existing memory cache.
        with patch.object(agents, "_program", return_value=None):
            self.assertFalse(agents.warm(force=True))
        self.assertIn("pi/cli-added/cli-1", agents._models[str(self.agent_dir)][1])

        # 4. Background refresher warms on start and stops cleanly.
        called = threading.Event()
        real_warm = agents.warm

        def track_warm(*args, **kwargs):
            called.set()
            return real_warm(*args, **kwargs)

        with patch.object(agents, "warm", side_effect=track_warm):
            stop = agents.start_background_refresh(interval=300.0)
            try:
                self.assertTrue(called.wait(timeout=3.0))
            finally:
                stop()

        # 5. create_app(warm_agents=True) starts background refresh only outside preview mode.
        with patch.object(
            agents, "start_background_refresh", return_value=lambda: None
        ) as starter:
            with TestClient(create_app(warm_agents=True), base_url="http://127.0.0.1"):
                pass
            starter.assert_called_once_with()

        with (
            patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "preview-1"}),
            patch.object(
                agents, "start_background_refresh", return_value=lambda: None
            ) as starter,
        ):
            with TestClient(create_app(warm_agents=True), base_url="http://127.0.0.1"):
                pass
            starter.assert_not_called()

    def test_thinking_levels_downward_mapping_and_timeout_settings(self):
        # 1. Downward-preferring fallback prevents upward escalation to slow `high`.
        self.assertEqual(
            agents.resolve_thinking_level(("off", "low", "high"), "medium"), "low"
        )
        self.assertEqual(
            agents.resolve_thinking_level(("low", "high", "max"), "medium"), "low"
        )
        self.assertEqual(
            agents.resolve_thinking_level(("minimal", "high"), "medium"), "minimal"
        )
        self.assertEqual(
            agents.resolve_thinking_level(("off", "high"), "medium"), "high"
        )
        self.assertEqual(agents.resolve_thinking_level(("off",), "medium"), "off")
        self.assertEqual(
            agents.resolve_thinking_level(("minimal", "low", "medium"), "off"),
            "minimal",
        )

        # 2. API exposes per-model thinking capabilities and persists thinking_level & timeout_minutes.
        initial = self.admin.get(self.url).json()
        self.assertEqual(initial["thinking_level"], "medium")
        self.assertEqual(initial["timeout_minutes"], 15)
        opts = {o["id"]: o for o in initial["options"]}
        self.assertTrue(opts[self.default]["thinking"])
        self.assertIn("medium", opts[self.default]["thinking_levels"])
        self.assertFalse(opts["pi/mock/mock-plain"]["thinking"])
        self.assertEqual(opts["pi/mock/mock-plain"]["thinking_levels"], ["off"])

        for bad in (
            {"thinking_level": "ultra"},
            {"timeout_minutes": 4},
            {"timeout_minutes": 31},
            {"timeout_minutes": True},
        ):
            self.assertEqual(self.admin.patch(self.url, json=bad).status_code, 422)

        updated = self.admin.patch(
            self.url, json={"thinking_level": "low", "timeout_minutes": 12}
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()["thinking_level"], "low")
        self.assertEqual(updated.json()["timeout_minutes"], 12)

        self.submit()
        job = worker.claim()
        self.assertEqual((job["thinking_level"], job["timeout_minutes"]), ("low", 12))
        captured = []

        def stub(**kwargs):
            rt = kwargs["runtime"]
            captured.append((rt.effective_thinking, rt.timeout_minutes))
            return {"result": "manual", "summary": "stub"}

        with patch.object(worker, "repair", side_effect=stub):
            outcome = worker.execute(job)
            worker.finish(job["id"], outcome)
        self.assertEqual(captured, [("low", 12)])


class MultiManagerPiDiscoveryTests(unittest.TestCase):
    def test_program_discovers_pi_under_volta_and_nvm_without_n(self):
        def make_exec(path: Path) -> Path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)
            return path

        # 1. Volta layout: node under ~/.volta/tools/image/node + pi bundle under packages
        volta_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        volta_node = make_exec(volta_home / ".volta/tools/image/node/24.20.1/bin/node")
        volta_cli = (
            volta_home / ".volta/tools/image/packages/@earendil-works/pi-coding-agent/"
            "lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
        )
        volta_cli.parent.mkdir(parents=True, exist_ok=True)
        volta_cli.write_text("// pi\n")
        with (
            patch.object(agents.Path, "home", return_value=volta_home),
            patch.object(agents.shutil, "which", return_value=None),
            patch.object(agents, "_BIN_DIRS", ()),
            patch.object(agents.host, "HOST_TOOL_BINS", ()),
        ):
            self.assertEqual(agents._program(), (volta_node, volta_cli))

        # 2. nvm layout: node + pi symlink under ~/.nvm/versions/node/v24.20.2/bin
        nvm_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        nvm_ver = nvm_home / ".nvm/versions/node/v24.20.2"
        nvm_node = make_exec(nvm_ver / "bin/node")
        nvm_cli = (
            nvm_ver
            / "lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
        )
        nvm_cli.parent.mkdir(parents=True, exist_ok=True)
        nvm_cli.write_text("// pi\n")
        (nvm_ver / "bin/pi").symlink_to(nvm_cli)
        with (
            patch.object(agents.Path, "home", return_value=nvm_home),
            patch.object(agents.shutil, "which", return_value=None),
            patch.object(agents, "_BIN_DIRS", ()),
            patch.object(agents.host, "HOST_TOOL_BINS", ()),
        ):
            self.assertEqual(agents._program(), (nvm_node, nvm_cli))

        # 3. pnpm global wrapper + mise Node install (wrapper script in ~/Library/pnpm/pi, real cli.js under global store)
        pnpm_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        mise_node = make_exec(
            pnpm_home / ".local/share/mise/installs/node/24.20.3/bin/node"
        )
        make_exec(pnpm_home / "Library/pnpm/pi")
        pnpm_cli = (
            pnpm_home
            / "Library/pnpm/global/5/.pnpm/@earendil-works+pi-coding-agent@1.11.0"
            / "node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
        )
        pnpm_cli.parent.mkdir(parents=True, exist_ok=True)
        pnpm_cli.write_text("// pi via pnpm\n")
        pnpm_link_parent = (
            pnpm_home / "Library/pnpm/global/5/node_modules/@earendil-works"
        )
        pnpm_link_parent.mkdir(parents=True, exist_ok=True)
        (pnpm_link_parent / "pi-coding-agent").symlink_to(pnpm_cli.parents[2])
        with (
            patch.object(agents.Path, "home", return_value=pnpm_home),
            patch.object(agents.shutil, "which", return_value=None),
            patch.object(agents, "_BIN_DIRS", ()),
            patch.object(agents.host, "HOST_TOOL_BINS", ()),
        ):
            self.assertEqual(agents._program(), (mise_node, pnpm_cli))

        # 4. asdf shim script + asdf nodejs global package
        asdf_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        asdf_ver = asdf_home / ".asdf/installs/nodejs/24.20.4"
        asdf_node = make_exec(asdf_ver / "bin/node")
        make_exec(asdf_home / ".asdf/shims/pi")
        asdf_cli = (
            asdf_ver
            / ".npm/lib/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js"
        )
        asdf_cli.parent.mkdir(parents=True, exist_ok=True)
        asdf_cli.write_text("// pi via asdf\n")
        with (
            patch.object(agents.Path, "home", return_value=asdf_home),
            patch.object(agents.shutil, "which", return_value=None),
            patch.object(agents, "_BIN_DIRS", ()),
            patch.object(agents.host, "HOST_TOOL_BINS", ()),
        ):
            self.assertEqual(agents._program(), (asdf_node, asdf_cli))


if __name__ == "__main__":
    unittest.main()
