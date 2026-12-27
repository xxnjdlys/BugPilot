import json
import os
import tempfile
import time
import unittest
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import agents, db, schedule
from bugpilot.api import create_app


def utc(hour, minute=0, second=0):
    return datetime(2026, 12, 17, hour, minute, second, tzinfo=UTC)


def iso(value):
    return value.astimezone(UTC).isoformat()


@contextmanager
def local_timezone(name):
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()


class Clock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class ScanScheduleApiTest(unittest.TestCase):
    url = "/api/scan-schedule"

    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"BUGPILOT_HOME": str(root / "data")}))
        self.enterContext(local_timezone("UTC"))
        self.clock = Clock(utc(10, 7, 20))
        self.enterContext(patch.object(schedule, "_now", self.clock))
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

    def client(self):
        return self.enterContext(TestClient(self.app, base_url="http://127.0.0.1"))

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

    def settings_snapshot(self):
        with db.connect() as conn:
            return conn.execute(
                "SELECT key,value FROM settings ORDER BY key"
            ).fetchall()

    def test_members_and_admins_read_only_next_scan_at_without_pi_or_writes(self):
        anonymous = self.client()
        self.assertEqual(anonymous.get(self.url).status_code, 401)
        before = [tuple(row) for row in self.settings_snapshot()]
        with (
            patch.object(agents, "_program", side_effect=AssertionError("启动 Pi")),
            patch.object(agents, "catalog", side_effect=AssertionError("刷新模型目录")),
            patch.object(
                agents, "readiness", side_effect=AssertionError("检查模型就绪")
            ),
        ):
            for client in (self.member, self.admin):
                response = client.get(self.url)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(
                    response.json(),
                    {
                        "next_scan_at": iso(utc(10, 30)),
                        "server_time": iso(utc(10, 7, 20)),
                        "running": False,
                    },
                )
        self.assertEqual([tuple(row) for row in self.settings_snapshot()], before)
        with db.connect() as conn:
            self.assertEqual(db.setting(conn, schedule.KEY), "")

    def test_saved_interval_and_stored_due_time_are_returned(self):
        with db.connect(write=True) as conn:
            db.save_setting(
                conn,
                "agents",
                json.dumps(
                    {
                        "active": "pi/mock/mock-1",
                        "favorites": [],
                        "interval_minutes": 15,
                    }
                ),
            )
            schedule.reset(conn, 15)
        with (
            patch.object(agents, "_program", side_effect=AssertionError("启动 Pi")),
            patch.object(agents, "catalog", side_effect=AssertionError("刷新模型目录")),
        ):
            first = self.member.get(self.url)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(
            first.json(),
            {
                "next_scan_at": iso(utc(10, 22)),
                "server_time": iso(utc(10, 7, 20)),
                "running": False,
            },
        )
        self.clock.value = utc(10, 19)
        second = self.admin.get(self.url)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(
            second.json(),
            {
                "next_scan_at": iso(utc(10, 22)),
                "server_time": iso(utc(10, 19)),
                "running": False,
            },
        )

    def test_invalid_saved_interval_falls_back_to_default_30(self):
        with db.connect(write=True) as conn:
            db.save_setting(
                conn,
                "agents",
                json.dumps(
                    {
                        "active": "pi/mock/mock-1",
                        "favorites": [],
                        "interval_minutes": 0,
                    }
                ),
            )
        response = self.member.get(self.url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "next_scan_at": iso(utc(10, 30)),
                "server_time": iso(utc(10, 7, 20)),
                "running": False,
            },
        )

    def test_running_reflects_active_worker_run(self):
        created = self.member.post("/api/projects/A/bugs", json={"description": "bug"})
        self.assertEqual(created.status_code, 200, created.text)
        number = created.json()["number"]
        with db.connect(write=True) as conn:
            rid = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('A',?,'agent','running',?,?,'bugpilot/bug-A-1')",
                (number, db.now(), int(time.time())),
            ).lastrowid
        active = self.member.get(self.url)
        self.assertEqual(active.status_code, 200, active.text)
        self.assertTrue(active.json()["running"])
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='modified' WHERE id=?", (rid,))
        idle = self.member.get(self.url)
        self.assertEqual(idle.status_code, 200, idle.text)
        self.assertFalse(idle.json()["running"])

    def test_preview_copies_reject_the_read(self):
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "preview-token"}):
            for client in (self.member, self.admin):
                response = client.get(self.url)
                self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.member.get(self.url).status_code, 200)

    def test_openapi_schema_includes_schedule_fields(self):
        schema = self.app.openapi()["paths"][self.url]["get"]["responses"]["200"][
            "content"
        ]["application/json"]["schema"]
        if "$ref" in schema:
            name = schema["$ref"].rsplit("/", 1)[-1]
            schema = self.app.openapi()["components"]["schemas"][name]
        self.assertEqual(schema["type"], "object")
        self.assertEqual(
            set(schema["properties"]), {"next_scan_at", "server_time", "running"}
        )
        self.assertEqual(schema["properties"]["next_scan_at"]["type"], "string")
        self.assertEqual(schema["properties"]["server_time"]["type"], "string")
        self.assertEqual(schema["properties"]["running"]["type"], "boolean")


if __name__ == "__main__":
    unittest.main()
