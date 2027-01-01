import base64
import io
import json
import os
from pathlib import Path
import runpy
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from PIL import Image

from bugpilot import db, mcp_server
from bugpilot.api import create_app
from bugpilot.models import Cloudflare


def _png_bytes(color: str = "navy") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 16), color).save(buf, format="PNG")
    return buf.getvalue()


class McpServerTests(unittest.TestCase):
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
        self.client = self.enterContext(
            TestClient(self.app, base_url="http://127.0.0.1")
        )
        self.admin_code = db.admin_code()
        with db.connect(write=True) as conn:
            for pid, auto_merge in (("P0001", 1), ("P0002", 0)):
                path = self.root.resolve() / pid
                (path / ".git").mkdir(parents=True)
                repo = {
                    "path": str(path),
                    "name": pid.lower(),
                    "branch": "main",
                    "stack": "Python",
                    "checks": [],
                    "blockers": [],
                    "guides": [],
                    "managers": [],
                    "verify": "agent",
                }
                conn.execute(
                    "INSERT INTO projects(id,name,access,root,repos,auto_merge) VALUES(?,?,'lan',?,?,?)",
                    (pid, f"项目-{pid}", repo["path"], json.dumps([repo]), auto_merge),
                )
        login_res = self.client.post("/api/login", json={"code": self.admin_code})
        self.assertEqual(login_res.status_code, 200)
        inv = self.client.post(
            "/api/projects/P0001/members",
            json={"name": "林岚", "email": "linlan@example.org"},
        )
        self.assertEqual(inv.status_code, 200)
        self.member_code = inv.json()["code"]

    def rpc(
        self, code: str | None, method: str, params=None, *, req_id=1, headers=None
    ):
        req_headers = dict(headers or {})
        if code is not None:
            req_headers["Authorization"] = f"Bearer {code}"
        body: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if req_id is not None:
            body["id"] = req_id
        return self.client.post("/api/mcp", json=body, headers=req_headers)

    def call_tool(self, code: str, name: str, arguments: dict | None = None):
        resp = self.rpc(
            code,
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertIn("result", payload, payload)
        result = payload["result"]
        text = result["content"][0]["text"]
        parsed = None
        if not result.get("isError"):
            parsed = json.loads(text)
        return result, text, parsed

    def test_mcp_requires_bearer_rejects_cookie_only_and_cross_origin(self):
        # self.client already holds an active admin session cookie from setUp!
        no_bearer = self.rpc(None, "ping")
        self.assertEqual(no_bearer.status_code, 401)

        bad_bearer = self.rpc("wrong-invite-code", "ping")
        self.assertEqual(bad_bearer.status_code, 401)

        cross_origin = self.rpc(
            self.admin_code,
            "ping",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(cross_origin.status_code, 403)

        self.assertEqual(self.client.get("/api/mcp").status_code, 405)
        self.assertEqual(self.client.delete("/api/mcp").status_code, 405)

    def test_authentication_precedes_rpc_and_tool_validation(self):
        for params, req_id in (
            ({"name": "missing"}, 1),
            ({"name": "bugpilot_get_bug", "arguments": {}}, 2),
            ({"name": "bugpilot_list_projects"}, None),
            ([], 3),
        ):
            with self.subTest(params=params):
                response = self.rpc(None, "tools/call", params, req_id=req_id)
                self.assertEqual(response.status_code, 401)
        invalid = self.client.post("/api/mcp", content=b"{")
        self.assertEqual(invalid.status_code, 401)
        unknown = self.rpc(self.admin_code, "tools/call", {"name": "missing"})
        self.assertEqual(unknown.json()["error"]["code"], -32602)

    def test_initialize_notifications_and_flat_tool_catalog(self):
        init_res = self.rpc(
            self.admin_code,
            "initialize",
            {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test"}},
        )
        self.assertEqual(init_res.status_code, 200)
        info = init_res.json()["result"]
        self.assertEqual(info["protocolVersion"], "2025-03-26")
        self.assertEqual(info["serverInfo"]["name"], "bugpilot")

        fallback = self.rpc(
            self.admin_code,
            "initialize",
            {"protocolVersion": "1999-01-01"},
        )
        self.assertEqual(fallback.json()["result"]["protocolVersion"], "2025-03-26")

        notif = self.rpc(self.admin_code, "notifications/initialized", req_id=None)
        self.assertEqual(notif.status_code, 202)
        self.assertEqual(notif.content, b"")

        tools_res = self.rpc(self.admin_code, "tools/list")
        self.assertEqual(tools_res.status_code, 200)
        tools = tools_res.json()["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), 11)
        self.assertIn("bugpilot_submit_bug", names)
        self.assertIn("bugpilot_transition_bug", names)
        transition = tools[names.index("bugpilot_transition_bug")]["inputSchema"]
        self.assertNotIn("resolve_conflict", transition["properties"]["action"]["enum"])
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertNotIn("$defs", tool["inputSchema"])

    def test_member_visibility_isolation_and_code_rotation_revocation(self):
        res, _, data = self.call_tool(self.member_code, "bugpilot_list_projects")
        self.assertFalse(res["isError"])
        self.assertEqual([p["id"] for p in data["projects"]], ["P0001"])

        forbidden, err_text, _ = self.call_tool(
            self.member_code, "bugpilot_list_bugs", {"project_id": "P0002"}
        )
        self.assertTrue(forbidden["isError"])
        self.assertIn("404", err_text)

        admin_only, run_err, _ = self.call_tool(
            self.member_code, "bugpilot_trigger_run", {"project_id": "P0001"}
        )
        self.assertTrue(admin_only["isError"])
        self.assertIn("403", run_err)

        for name, args in (
            (
                "bugpilot_project_preview",
                {"action": "refresh_qr", "platform": "wechat", "expected_run_id": 1},
            ),
            ("bugpilot_get_run_log", {"run_id": 1}),
        ):
            denied, message, _ = self.call_tool(
                self.member_code, name, {"project_id": "P0001", **args}
            )
            self.assertTrue(denied["isError"])
            self.assertIn("403", message)

        # Rotating member invite code immediately revokes Bearer MCP access.
        members = self.client.get("/api/projects/P0001/members").json()
        uid = next(m["id"] for m in members if not m["admin"])
        rotated = self.client.post(f"/api/projects/P0001/members/{uid}/code")
        self.assertEqual(rotated.status_code, 200)
        new_code = rotated.json()["code"]
        self.assertEqual(self.rpc(self.member_code, "ping").status_code, 401)
        self.assertEqual(self.rpc(new_code, "ping").status_code, 200)

    def test_external_entry_enforces_cloudflare_access_jwt_and_project_scope(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cf = Cloudflare(
            team="teamx",
            aud="a" * 32,
            hostname="bugs.example.com",
            admin_email="admin@example.org",
        )
        with db.connect(write=True) as conn:
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
            conn.execute("UPDATE projects SET access='both' WHERE id='P0001'")

        ext_app = create_app(entry="external")
        ext_client = self.enterContext(
            TestClient(ext_app, base_url="https://bugs.example.com")
        )

        class _KeyObj:
            def __init__(self, pub):
                self.key = pub

        class _JwkStub:
            def get_signing_key_from_jwt(self, _tok):
                return _KeyObj(key.public_key())

        def make_jwt(email: str) -> str:
            now = int(time.time())
            return jwt.encode(
                {
                    "iss": "https://teamx.cloudflareaccess.com",
                    "aud": cf.aud,
                    "exp": now + 600,
                    "iat": now - 10,
                    "sub": "sub-1",
                    "email": email,
                },
                key,
                algorithm="RS256",
            )

        with patch("bugpilot.security.keys", return_value=_JwkStub()):
            # Mismatched Access email vs member invite code -> 403
            mismatch = ext_client.post(
                "/api/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={
                    "cf-access-jwt-assertion": make_jwt("other@example.org"),
                    "Authorization": f"Bearer {self.member_code}",
                },
            )
            self.assertEqual(mismatch.status_code, 403)

            # Matching Access email -> sees only access='both' project P0001
            ok = ext_client.post(
                "/api/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "bugpilot_list_projects", "arguments": {}},
                },
                headers={
                    "cf-access-jwt-assertion": make_jwt("linlan@example.org"),
                    "Authorization": f"Bearer {self.member_code}",
                },
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            projects_data = json.loads(ok.json()["result"]["content"][0]["text"])
            self.assertEqual([p["id"] for p in projects_data["projects"]], ["P0001"])

    def test_http_and_mcp_share_member_views_and_transition_checks(self):
        client = self.enterContext(TestClient(self.app, base_url="http://127.0.0.1"))
        login = client.post("/api/login", json={"code": self.member_code})
        self.assertEqual(login.status_code, 200)
        _, _, visible = self.call_tool(self.member_code, "bugpilot_list_projects")
        self.assertEqual(client.get("/api/projects").json(), visible["projects"])
        self.assertEqual(visible["projects"][0]["repos"], [])
        path = "/api/projects/P0001/bugs"
        number = client.post(path, json={"description": "核对接口权限"}).json()[
            "number"
        ]
        path += f"/{number}"
        args = {"project_id": "P0001", "number": number}
        _, _, detail = self.call_tool(self.member_code, "bugpilot_get_bug", args)
        self.assertEqual(client.get(path).json(), detail)
        for who, code, body, expected in (
            (client, self.member_code, {"action": "release", "version": "rc"}, 403),
            (client, self.member_code, {"action": "close"}, 403),
            (
                self.client,
                self.admin_code,
                {"action": "close", "expected_revision": "a" * 64},
                409,
            ),
        ):
            http = who.post(path + "/transition", json=body)
            self.assertEqual(http.status_code, expected)
            result, text, _ = self.call_tool(
                code, "bugpilot_transition_bug", args | body
            )
            self.assertTrue(result["isError"])
            self.assertIn(f"HTTP {expected}", text)
            self.assertIn(http.json()["detail"], text)
        self.assertEqual(client.get(path).json(), detail)
        self.assertEqual(
            self.client.post(
                path + "/transition", json={"action": "close"}
            ).status_code,
            200,
        )
        _, _, closed = self.call_tool(self.member_code, "bugpilot_get_bug", args)
        self.assertEqual(closed, client.get(path).json())
        self.assertEqual(closed["bug"]["status"], "closed")
        self.assertFalse(closed["runs"])

    def test_full_lifecycle_submit_attach_wake_repair_reopen_and_close_auto_merge(self):
        woke = self.enterContext(patch("bugpilot.worker.wake_requests"))

        merges = self.enterContext(patch("bugpilot.worker.wake_merges"))
        # 1. Member submits bug with pending attachment (`has_attachments=True` -> status 'more').
        res, _, created = self.call_tool(
            self.member_code,
            "bugpilot_submit_bug",
            {
                "project_id": "P0001",
                "description": "分页组件在 11 条记录时少算了一页",
                "priority": 1,
                "module": "列表",
                "has_attachments": True,
            },
        )
        self.assertFalse(res["isError"])
        number = created["bug"]["number"]
        self.assertEqual(created["bug"]["status"], "more")

        # 2. Admin uploads screenshot with finalize=True and run_now=True -> enters 'pending' + wakes worker.
        encoded = base64.b64encode(_png_bytes()).decode("ascii")
        res, _, attached = self.call_tool(
            self.admin_code,
            "bugpilot_upload_attachment",
            {
                "project_id": "P0001",
                "number": number,
                "image_base64": f"data:image/png;base64,{encoded}",
                "finalize": True,
                "run_now": True,
            },
        )
        self.assertFalse(res["isError"])
        self.assertEqual(attached["bug"]["status"], "pending")
        self.assertTrue(attached["run_queued"])
        self.assertEqual(attached["run_note"], "修复请求已排队，请等待执行。")
        self.assertTrue(woke.called)

        # 3. Simulate background Pi completing repair commit on isolated branch.
        commit_sha = "a" * 40
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,finished_at,"
                "analysis,summary,tests,commits,branch) VALUES(?,?,'agent','modified',?,?,?,?,?,?,?,?)",
                (
                    "P0001",
                    number,
                    db.now(),
                    1,
                    db.now(),
                    "整数整除未向上取整",
                    "改为 (total + size - 1) // size",
                    json.dumps(["pytest: passed"]),
                    json.dumps([f"p0001: {commit_sha}"]),
                    "bugpilot/bug-P0001-1",
                ),
            )
            conn.execute(
                "UPDATE bugs SET status='modified' WHERE project_id='P0001' AND number=?",
                (number,),
            )

        # 4. Admin publishes test release via MCP (`release`), binding the commit.
        _, _, fixed = self.call_tool(
            self.admin_code,
            "bugpilot_get_bug",
            {"project_id": "P0001", "number": number},
        )
        res, _, released = self.call_tool(
            self.admin_code,
            "bugpilot_transition_bug",
            {
                "project_id": "P0001",
                "number": number,
                "action": "release",
                "version": "v0.2.0-rc1",
                "expected_revision": fixed["preview"]["revision"],
            },
        )
        self.assertFalse(res["isError"])
        self.assertEqual(released["bug"]["status"], "retest")

        # 5. Member reads repair details & acceptance_run_id, adds comment, tests optimistic lock, and closes.
        res, _, detail = self.call_tool(
            self.member_code,
            "bugpilot_get_bug",
            {"project_id": "P0001", "number": number},
        )
        self.assertFalse(res["isError"])
        agent_run = next(r for r in detail["runs"] if r["stage"] == "agent")
        self.assertEqual(agent_run["analysis"], "整数整除未向上取整")
        acceptance_id = detail["preview"]["acceptance_run_id"]
        self.assertIsNotNone(acceptance_id)
        self.assertTrue(detail["preview"]["merge_on_close"])

        comment_res, _, _ = self.call_tool(
            self.member_code,
            "bugpilot_add_comment",
            {
                "project_id": "P0001",
                "number": number,
                "text": "真机核对 11 条记录已显示 3 页",
            },
        )
        self.assertFalse(comment_res["isError"])

        stale_close, stale_msg, _ = self.call_tool(
            self.member_code,
            "bugpilot_transition_bug",
            {
                "project_id": "P0001",
                "number": number,
                "action": "close",
                "expected_run_id": acceptance_id + 999,
            },
        )
        self.assertTrue(stale_close["isError"])
        self.assertIn("409", stale_msg)

        empty, message, _ = self.call_tool(
            self.member_code,
            "bugpilot_transition_bug",
            {
                "project_id": "P0001",
                "number": number,
                "action": "close",
                "expected_run_id": None,
                "expected_revision": detail["preview"]["revision"],
            },
        )
        self.assertTrue(empty["isError"])
        self.assertIn("409", message)

        closed_res, _, closed_data = self.call_tool(
            self.member_code,
            "bugpilot_transition_bug",
            {
                "project_id": "P0001",
                "number": number,
                "action": "close",
                "expected_run_id": acceptance_id,
                "expected_revision": detail["preview"]["revision"],
                "text": "复测通过",
            },
        )
        self.assertFalse(closed_res["isError"])
        self.assertEqual(closed_data["bug"]["status"], "closed")

        # Confirm auto-merge run was queued in database!
        with db.connect(write=False) as conn:
            merge_row = conn.execute(
                "SELECT id, stage, result, branch FROM runs WHERE project_id='P0001' AND number=? AND stage='merge'",
                (number,),
            ).fetchone()
        self.assertIsNotNone(merge_row)
        self.assertEqual(merge_row["result"], "queued")
        self.assertEqual(merge_row["branch"], "bugpilot/bug-P0001-1")
        merges.assert_called_once()
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET result='waiting' WHERE id=?", (merge_row["id"],)
            )
        cancel = {
            "project_id": "P0001",
            "number": number,
            "action": "cancel_merge",
            "expected_run_id": merge_row["id"],
        }
        for invalid in (True, str(merge_row["id"])):
            rejected, _, _ = self.call_tool(
                self.admin_code,
                "bugpilot_transition_bug",
                {**cancel, "expected_run_id": invalid},
            )
            self.assertTrue(rejected["isError"])
        rejected, message, _ = self.call_tool(
            self.member_code, "bugpilot_transition_bug", cancel
        )
        self.assertTrue(rejected["isError"])
        self.assertIn("403", message)
        done, _, closed = self.call_tool(
            self.admin_code, "bugpilot_transition_bug", cancel
        )
        self.assertFalse(done["isError"])
        self.assertEqual(closed["bug"]["status"], "closed")
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE id=?", (merge_row["id"],)
                ).fetchone()[0],
                "manual",
            )

    def test_paused_project_allows_admin_manual_trigger_and_run_now(self):
        woke = self.enterContext(patch("bugpilot.worker.wake_requests"))
        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET enabled=0 WHERE id='P0001'")

        # 管理员在自动修复暂停且无阻塞项的项目上，通过 run_now=True 与 bugpilot_trigger_run 均可显式触发。
        res_sub, _, paused_sub = self.call_tool(
            self.admin_code,
            "bugpilot_submit_bug",
            {
                "project_id": "P0001",
                "description": "暂停自动修复时通过 MCP 显式触发修复",
                "run_now": True,
            },
        )
        self.assertFalse(res_sub["isError"])
        self.assertTrue(paused_sub["run_queued"])
        self.assertEqual(paused_sub["run_note"], "修复请求已排队，请等待执行。")
        self.assertTrue(woke.called)

        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM run_requests WHERE project_id='P0001'")
        woke.reset_mock()
        res_trig, _, trig = self.call_tool(
            self.admin_code, "bugpilot_trigger_run", {"project_id": "P0001"}
        )
        self.assertFalse(res_trig["isError"])
        self.assertTrue(trig["queued"])
        self.assertTrue(woke.called)

        # 存在预检阻塞项或处于隔离预览副本时仍禁止入队。
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM run_requests WHERE project_id='P0001'")
            conn.execute("UPDATE projects SET fault='测试阻塞项' WHERE id='P0001'")
        woke.reset_mock()
        res_blocked, _, blocked_sub = self.call_tool(
            self.admin_code,
            "bugpilot_submit_bug",
            {
                "project_id": "P0001",
                "description": "阻塞项目不应触发修复",
                "run_now": True,
            },
        )
        self.assertFalse(res_blocked["isError"])
        self.assertFalse(blocked_sub["run_queued"])
        self.assertIn("预检阻塞项", blocked_sub["run_note"])
        self.assertFalse(woke.called)
        res_trig_blocked, err_text, _ = self.call_tool(
            self.admin_code, "bugpilot_trigger_run", {"project_id": "P0001"}
        )
        self.assertTrue(res_trig_blocked["isError"])
        self.assertIn("409", err_text)
        self.assertIn("测试阻塞项", err_text)
        self.assertFalse(woke.called)

    def test_stdio_only_uses_saved_admin_code_at_managed_endpoint(self):
        message = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "bugpilot_list_projects", "arguments": {}},
            }
        )
        with (
            patch.dict(os.environ, BUGPILOT_CODE="", BUGPILOT_API_PORT="18761"),
            patch.object(
                mcp_server, "_local_admin_code", return_value="example"
            ) as local,
            patch.object(mcp_server, "_make_opener") as opener,
        ):
            for url in (
                "http://127.0.0.1:18762",
                "http://127.0.0.1:18761/other",
                "https://bugs.example.org",
            ):
                output = io.StringIO()
                mcp_server.run_stdio(url=url, stdin=io.StringIO(message), stdout=output)
                self.assertTrue(json.loads(output.getvalue())["result"]["isError"])
            local.assert_not_called()
            opener.return_value.open.assert_not_called()

    def test_stdio_auto_auth_rotation_and_portable_bridge_local_screenshot(self):
        test_client = self.client

        class _ForwardHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                fwd_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() in {"authorization", "content-type"}
                }
                resp = test_client.post(self.path, content=raw, headers=fwd_headers)
                self.send_response(resp.status_code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(resp.content)

            def log_message(self, *_args):
                return

        httpd = HTTPServer(("127.0.0.1", 0), _ForwardHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(httpd.server_close)

        self.enterContext(patch.dict(os.environ, BUGPILOT_API_PORT=str(port)))

        # 1. Host `bugpilot mcp` stdio reads admin code automatically from 0700 SQLite.
        in_buf = io.StringIO(
            "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}),
                    json.dumps(
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "bugpilot_list_projects",
                                "arguments": {},
                            },
                        }
                    ),
                ]
            )
            + "\n"
        )
        out_buf = io.StringIO()
        rc = mcp_server.run_stdio(stdin=in_buf, stdout=out_buf)
        self.assertEqual(rc, 0)
        lines = [json.loads(line) for line in out_buf.getvalue().splitlines() if line]
        self.assertEqual(len(lines), 2)
        listed = json.loads(lines[1]["result"]["content"][0]["text"])
        self.assertEqual(len(listed["projects"]), 2)

        # 2. Portable `bugpilot_mcp_bridge.py` on another machine submits a bug and uploads a local screenshot path!
        screenshot_path = self.root / "remote_desktop_bug.png"
        screenshot_path.write_bytes(_png_bytes("crimson"))
        bridge_script = (
            Path(__file__).resolve().parents[1]
            / "src"
            / "bugpilot"
            / "plugin_assets"
            / "bin"
            / "bugpilot_mcp_bridge.py"
        )
        bridge_ns = runpy.run_path(str(bridge_script))
        create_in = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "bugpilot_submit_bug",
                        "arguments": {
                            "project_id": "P0001",
                            "description": "跨端桥接上传截图验证",
                            "has_attachments": True,
                        },
                    },
                }
            )
            + "\n"
        )
        create_out = io.StringIO()
        self.assertEqual(
            bridge_ns["run_bridge"](
                cli_url=f"http://127.0.0.1:{port}",
                cli_code=self.member_code,
                stdin=create_in,
                stdout=create_out,
            ),
            0,
        )
        created_reply = json.loads(create_out.getvalue().strip())
        self.assertFalse(created_reply["result"]["isError"], created_reply)
        bug_num = json.loads(created_reply["result"]["content"][0]["text"])["bug"][
            "number"
        ]

        bridge_in = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "bugpilot_upload_attachment",
                        "arguments": {
                            "project_id": "P0001",
                            "number": bug_num,
                            "file_path": str(screenshot_path),
                            "finalize": True,
                        },
                    },
                }
            )
            + "\n"
        )
        bridge_out = io.StringIO()
        b_rc = bridge_ns["run_bridge"](
            cli_url=f"http://127.0.0.1:{port}",
            cli_code=self.member_code,
            stdin=bridge_in,
            stdout=bridge_out,
        )
        self.assertEqual(b_rc, 0)
        bridge_reply = json.loads(bridge_out.getvalue().strip())
        self.assertFalse(bridge_reply["result"]["isError"], bridge_reply)
        uploaded_info = json.loads(bridge_reply["result"]["content"][0]["text"])
        self.assertEqual(uploaded_info["bug"]["status"], "pending")
        self.assertGreater(uploaded_info["attachment_id"], 0)

        # Bridge tools/list prefers live server catalog when credentials are present,
        # and falls back to bundled tools_catalog.json when unconfigured.
        list_in = io.StringIO(
            json.dumps(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {}}
            )
            + "\n"
        )
        list_out = io.StringIO()
        self.assertEqual(
            bridge_ns["run_bridge"](
                cli_url=f"http://127.0.0.1:{port}",
                cli_code=self.member_code,
                stdin=list_in,
                stdout=list_out,
            ),
            0,
        )
        listed_names = {
            t["name"]
            for t in json.loads(list_out.getvalue().strip())["result"]["tools"]
        }
        self.assertIn("bugpilot_transition_bug", listed_names)

        # `bugpilot_transition_bug` accepts platform="static" without schema rejection,
        # returning a clear message when static preview is not yet registered on P0001.
        static_res, static_text, _ = self.call_tool(
            self.admin_code,
            "bugpilot_transition_bug",
            {
                "project_id": "P0001",
                "number": bug_num,
                "action": "start_preview",
                "platform": "static",
            },
        )
        self.assertTrue(static_res["isError"])
        self.assertIn("尚未登记网页静态预览", static_text)

    def test_mcp_admin_close_merge_defaults_off_and_supports_explicit_merge(self):
        # P0002 默认 auto_merge=0；造一条带唯一修复提交的 modified 问题。
        _, _, created = self.call_tool(
            self.admin_code,
            "bugpilot_submit_bug",
            {"project_id": "P0002", "description": "MCP 管理员合入测试"},
        )
        num1 = created["bug"]["number"]
        _, _, created2 = self.call_tool(
            self.admin_code,
            "bugpilot_submit_bug",
            {"project_id": "P0002", "description": "MCP 管理员默认不合入测试"},
        )
        num2 = created2["bug"]["number"]
        with db.connect(write=True) as conn:
            for idx, num in enumerate((num1, num2), start=1):
                conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,finished_at,branch,commits) "
                    "VALUES('P0002',?,'repair','modified',?,1,?,?,?)",
                    (
                        num,
                        db.now(),
                        db.now(),
                        f"bugpilot/bug-P0002-{idx}",
                        json.dumps([f"p0002: {'b' * 40}"]),
                    ),
                )
                conn.execute(
                    "UPDATE bugs SET status='modified' WHERE project_id='P0002' AND number=?",
                    (num,),
                )

        # 管理员省略 merge 关闭 num2 -> 默认不合入。
        res_default, _, data_default = self.call_tool(
            self.admin_code,
            "bugpilot_transition_bug",
            {"project_id": "P0002", "number": num2, "action": "close"},
        )
        self.assertFalse(res_default["isError"], data_default)
        self.assertEqual(data_default["bug"]["status"], "closed")
        with db.connect(write=False) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) FROM runs WHERE project_id='P0002' AND number=? AND stage='merge'",
                    (num2,),
                ).fetchone()[0],
                0,
            )

        # 管理员显式传 merge=True 关闭 num1 -> 排入 stage='merge' 且记录管理员确认标记。
        with patch("bugpilot.worker.wake_merges") as wake:
            args = {"project_id": "P0002", "number": num1}
            missing, message, _ = self.call_tool(
                self.admin_code,
                "bugpilot_transition_bug",
                {**args, "action": "close", "merge": True},
            )
            self.assertTrue(missing["isError"])
            self.assertIn("409", message)
            wake.assert_not_called()
            _, _, fixed = self.call_tool(self.admin_code, "bugpilot_get_bug", args)
            res_merge, _, data_merge = self.call_tool(
                self.admin_code,
                "bugpilot_transition_bug",
                {
                    "project_id": "P0002",
                    "number": num1,
                    "action": "close",
                    "merge": True,
                    "expected_run_id": None,
                    "expected_revision": fixed["preview"]["revision"],
                },
            )
            self.assertFalse(res_merge["isError"], data_merge)
            self.assertEqual(data_merge["bug"]["status"], "closed")
            wake.assert_called_once()
        with db.connect(write=False) as conn:
            row = conn.execute(
                "SELECT result, analysis, branch FROM runs WHERE project_id='P0002' AND number=? AND stage='merge'",
                (num1,),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["result"], "queued")
        self.assertEqual(row["analysis"], "管理员关闭时确认合入")
        self.assertEqual(row["branch"], "bugpilot/bug-P0002-1")

        # 普通成员在 P0001 传 merge=True 应被拒绝（403）。
        _, _, member_bug = self.call_tool(
            self.member_code,
            "bugpilot_submit_bug",
            {"project_id": "P0001", "description": "成员禁止指定 merge"},
        )
        member_num = member_bug["bug"]["number"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest' WHERE project_id='P0001' AND number=?",
                (member_num,),
            )
        denied, denied_msg, _ = self.call_tool(
            self.member_code,
            "bugpilot_transition_bug",
            {
                "project_id": "P0001",
                "number": member_num,
                "action": "close",
                "merge": True,
            },
        )
        self.assertTrue(denied["isError"])
        self.assertIn("403", denied_msg)

    def test_list_bugs_open_status_excludes_closed(self):
        tools_res = self.rpc(self.admin_code, "tools/list")
        self.assertEqual(tools_res.status_code, 200)
        list_tool = next(
            t
            for t in tools_res.json()["result"]["tools"]
            if t["name"] == "bugpilot_list_bugs"
        )
        self.assertIn("open", list_tool["inputSchema"]["properties"]["status"]["enum"])

        created_numbers = []
        for desc in ("待处理问题", "待复测问题", "已关闭问题"):
            res, _, created = self.call_tool(
                self.admin_code,
                "bugpilot_submit_bug",
                {"project_id": "P0001", "description": desc},
            )
            self.assertFalse(res["isError"])
            created_numbers.append(created["bug"]["number"])

        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='retest' WHERE project_id='P0001' AND number=?",
                (created_numbers[1],),
            )
            conn.execute(
                "UPDATE bugs SET status='closed' WHERE project_id='P0001' AND number=?",
                (created_numbers[2],),
            )

        res_open, _, open_data = self.call_tool(
            self.admin_code,
            "bugpilot_list_bugs",
            {"project_id": "P0001", "status": "open"},
        )
        self.assertFalse(res_open["isError"])
        self.assertEqual(open_data["total"], 2)
        self.assertEqual(
            {b["number"] for b in open_data["bugs"]},
            {created_numbers[0], created_numbers[1]},
        )
        self.assertTrue(all(b["status"] != "closed" for b in open_data["bugs"]))

        res_closed, _, closed_data = self.call_tool(
            self.admin_code,
            "bugpilot_list_bugs",
            {"project_id": "P0001", "status": "closed"},
        )
        self.assertFalse(res_closed["isError"])
        self.assertEqual(closed_data["total"], 1)
        self.assertEqual(
            [b["number"] for b in closed_data["bugs"]], [created_numbers[2]]
        )

        res_all, _, all_data = self.call_tool(
            self.admin_code,
            "bugpilot_list_bugs",
            {"project_id": "P0001"},
        )
        self.assertFalse(res_all["isError"])
        self.assertEqual(all_data["total"], 3)

        # 验证 q 关键词与 priority 筛选透传，以及 bugpilot_get_bug 的事件/运行截断
        res_q, _, q_data = self.call_tool(
            self.admin_code,
            "bugpilot_list_bugs",
            {"project_id": "P0001", "q": "待复测", "priority": 2},
        )
        self.assertFalse(res_q["isError"])
        self.assertEqual(q_data["total"], 1)
        self.assertEqual(q_data["bugs"][0]["number"], created_numbers[1])

        res_det, _, det_data = self.call_tool(
            self.admin_code,
            "bugpilot_get_bug",
            {"project_id": "P0001", "number": created_numbers[0], "max_events": 1},
        )
        self.assertFalse(res_det["isError"])
        self.assertLessEqual(len(det_data["events"]), 1)


if __name__ == "__main__":
    unittest.main()
