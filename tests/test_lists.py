import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db
from bugpilot.api import create_app
from bugpilot.models import Cloudflare


class ListTest(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                BUGPILOT_HOME=str(base / "home"),
                BUGPILOT_PREVIEWS=str(base / "previews"),
                BUGPILOT_CACHE=str(base / "cache"),
                BUGPILOT_WORKTREES=str(base / "worktrees"),
            )
        )
        app = create_app()
        self.admin = self.enterContext(TestClient(app, base_url="http://127.0.0.1"))
        self.member = self.enterContext(TestClient(app, base_url="http://127.0.0.1"))
        self.code = db.admin_code()
        self.admin_id = self.login(self.admin, self.code)
        with db.connect(write=True) as conn:
            conn.executemany(
                "INSERT INTO projects(id,name,root,access,repos) VALUES(?,?,?,?, '[]')",
                [("A", "客户端", "/test/A", "both"), ("B", "服务端", "/test/B", "lan")],
            )
        self.member_code = self.admin.post(
            "/api/projects/A/members", json={"name": "甲"}
        ).json()["code"]
        self.uid = self.login(self.member, self.member_code)
        with db.connect(write=True) as conn:
            conn.executemany(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,version,device,steps,expected,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,'编辑','v1','','','','pending',?,?)",
                [
                    (p, n, uid, name, text, priority, "2026-01-01", stamp)
                    for p, n, uid, name, text, priority, stamp in (
                        ("B", 2, self.admin_id, "乙", "仅内网", 0, "2026-01-02"),
                        ("A", 2, self.uid, "甲", "ÄB%_C", 0, "2026-01-02"),
                        ("A", 1, self.uid, "旧名", "历史问题", 2, "2026-01-01"),
                        ("B", 1, self.admin_id, "乙", "同号", 3, "2026-01-01"),
                    )
                ],
            )
            conn.execute(
                "UPDATE bugs SET status='closed' WHERE project_id='A' AND number=1"
            )
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES(?,1,'repair',?,'2026-01-01',0,'test')",
                [
                    ("B", "running"),
                    ("A", "completed"),
                    ("B", "completed"),
                    ("A", "completed"),
                ],
            )

    def login(self, client, code):
        res = client.post("/api/login", json={"code": code})
        self.assertEqual(res.status_code, 200)
        return res.json()["id"]

    def page(self, client, path="/api/bugs", **query):
        res = client.get(path, params=query)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def mcp(self, code, **params):
        response = self.admin.post(
            "/api/mcp",
            headers={"Authorization": f"Bearer {code}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "bugpilot_list_bugs", "arguments": params},
            },
        )
        self.assertEqual(response.status_code, 200)
        result = response.json()["result"]
        self.assertFalse(result["isError"])
        return json.loads(result["content"][0]["text"])

    def test_cursor_breaks_ties_and_keeps_totals_and_legacy_shape(self):
        cursor = ""
        seen = []
        for _ in range(4):
            page = self.page(self.admin, limit=1, cursor=cursor)
            self.assertEqual((page["total"], page["available"]), (4, 4))
            self.assertEqual(
                page["reporters"], {str(self.uid): "甲", str(self.admin_id): "乙"}
            )
            self.assertEqual(len(page["bugs"]), 1)
            seen.extend(page["bugs"])
            cursor = page["next_cursor"]
        self.assertEqual(cursor, "")
        self.assertEqual(
            [(b["project_id"], b["number"]) for b in seen],
            [("A", 2), ("B", 2), ("A", 1), ("B", 1)],
        )
        self.assertEqual(self.page(self.member, "/api/projects/A/bugs"), seen[::2])
        self.assertEqual(self.page(self.admin, project_id="B")["bugs"], seen[1::2])
        self.assertEqual(self.page(self.admin, limit=4)["next_cursor"], "")

    def test_merge_hint_uses_latest_merge_per_visible_closed_bug(self):
        self.assertNotIn(
            "merge_hint", self.page(self.admin, status="closed")["bugs"][0]
        )
        with db.connect(write=True) as conn:
            conn.execute("UPDATE bugs SET status='closed' WHERE project_id='B'")
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES(?,?,?,?,'2026-01-02',0,'test')",
                [
                    ("A", 1, "merge", "merged"),
                    ("A", 1, "merge", "manual"),
                    ("A", 1, "repair", "completed"),
                    ("A", 2, "merge", "manual"),
                    ("B", 1, "merge", "waiting"),
                    ("B", 2, "merge", "manual"),
                    ("B", 2, "merge", "merged"),
                ],
            )
        page = self.page(self.admin)
        self.assertEqual(
            [(b["project_id"], b["number"], b.get("merge_hint")) for b in page["bugs"]],
            [("A", 2, None), ("B", 2, None), ("A", 1, "manual"), ("B", 1, "waiting")],
        )
        self.assertEqual(self.page(self.member)["bugs"], page["bugs"][::2])
        self.assertEqual(
            self.page(self.admin, project_id="B", q="#1")["bugs"], [page["bugs"][3]]
        )

    def test_merge_hint_refreshes_without_falling_back_to_older_failure(self):
        with db.connect(write=True) as conn:
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES('A',1,'merge',?,'2026-01-02',0,'test')",
                [("manual",), ("queued",)],
            )
        for result, hint in (
            ("queued", None),
            ("running", None),
            ("waiting", "waiting"),
            ("merged", None),
            ("manual", "manual"),
        ):
            with self.subTest(result=result):
                with db.connect(write=True) as conn:
                    conn.execute(
                        "UPDATE runs SET result=? WHERE id=(SELECT max(id) FROM runs)",
                        (result,),
                    )
                page = self.page(self.member, project_id="A", status="closed")
                self.assertEqual((page["total"], page["available"]), (1, 2))
                self.assertEqual(page["bugs"][0].get("merge_hint"), hint)

    def test_preview_hint_tracks_latest_current_round_runs_per_channel(self):
        with db.connect(write=True) as conn:
            conn.execute("UPDATE bugs SET status='modified' WHERE number=2")
            conn.execute(
                "UPDATE bugs SET status='modified' WHERE project_id='B' AND number=1"
            )
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES(?,?,'finished','modified','2026-01-02',0,'bugpilot/bug-1-1')",
                [("A", 2), ("B", 2), ("B", 1), ("A", 1)],
            )
        # 尚未触发预览运行的已修改问题不返回 preview_hint
        self.assertNotIn(
            "preview_hint",
            self.page(self.admin, project_id="A", status="modified")["bugs"][0],
        )
        with db.connect(write=True) as conn:
            # A#2: 微信预览失败；A#1 已关闭，即使有失败预览也不应返回
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES(?,?,?,?, '2026-01-02',0,'bugpilot/bug-1-1')",
                [
                    ("A", 2, "wechat", "failed"),
                    ("A", 1, "wechat", "failed"),
                    # B#2: Android 失败 + iOS 构建中 → 失败优先
                    ("B", 2, "build", "failed"),
                    ("B", 2, "build", "building"),
                    # B#1: 隔离/静态预览启动中 + 微信排队中 → 进行中优先于排队
                    ("B", 1, "preview", "starting"),
                    ("B", 1, "wechat", "queued"),
                ],
            )
            b2_builds = [
                row["id"]
                for row in conn.execute(
                    "SELECT id FROM runs WHERE project_id='B' AND number=2 AND stage='build' ORDER BY id"
                )
            ]
            conn.executemany(
                "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,?,'auto')",
                [(b2_builds[0], "android"), (b2_builds[1], "ios")],
            )
        page = self.page(self.admin)
        self.assertEqual(
            [
                (b["project_id"], b["number"], b.get("preview_hint"))
                for b in page["bugs"]
            ],
            [
                ("A", 2, {"state": "failed", "channel": "wechat", "count": 1}),
                ("B", 2, {"state": "failed", "channel": "android", "count": 1}),
                ("A", 1, None),
                ("B", 1, {"state": "starting", "channel": "preview", "count": 1}),
            ],
        )
        # 成员只看到项目 A 的结果
        self.assertEqual(self.page(self.member)["bugs"], page["bugs"][::2])
        # B#2 的 iOS 也失败后，聚合为多端失败
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='failed' WHERE id=?", (b2_builds[1],))
        b2 = self.page(self.admin, project_id="B", q="#2")["bugs"][0]
        self.assertEqual(
            b2.get("preview_hint"),
            {"state": "failed", "channel": "multi", "count": 2},
        )

    def test_preview_hint_ignores_previous_repair_round_and_superseded_failure(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='modified' WHERE project_id='A' AND number=2"
            )
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES('A',2,?,?,'2026-01-02',0,'bugpilot/bug-2-1')",
                [("finished", "modified"), ("wechat", "failed"), ("wechat", "queued")],
            )
        for result, expected in (
            ("queued", {"state": "queued", "channel": "wechat", "count": 1}),
            ("building", {"state": "building", "channel": "wechat", "count": 1}),
            ("uploading", {"state": "uploading", "channel": "wechat", "count": 1}),
            ("stopped", None),
            ("ready", None),
            ("failed", {"state": "failed", "channel": "wechat", "count": 1}),
        ):
            with self.subTest(result=result):
                with db.connect(write=True) as conn:
                    conn.execute(
                        "UPDATE runs SET result=? WHERE id=(SELECT max(id) FROM runs)",
                        (result,),
                    )
                bug = self.page(self.member, project_id="A", status="modified")["bugs"][
                    0
                ]
                self.assertEqual(bug.get("preview_hint"), expected)
        # 新一轮修复产出提交后，上一轮的微信失败不应再污染当前已修改状态
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch)"
                " VALUES('A',2,'finished','modified','2026-01-03',0,'bugpilot/bug-2-2')"
            )
        bug = self.page(self.member, project_id="A", status="modified")["bugs"][0]
        self.assertNotIn("preview_hint", bug)

    def test_manual_merge_check_only_reads_visible_page_once_per_project(self):
        first, second = "a" * 40, "b" * 40
        with db.connect(write=True) as conn:
            conn.execute("UPDATE bugs SET status='closed'")
            conn.execute(
                "UPDATE projects SET repos=?",
                (json.dumps([{"name": "client", "branch": "main", "path": "/test"}]),),
            )
            conn.executemany(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES(?,?,'finished','modified','2026-01-01',0,'fix',?)",
                [
                    ("A", 1, json.dumps([first])),
                    ("A", 2, json.dumps([second])),
                    ("B", 1, json.dumps(["c" * 40])),
                ],
            )
        with (
            patch("bugpilot.preview.repository_identity", return_value="repo"),
            patch("bugpilot.previews.shared.project_head") as head,
            patch("bugpilot.mergeback.merged_fixes", return_value={first}) as merged,
        ):
            self.page(self.member, status="closed", limit=1)
            merged.assert_called_once_with(head.return_value, {second})
            merged.reset_mock()
            items = self.page(self.member, status="closed")["bugs"]
            merged.assert_called_once_with(head.return_value, {first, second})
            self.assertEqual(
                [b.get("merge_hint") for b in items], [None, "manually_merged"]
            )

    def test_search_and_filters_apply_before_paging(self):
        for q in ("  äB%_C ", "%", "_", "#2 äb", "甲 编辑", "编辑 v1 客户端"):
            with self.subTest(q=q):
                page = self.page(
                    self.admin,
                    limit=1,
                    status="open",
                    q=q,
                    priority=0,
                    reporter_id=self.uid,
                )
                self.assertEqual((page["total"], page["available"]), (1, 4))
                self.assertEqual(page["bugs"][0]["description"], "ÄB%_C")
                self.assertEqual(page["next_cursor"], "")
        self.assertEqual(self.page(self.admin, q="客户端")["total"], 2)
        self.assertEqual(self.page(self.admin, q="客户端", project_id="A")["total"], 0)
        self.assertEqual(self.page(self.admin, status="closed")["total"], 1)
        self.assertEqual(self.page(self.admin, q="' OR 1=1 --")["total"], 0)
        self.assertEqual(self.page(self.member, q="仅内网")["total"], 0)

    def test_member_revocation_between_pages_and_bearer_scope(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO members(project_id,user_id) VALUES('B',?)", (self.uid,)
            )
        first = self.page(self.member, limit=1)
        self.assertEqual(first["total"], 4)
        with db.connect(write=True) as conn:
            conn.execute(
                "DELETE FROM members WHERE project_id='B' AND user_id=?", (self.uid,)
            )
        cursor = first["next_cursor"]
        page = self.page(self.member, cursor=cursor)
        self.assertEqual((page["total"], page["available"]), (2, 2))
        self.assertEqual(page["reporters"], {str(self.uid): "甲"})
        self.assertEqual(
            [(b["project_id"], b["number"]) for b in page["bugs"]], [("A", 1)]
        )
        for path in ("/api/bugs", "/api/runs/page"):
            self.assertEqual(
                self.member.get(path, params={"project_id": "B"}).status_code, 404
            )
        self.assertEqual(
            self.mcp(self.member_code, cursor=cursor),
            {"total": 2, "bugs": page["bugs"]},
        )

    def test_mcp_complete_pages_and_open_status(self):
        args = dict(limit=2, status="open")
        first = self.mcp(self.code, **args)
        self.assertEqual(set(first), {"bugs", "total", "next_cursor"})
        self.assertEqual(first["total"], 3)
        last = self.mcp(self.code, **args, cursor=first["next_cursor"])
        self.assertEqual(set(last), {"bugs", "total"})
        self.assertEqual(last["total"], 3)
        self.assertEqual(
            first["bugs"] + last["bugs"], self.page(self.admin, status="open")["bugs"]
        )

    def test_run_hint_only_checks_visible_latest_merge_of_a_closed_issue(self):
        fix = "a" * 40
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET repos=?",
                (json.dumps([{"name": "client", "branch": "main", "path": "/test"}]),),
            )
            conn.execute("UPDATE bugs SET status='closed' WHERE project_id='B'")
            for pid, number in (("A", 1), ("A", 2), ("B", 1)):
                for stage, result in (
                    ("finished", "modified"),
                    ("merge", "manual"),
                    ("merge", "manual"),
                ):
                    conn.execute(
                        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits)"
                        " VALUES(?,?,?,?,'2026-01-01',0,'fix',?)",
                        (pid, number, stage, result, json.dumps([fix])),
                    )
        with (
            patch("bugpilot.preview.repository_identity", return_value="repo"),
            patch("bugpilot.previews.shared.project_head") as head,
            patch("bugpilot.mergeback.merged_fixes", return_value={fix}) as merged,
        ):
            # Only the open issue is visible here. The extra row is for pagination.
            first = self.page(self.member, "/api/runs/page", limit=3)
            self.assertTrue(all("merge_hint" not in r for r in first["runs"]))
            merged.assert_not_called()
            second = self.page(
                self.member, "/api/runs/page", limit=1, before=first["next_before"]
            )
            self.assertEqual(second["runs"][0]["merge_hint"], "manually_merged")
            merged.assert_called_once_with(head.return_value, {fix})
            merged.reset_mock()
            older = self.page(
                self.member, "/api/runs/page", before=second["next_before"]
            )
            self.assertTrue(all("merge_hint" not in r for r in older["runs"]))
            self.assertTrue(
                all("merge_hint" not in r for r in self.page(self.member, "/api/runs"))
            )
            merged.assert_not_called()
            current = self.page(self.member, "/api/runs/page")["runs"]
            self.assertEqual([r for r in current if "merge_hint" in r], second["runs"])
            merged.assert_called_once_with(head.return_value, {fix})

    def test_run_order_counts_scope_and_old_history(self):
        first = self.page(self.admin, "/api/runs/page", limit=2)
        self.assertEqual(first["next_before"], 3)
        self.assertEqual((first["total"], first["running_count"]), (4, 1))
        last = self.page(
            self.admin, "/api/runs/page", before=first["next_before"], limit=2
        )
        self.assertIsNone(last["next_before"])
        old = self.page(self.admin, "/api/runs")
        self.assertEqual(first["runs"] + last["runs"], old)
        self.assertEqual([r["id"] for r in old], [4, 3, 2, 1])
        member = self.page(self.member, "/api/runs/page")
        self.assertEqual((member["total"], member["running_count"]), (2, 0))
        self.assertEqual(member["runs"], old[::2])
        self.assertEqual(member["runs"], self.page(self.member, "/api/runs"))
        self.assertEqual(
            member, self.page(self.admin, "/api/runs/page", project_id="A")
        )

    def test_external_admin_never_sees_lan_only_rows_or_metadata(self):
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
        outside = self.enterContext(
            TestClient(
                create_app("external"),
                base_url="https://bugs.company.example",
                headers={"cf-access-jwt-assertion": "stub"},
            )
        )
        with patch("bugpilot.security.access_email", return_value="admin@example.org"):
            self.login(outside, self.code)
            self.assertEqual(self.page(outside), self.page(self.member))
            self.assertEqual(
                self.page(outside, "/api/runs/page"),
                self.page(self.member, "/api/runs/page"),
            )
            for path in ("/api/bugs", "/api/runs/page"):
                self.assertEqual(
                    outside.get(path, params={"project_id": "B"}).status_code, 404
                )
            with db.connect(write=True) as conn:
                conn.execute("UPDATE projects SET access='lan'")
            self.assertEqual(
                self.page(outside),
                {
                    "bugs": [],
                    "available": 0,
                    "total": 0,
                    "reporters": {},
                    "next_cursor": "",
                },
            )
            self.assertEqual(self.page(outside, "/api/runs"), [])

    def test_invalid_cursors_limits_and_filters_fail_closed(self):
        bad = base64.urlsafe_b64encode(json.dumps(["x", 2**64, "A"]).encode()).decode()
        valid_cursor = self.page(self.admin, limit=1)["next_cursor"]
        for params in (
            {"cursor": "!"},
            {"cursor": bad},
            {"cursor": "a" * 513},
            {"cursor": valid_cursor, "page": 2},
            {"limit": 0},
            {"limit": 101},
            {"page": 0},
            {"page": -1},
            {"page": 10001},
            {"status": "other"},
            {"priority": 4},
            {"reporter_id": 2**64},
        ):
            with self.subTest(params=params):
                self.assertEqual(
                    self.admin.get("/api/bugs", params=params).status_code, 422
                )
        for params in ({"limit": 101}, {"before": 0}, {"before": 2**64}):
            self.assertEqual(
                self.admin.get("/api/runs/page", params=params).status_code, 422
            )

    def test_default_ten_per_page_and_numbered_pages_with_size_options(self):
        with db.connect(write=True) as conn:
            conn.executemany(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,version,device,steps,expected,status,created_at,updated_at)"
                " VALUES(?,?,?,?,?,2,'列表','v1','','','','pending','2026-01-01',?)",
                [
                    (
                        "A" if index % 2 == 0 else "B",
                        10 + index,
                        self.uid if index % 2 == 0 else self.admin_id,
                        "甲" if index % 2 == 0 else "乙",
                        f"分页条目 {index}",
                        f"2026-01-{(index % 20) + 3:02d}",
                    )
                    for index in range(55)
                ],
            )
        # 默认不传 limit 时每页返回 10 条（共 4 + 55 = 59 条）
        first = self.page(self.admin)
        self.assertEqual((first["total"], first["available"]), (59, 59))
        self.assertEqual(len(first["bugs"]), 10)
        self.assertTrue(first["next_cursor"])

        all_items = self.page(self.admin, limit=100)["bugs"]
        self.assertEqual(len(all_items), 59)

        # 按 page=1..6（默认每页 10 条）遍历结果与全量排序一致、不重不漏
        by_ten = []
        for page_no in range(1, 7):
            current = self.page(self.admin, page=page_no)
            self.assertEqual((current["total"], current["available"]), (59, 59))
            expected_len = 9 if page_no == 6 else 10
            self.assertEqual(len(current["bugs"]), expected_len)
            self.assertEqual(bool(current["next_cursor"]), page_no < 6)
            by_ten.extend(current["bugs"])
        self.assertEqual(
            [(b["project_id"], b["number"]) for b in by_ten],
            [(b["project_id"], b["number"]) for b in all_items],
        )

        # 50 条/页与越界页码
        fifty_p1 = self.page(self.admin, limit=50, page=1)
        fifty_p2 = self.page(self.admin, limit=50, page=2)
        fifty_p3 = self.page(self.admin, limit=50, page=3)
        self.assertEqual(len(fifty_p1["bugs"]), 50)
        self.assertTrue(fifty_p1["next_cursor"])
        self.assertEqual(len(fifty_p2["bugs"]), 9)
        self.assertEqual(fifty_p2["next_cursor"], "")
        self.assertEqual(fifty_p3["bugs"], [])
        self.assertEqual(fifty_p3["total"], 59)

        # 成员只看项目 A（2 + 28 = 30 条，恰好 3 页）
        member_pages = [
            self.page(self.member, page=page_no)["bugs"] for page_no in (1, 2, 3)
        ]
        self.assertEqual([len(chunk) for chunk in member_pages], [10, 10, 10])
        self.assertEqual(self.page(self.member, page=3)["next_cursor"], "")
        self.assertTrue(
            all(item["project_id"] == "A" for chunk in member_pages for item in chunk)
        )

    def test_numbered_page_query_plan_uses_indexes(self):
        with db.connect() as conn:
            single_plan = [
                row["detail"]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT b.* FROM bugs b "
                    "WHERE project_id IN (?) "
                    "ORDER BY b.updated_at DESC, b.number DESC, b.project_id LIMIT ? OFFSET ?",
                    ("A", 11, 20),
                )
            ]
            multi_plan = [
                row["detail"]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT b.* FROM bugs b "
                    "WHERE project_id IN (?,?) "
                    "ORDER BY b.updated_at DESC, b.number DESC, b.project_id LIMIT ? OFFSET ?",
                    ("A", "B", 11, 20),
                )
            ]
        self.assertTrue(
            any("USING INDEX project_bugs" in step for step in single_plan),
            single_plan,
        )
        self.assertFalse(
            any("TEMP B-TREE" in step for step in single_plan),
            single_plan,
        )
        self.assertTrue(
            any("SEARCH b USING INDEX" in step for step in multi_plan),
            multi_plan,
        )


def benchmark():
    """Compare legacy and paged first loads on the same rows, outside unittest."""
    import statistics
    import time
    from concurrent.futures import ThreadPoolExecutor

    for count, each in ((2, 10), (20, 500)):
        with (
            tempfile.TemporaryDirectory() as base,
            patch.dict(
                os.environ,
                {
                    f"BUGPILOT_{key}": str(Path(base) / key.lower())
                    for key in ("HOME", "PREVIEWS", "CACHE", "WORKTREES")
                },
            ),
            TestClient(create_app(), base_url="http://127.0.0.1") as client,
            ThreadPoolExecutor(max_workers=6) as pool,
        ):
            login = client.post("/api/login", json={"code": db.admin_code()})
            login.raise_for_status()
            uid = login.json()["id"]
            ids = [f"P{i:04}" for i in range(1, count + 1)]
            with db.connect(write=True) as conn:
                conn.executemany(
                    "INSERT INTO projects(id,name,root,access,repos) VALUES(?,?,?,'lan','[]')",
                    [(p, p, f"/test/{p}") for p in ids],
                )
                conn.executemany(
                    "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                    "module,device,version,steps,expected,created_at,updated_at) VALUES(?,?,?,"
                    "'测试员','页面加载失败',2,'列表','PC','1.0','打开列表','加载完成',"
                    "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                    ((p, i, uid) for p in ids for i in range(1, each + 1)),
                )
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                    "SELECT project_id,number,'repair','completed',created_at,0,'main' FROM bugs"
                )
            for label, urls in (
                ("问题全量", [f"/api/projects/{p}/bugs" for p in ids]),
                ("问题首页", ["/api/bugs"]),
                ("运行全量", ["/api/runs"]),
                ("运行首页", ["/api/runs/page"]),
                ("工作台", ["/api/runs/page?limit=4"]),
            ):
                times = []
                for _ in range(8):
                    start = time.perf_counter()
                    results = list(pool.map(client.get, urls))
                    times.append((time.perf_counter() - start) * 1000)
                    for response in results:
                        response.raise_for_status()
                size = sum(len(response.content) for response in results)
                print(
                    f"{count} × {each} {label} {len(urls)} 请求 {size} B {statistics.median(times[1:]):.2f} ms"
                )
