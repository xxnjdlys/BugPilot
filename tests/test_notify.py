import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db, notify
from bugpilot.api import create_app


_STUB_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

log_file = Path(os.environ["STUB_LOG"])
mode = os.environ.get("STUB_MODE", "ok")
args = sys.argv[1:]
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")

if args == ["--version"]:
    print("wecom-cli 1.3.6 (stub)")
    sys.exit(0)
if args[:2] == ["auth", "show"]:
    print("Status: authorized")
    print("Bot ID: aib_stub_001")
    sys.exit(0)
if mode == "850003":
    print(json.dumps({
        "errcode": 850003,
        "errmsg": "authorization expired",
        "help_message": "请前往企业微信授权最新链接 https://work.weixin.qq.com/stub",
    }, ensure_ascii=False))
    sys.exit(0)
if mode == "853004":
    print(json.dumps({
        "errcode": 853004,
        "errmsg": "cli token expired, please re-fetch",
    }, ensure_ascii=False))
    sys.exit(0)
if mode == "853006":
    print(json.dumps({
        "errcode": 853006,
        "errmsg": "this tool is not available for your corporation",
    }, ensure_ascii=False))
    sys.exit(0)
if mode == "45009":
    print(json.dumps({
        "errcode": 45009,
        "errmsg": "api freq out of limit",
    }, ensure_ascii=False))
    sys.exit(0)
if mode == "fail":
    print("network failure", file=sys.stderr)
    sys.exit(1)
if args[:2] == ["mail", "send"]:
    if mode == "mail_fail":
        print(json.dumps({"errcode": 855001, "errmsg": "invalid userid"}))
        sys.exit(0)
    print(json.dumps({"mail_id": "mail_stub_001"}, ensure_ascii=False))
    sys.exit(0)
if args[:3] == ["contact", "users", "search"]:
    print(json.dumps({
        "users": [
            {
                "userid": "woar_member_001",
                "name": "张三",
                "alias": "san",
                "departments": ["研发部"],
                "email": "san@example.com",
            }
        ],
        "users_count": 1,
    }, ensure_ascii=False))
    sys.exit(0)
if args[:4] == ["message", "aibot", "sessions", "list"]:
    sessions = [
        {
            "chat_id": "wr_group_001",
            "chat_name": "测试项目群",
            "chat_type": "group",
            "last_msg_time": "2026-12-22 14:00:00",
        }
    ]
    if os.environ.get("STUB_NEW_SINGLE") == "1":
        sessions.insert(
            0,
            {
                "chat_id": "woar_scan_001",
                "chat_name": "扫码成员",
                "chat_type": "single",
                "last_msg_time": "2026-12-22 15:30:00",
            },
        )
    print(json.dumps({"sessions": sessions, "sessions_count": len(sessions)}, ensure_ascii=False))
    sys.exit(0)
if args[:2] == ["media", "upload"]:
    print(json.dumps({"type": "image", "media_id": "media_stub_123"}, ensure_ascii=False))
    sys.exit(0)
if args[:3] == ["message", "aibot", "send"]:
    if mode == "send_fail":
        print("send failed", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"success": True}, ensure_ascii=False))
    sys.exit(0)
print(json.dumps({"ok": True}))
"""


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        subprocess.run(
            ["git", "init", "-b", "develop"],
            cwd=self.repo,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True
        )
        subprocess.run(
            ["git", "config", "user.name", "Tester"], cwd=self.repo, check=True
        )
        (self.repo / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=self.repo,
            check=True,
            stdout=subprocess.DEVNULL,
        )

        self.stub_log = self.root / "stub.jsonl"
        self.stub_bin = self.root / "wecom-cli-stub"
        self.stub_bin.write_text(_STUB_SCRIPT, encoding="utf-8")
        self.stub_bin.chmod(stat.S_IRWXU)

        self.old_env = {
            k: os.environ.get(k)
            for k in (
                "BUGPILOT_HOME",
                "BUGPILOT_WECOM_CLI",
                "BUGPILOT_NOTIFY_NO_WAKE",
                "BUGPILOT_PREVIEW_ID",
                "STUB_LOG",
                "STUB_MODE",
                "STUB_NEW_SINGLE",
            )
        }
        os.environ["BUGPILOT_HOME"] = str(self.home)
        os.environ["BUGPILOT_WECOM_CLI"] = str(self.stub_bin)
        os.environ["BUGPILOT_NOTIFY_NO_WAKE"] = "1"
        os.environ["STUB_LOG"] = str(self.stub_log)
        os.environ["STUB_MODE"] = "ok"
        os.environ["STUB_NEW_SINGLE"] = "0"
        os.environ.pop("BUGPILOT_PREVIEW_ID", None)

        db.setup()
        self.admin_code = db.admin_code()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos) VALUES('P1','测试项目',?,'lan',1,?)",
                (
                    str(self.repo),
                    json.dumps(
                        [
                            {
                                "path": str(self.repo),
                                "name": "repo",
                                "stack": "python",
                                "branch": "develop",
                                "checks": [],
                                "blockers": [],
                                "managers": [],
                                "guides": [],
                            }
                        ]
                    ),
                ),
            )
        self.client = TestClient(create_app("lan"), base_url="http://127.0.0.1")
        res = self.client.post("/api/login", json={"code": self.admin_code})
        self.assertEqual(res.status_code, 200)

    def tearDown(self):
        for k, v in self.old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def _stub_calls(self) -> list[list[str]]:
        if not self.stub_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.stub_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def test_admin_notify_api_and_member_binding(self):
        st = self.client.get("/api/notify/status").json()
        self.assertFalse(st["enabled"])
        self.assertTrue(st["cli_ready"])
        self.assertTrue(st["auth_ready"])
        self.assertEqual(len(st["events"]), 19)
        event_by_code = {item["code"]: item for item in st["events"]}
        self.assertIn("preview.web_failed", event_by_code)
        self.assertIn("merge.waiting", event_by_code)
        # 按端通知：Android 与 iOS 安装包就绪通知提报人，构建失败通知管理员。
        self.assertEqual(event_by_code["preview.apk_ready"]["default_target"], "提报人")
        self.assertEqual(
            event_by_code["preview.apk_failed"]["default_target"], "管理员"
        )
        self.assertEqual(event_by_code["preview.ipa_ready"]["default_target"], "提报人")
        self.assertEqual(
            event_by_code["preview.ipa_failed"]["default_target"], "管理员"
        )
        self.assertNotIn("含发图", event_by_code["preview.qr_ready"]["label"])

        # 开启全局通知并绑定管理员企业微信
        updated = self.client.patch(
            "/api/notify",
            json={
                "enabled": True,
                "admin_wecom_userid": "woar_admin_001",
                "admin_wecom_name": "管理员甲",
            },
        )
        self.assertEqual(updated.status_code, 200)
        self.assertTrue(updated.json()["enabled"])
        self.assertEqual(updated.json()["admin_wecom_userid"], "woar_admin_001")

        # 搜索成员 & 拉取群聊 & 发送测试消息
        users = self.client.get("/api/notify/wecom/users", params={"q": "张"}).json()
        self.assertEqual(users[0]["userid"], "woar_member_001")
        sessions = self.client.get("/api/notify/wecom/sessions").json()
        self.assertEqual(sessions[0]["chat_id"], "wr_group_001")
        test_res = self.client.post(
            "/api/notify/wecom/test",
            json={"chat_id": "woar_member_001", "label": "张三"},
        ).json()
        self.assertTrue(test_res["ok"])

        # 邀请成员并后续修改企业微信绑定
        inv = self.client.post(
            "/api/projects/P1/members",
            json={"name": "张三", "email": ""},
        )
        self.assertEqual(inv.status_code, 200)
        member_code = inv.json()["code"]
        members = self.client.get("/api/projects/P1/members").json()
        uid = members[0]["id"]
        bound = self.client.patch(
            f"/api/projects/P1/members/{uid}",
            json={"wecom_userid": "woar_member_001", "wecom_name": "张三"},
        )
        self.assertEqual(bound.status_code, 200)
        self.assertEqual(bound.json()["wecom_userid"], "woar_member_001")

        # 非管理员不可访问通知接口
        member_client = TestClient(create_app("lan"), base_url="http://127.0.0.1")
        self.assertEqual(
            member_client.post("/api/login", json={"code": member_code}).status_code,
            200,
        )
        self.assertEqual(member_client.get("/api/notify/status").status_code, 403)
        self.assertEqual(
            member_client.get(
                "/api/notify/wecom/users", params={"q": "张"}
            ).status_code,
            403,
        )

    def test_bug_lifecycle_and_qr_image_reuse_and_path_safety(self):
        # 开启通知、绑定管理员、邀请并绑定提报人、绑定项目群
        self.client.patch(
            "/api/notify",
            json={
                "enabled": True,
                "admin_wecom_userid": "woar_admin_001",
                "admin_wecom_name": "管理员甲",
            },
        )
        self.client.patch(
            "/api/projects/P1",
            json={"wecom_chatid": "wr_group_001", "wecom_chat_name": "测试项目群"},
        )
        member_code = self.client.post(
            "/api/projects/P1/members",
            json={
                "name": "张三",
                "email": "",
                "wecom_userid": "woar_member_001",
                "wecom_name": "张三",
            },
        ).json()["code"]

        member_client = TestClient(create_app("lan"), base_url="http://127.0.0.1")
        member_client.post("/api/login", json={"code": member_code})

        # 1. 成员提报 Bug -> 通知管理员 + 项目群
        bug = member_client.post(
            "/api/projects/P1/bugs",
            json={"description": "登录按钮点击无反应", "priority": 1},
        ).json()
        self.assertEqual(bug["number"], 1)
        res = notify.drain()
        self.assertEqual(res, {"sent": 2, "failed": 0})

        # 2. 微信二维码就绪 -> 通知提报人 + 项目群，各发 markdown + image，media upload 只调用 1 次
        qr_dir = self.home / "wechat" / "run-1"
        qr_dir.mkdir(parents=True)
        qr_file = qr_dir / "qr.png"
        qr_file.write_bytes(b"\x89PNG\r\n\x1a\nstub")
        self.stub_log.unlink(missing_ok=True)
        with db.connect(write=True) as conn:
            inserted = notify.enqueue(
                conn,
                "preview.qr_ready",
                "P1",
                1,
                detail="测试构建已出码",
                image_path=qr_file,
            )
        self.assertEqual(inserted, 4)
        res = notify.drain()
        self.assertEqual(res, {"sent": 4, "failed": 0})
        calls = self._stub_calls()
        uploads = [c for c in calls if c[:2] == ["media", "upload"]]
        sends = [c for c in calls if c[:3] == ["message", "aibot", "send"]]
        self.assertEqual(len(uploads), 1)
        self.assertEqual(len(sends), 4)

        # 3. 路径穿越图片被拒绝，只发 markdown 不发图
        outside = self.root / "qr.png"
        outside.write_bytes(b"bad")
        with db.connect(write=True) as conn:
            inserted_bad = notify.enqueue(
                conn,
                "preview.qr_ready",
                "P1",
                1,
                image_path=outside,
            )
        self.assertEqual(inserted_bad, 2)  # 仅 markdown，无 image
        notify.drain()

        # 4. 隔离预览副本禁止入队与发送
        os.environ["BUGPILOT_PREVIEW_ID"] = "99"
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 0)
        with self.assertRaises(notify.NotifyError):
            notify.send_test("woar_member_001")
        os.environ.pop("BUGPILOT_PREVIEW_ID", None)

    def _mail_payloads(self) -> list[dict]:
        return [
            json.loads(call[3])
            for call in self._stub_calls()
            if call[:3] == ["mail", "send", "--json"]
        ]

    def _mail_rows(self) -> list[sqlite3.Row]:
        with db.connect() as conn:
            return conn.execute(
                "SELECT * FROM mail_notifications ORDER BY id"
            ).fetchall()

    def _bound_reporter(self) -> int:
        code = self.client.post(
            "/api/projects/P1/members",
            json={
                "name": "张三",
                "email": "test@example.org",
                "wecom_userid": "member",
            },
        ).json()["code"]
        member = self.enterContext(
            TestClient(self.client.app, base_url="http://127.0.0.1")
        )
        uid = member.post("/api/login", json={"code": code}).json()["id"]
        member.post("/api/projects/P1/bugs", json={"description": "通知撤权"})
        self.client.patch(
            "/api/notify",
            json={"enabled": True, "mail_enabled": True, "admin_wecom_userid": "admin"},
        )
        return uid

    def _chat_ids(self) -> list[str]:
        return [
            json.loads(call[4])["chat_id"]
            for call in self._stub_calls()
            if call[:3] == ["message", "aibot", "send"]
        ]

    def test_cli_binding_changes_cancel_messages_even_when_restored(self):
        from argparse import Namespace
        from unittest.mock import Mock
        from bugpilot import __main__ as cli

        uid = self._bound_reporter()
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "group"})
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 4)
        ui = Mock(spec=cli.UI)
        ui.can_confirm = True
        ui.select.side_effect = [
            str(uid),
            "other",
            "other_group",
            str(uid),
            "other",
            str(uid),
            "member",
            "other_group",
            "group",
        ]
        ui.text_input.return_value = "测试"
        ui.confirm.side_effect = [False, False] + [True, False] * 4
        with (
            patch.object(
                notify,
                "search_users",
                return_value=[
                    notify.WecomUser(userid=i, name=i) for i in ("member", "other")
                ],
            ),
            patch.object(
                notify,
                "list_sessions",
                return_value=[
                    notify.WecomSession(chat_id=i, chat_type="group", chat_name=i)
                    for i in ("group", "other_group")
                ],
            ),
            patch.object(notify, "send_test") as send,
        ):
            group = Namespace(notify_action="bind-group", project="P1", clear=False)
            self.assertEqual(
                cli._run_notify_cli(Namespace(notify_action="bind"), ui), 0
            )
            self.assertEqual(cli._run_notify_cli(group, ui), 0)
            with db.connect() as conn:
                self.assertEqual(
                    {r[0] for r in conn.execute("SELECT chat_id FROM notifications")},
                    {"admin", "member", "group"},
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT wecom_userid FROM user_wecom WHERE user_id=?", (uid,)
                    ).fetchone()[0],
                    "member",
                )
                self.assertEqual(notify._project_notify(conn, "P1")[0], "group")
            for _ in range(2):
                self.assertEqual(
                    cli._run_notify_cli(Namespace(notify_action="bind"), ui), 0
                )
            for _ in range(2):
                self.assertEqual(cli._run_notify_cli(group, ui), 0)
            with db.connect() as conn:
                self.assertEqual(
                    [r[0] for r in conn.execute("SELECT chat_id FROM notifications")],
                    ["admin"],
                )
                self.assertEqual(
                    json.loads(self._mail_rows()[0]["recipients"]), ["admin"]
                )
            with db.connect(write=True) as conn:
                self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 4)
            group.clear = True
            self.assertEqual(cli._run_notify_cli(group, ui), 0)
            with db.connect() as conn:
                self.assertFalse(
                    conn.execute(
                        "SELECT 1 FROM notifications WHERE chat_id='group'"
                    ).fetchone()
                )
            self.assertTrue(
                all(c.kwargs["default"] is False for c in ui.confirm.call_args_list)
            )
            send.assert_not_called()

    def test_invalid_event_selection_never_enables_events(self):
        self._bound_reporter()
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "group"})
        with db.connect(write=True) as conn:
            for malformed in ("{", "null", "{}", "true"):
                conn.execute(
                    "UPDATE project_notify SET notify_events=? WHERE project_id='P1'",
                    (malformed,),
                )
                self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 0)

    def test_wecom_identifiers_never_accept_callback_urls(self):
        self._bound_reporter()
        url = "https://notify.example.invalid/hook"
        for method, path, field in (
            ("PATCH", "/api/notify", "admin_wecom_userid"),
            ("PATCH", "/api/projects/P1", "wecom_chatid"),
            ("POST", "/api/notify/wecom/test", "chat_id"),
        ):
            with self.subTest(field=field):
                result = self.client.request(method, path, json={field: url})
                self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(self._stub_calls(), [])
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "preview.web_failed", "P1", 1), 2)
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})
        self.assertEqual(self._chat_ids(), ["admin"])
        self.assertEqual(self._mail_payloads()[0]["to"], {"userids": ["admin"]})

    def test_preview_events_route_both_channels_by_platform_and_outcome(self):
        self._bound_reporter()
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "group"})
        with db.connect(write=True) as conn:
            for platform in ("web", "qr", "apk", "ipa"):
                for outcome, owner in (("ready", "member"), ("failed", "admin")):
                    event = f"preview.{platform}_{outcome}"
                    with self.subTest(event=event):
                        self.assertEqual(notify.enqueue(conn, event, "P1", 1), 3)
                        chats = conn.execute(
                            "SELECT chat_id FROM notifications WHERE event=?", (event,)
                        )
                        self.assertCountEqual(
                            [row[0] for row in chats], [owner, "group"]
                        )
                        mail = conn.execute(
                            "SELECT recipients FROM mail_notifications WHERE event=?",
                            (event,),
                        )
                        self.assertEqual(
                            [json.loads(row[0]) for row in mail], [[owner]]
                        )

    def test_project_revoke_keeps_admin_and_group_but_not_old_personal_targets(self):
        uid = self._bound_reporter()
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "group"})
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 4)
            conn.execute(
                "UPDATE notifications SET status='sending' WHERE chat_id='member'"
            )
        self.assertEqual(
            self.client.delete(f"/api/projects/P1/members/{uid}").status_code, 200
        )
        self.assertEqual(json.loads(self._mail_rows()[0]["recipients"]), ["admin"])
        with db.connect(write=True) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM notifications WHERE chat_id='member' AND status IN ('queued','sending')"
                ).fetchone()
            )
            self.assertEqual(notify.enqueue(conn, "repair.more", "P1", 1), 1)
        self.client.post(
            "/api/projects/P1/members",
            json={"name": "张三", "email": "test@example.org"},
        )
        self.assertEqual(notify.drain(), {"sent": 4, "failed": 0})
        self.assertEqual(self._chat_ids(), ["admin", "group", "group"])
        self.assertEqual(self._mail_payloads()[0]["to"], {"userids": ["admin"]})

    def test_dispatch_checks_original_user_binding_and_project_membership(self):
        uid = self._bound_reporter()
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "group"})
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "bug.closed", "P1", 1)
            # 绕过 API 模拟队列取出后的配置变化，别人的同名绑定不能接收旧消息。
            conn.execute(
                "UPDATE user_wecom SET wecom_userid='new' WHERE user_id=?", (uid,)
            )
            conn.execute("UPDATE project_notify SET wecom_chatid='other'")
        self.client.post(
            "/api/projects/P1/members", json={"name": "乙", "wecom_userid": "member"}
        )
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})
        self.assertEqual(self._chat_ids(), ["admin"])
        self.assertEqual(self._mail_payloads()[0]["to"], {"userids": ["admin"]})
        with db.connect(write=True) as conn:
            conn.execute("DELETE FROM project_notify")
            self.assertEqual(notify.enqueue(conn, "repair.more", "P1", 1), 2)
            conn.execute("DELETE FROM members WHERE user_id=?", (uid,))
        self.stub_log.unlink(missing_ok=True)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        self.assertEqual(self._stub_calls(), [])

    def test_restored_binding_group_event_and_channels_never_replay_old_notifications(
        self,
    ):
        uid = self._bound_reporter()
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "group"})
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
        for binding in ("other", "member"):
            self.client.patch(
                f"/api/projects/P1/members/{uid}", json={"wecom_userid": binding}
            )
        for group in ("other_group", "group"):
            self.client.patch("/api/projects/P1", json={"wecom_chatid": group})
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
            notify.enqueue(conn, "bug.closed", "P1", 1)
        for events in (["bug.closed"], ["repair.more", "bug.closed"]):
            self.client.patch("/api/projects/P1", json={"notify_events": events})
        self.client.patch("/api/notify", json={"enabled": False})
        self.client.patch("/api/notify", json={"enabled": True})
        self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        self.assertEqual(
            self._mail_payloads()[0]["to"], {"userids": ["admin", "member"]}
        )
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
        self.client.patch("/api/notify", json={"mail_enabled": False})
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})
        self.assertEqual(self._chat_ids(), ["member", "group"])
        self.assertEqual(len(self._mail_payloads()), 1)

    def test_revoke_during_send_cannot_resurrect_a_failed_or_claimed_message(self):
        uid = self._bound_reporter()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
            notify.enqueue(conn, "repair.more", "P1", 1)

        def revoke_and_fail(*_):
            self.assertEqual(
                self.client.delete(f"/api/projects/P1/members/{uid}").status_code, 200
            )
            self.client.post(
                "/api/projects/P1/members",
                json={"name": "张三", "email": "test@example.org"},
            )
            raise notify.NotifyError("发送失败")

        with patch.object(
            notify, "_send_markdown", side_effect=revoke_and_fail
        ) as send:
            notify.drain()
        send.assert_called_once()
        with db.connect(write=True) as conn:
            conn.execute("UPDATE notifications SET next_retry_at=''")
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        self.assertEqual(self._stub_calls(), [])

    def test_mixed_mail_retry_never_readds_a_revoked_recipient(self):
        uid = self._bound_reporter()
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, False)
            self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 1)

        def revoke_and_fail(recipients, *_):
            self.assertEqual(recipients, ["admin", "member"])
            self.client.delete(f"/api/projects/P1/members/{uid}")
            self.client.post(
                "/api/projects/P1/members",
                json={"name": "张三", "email": "test@example.org"},
            )
            raise notify.NotifyError("发送失败")

        with patch.object(notify, "_send_mail", side_effect=revoke_and_fail):
            self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        with db.connect(write=True) as conn:
            conn.execute("UPDATE mail_notifications SET next_retry_at=''")
        self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        self.assertEqual(self._mail_payloads()[0]["to"], {"userids": ["admin"]})

    def test_dispatch_checks_channels_and_events_even_without_configuration_hooks(self):
        self._bound_reporter()
        with db.connect(write=True) as conn:
            for event in ("repair.more", "bug.closed"):
                notify.enqueue(conn, event, "P1", 1)
            db.save_setting(conn, "notify_enabled", "0")
            conn.execute(
                "INSERT INTO project_notify(project_id,notify_events) VALUES('P1',?)",
                (json.dumps(["repair.more"]),),
            )
        self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        self.assertEqual(self._chat_ids(), [])
        self.assertEqual(self._mail_payloads()[0]["to"], {"userids": ["member"]})
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
            db.save_setting(conn, "notify_mail_enabled", "0")
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        self.assertEqual(len(self._mail_payloads()), 1)

    def test_image_rechecks_after_upload(self):
        uid = self._bound_reporter()
        qr = self.home / "wechat" / "qr.png"
        qr.write_bytes(b"stub")
        with db.connect(write=True) as conn:
            self.assertEqual(
                notify.enqueue(conn, "preview.qr_ready", "P1", 1, image_path=qr), 3
            )

        def upload(_):
            with db.connect(write=True) as conn:
                conn.execute("DELETE FROM members WHERE user_id=?", (uid,))
            return "media"

        with patch.object(notify, "_upload_image", side_effect=upload) as upload_image:
            self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        upload_image.assert_called_once()
        self.assertEqual(self._chat_ids(), ["member"])
        self.assertEqual(self._mail_payloads(), [])

    def test_legacy_queues_without_recipient_evidence_fail_closed(self):
        self._bound_reporter()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
            notify.enqueue(conn, "repair.more", "P1", 1)
            notify.enqueue(conn, "repair.more", "P1", 1)
            for table in ("notifications", "mail_notifications"):
                conn.execute(f"UPDATE {table} SET status='sent' WHERE id=1")
                conn.execute(f"UPDATE {table} SET status='sending' WHERE id=2")
                conn.execute(f"ALTER TABLE {table} DROP COLUMN target_users")
        db.setup()
        db.setup()
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        self.assertEqual(self._stub_calls(), [])
        with db.connect() as conn:
            for table in ("notifications", "mail_notifications"):
                self.assertEqual(
                    [r[0] for r in conn.execute(f"SELECT status FROM {table}")],
                    ["sent"],
                )

    def test_mail_follows_wecom_person_targets(self):
        # 管理员未绑定企业微信时无法确定收件人
        unbound = self.client.post("/api/notify/mail/test").json()
        self.assertFalse(unbound["ok"])
        self.assertIn("尚未绑定", unbound["detail"])

        # 默认关闭：只入企业微信队列
        self.client.patch(
            "/api/notify",
            json={"enabled": True, "admin_wecom_userid": "woar_admin_001"},
        )
        self.client.post("/api/projects/P1/bugs", json={"description": "默认不发邮件"})
        self.assertEqual(len(self._mail_rows()), 0)
        notify.drain()
        self.stub_log.unlink(missing_ok=True)

        # 开启邮件：成员提报 -> 管理员收一封邮件，项目群不抄送；正文转义用户输入
        st = self.client.patch("/api/notify", json={"mail_enabled": True}).json()
        self.assertTrue(st["mail_enabled"])
        self.client.patch(
            "/api/projects/P1",
            json={"wecom_chatid": "wr_group_001", "wecom_chat_name": "测试项目群"},
        )
        member_code = self.client.post(
            "/api/projects/P1/members",
            json={
                "name": "张三",
                "email": "",
                "wecom_userid": "woar_member_001",
                "wecom_name": "张三",
            },
        ).json()["code"]
        member_client = TestClient(create_app("lan"), base_url="http://127.0.0.1")
        member_client.post("/api/login", json={"code": member_code})
        bug = member_client.post(
            "/api/projects/P1/bugs",
            json={
                "description": "登录 <script>alert(1)</script> 按钮无反应",
                "priority": 1,
            },
        ).json()
        rows = self._mail_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]["recipients"]), ["woar_admin_001"])
        self.assertEqual(rows[0]["subject"], "[测试项目] #2 新 Bug 提报")
        self.assertIn("&lt;script&gt;", rows[0]["html"])
        self.assertNotIn("<script>alert", rows[0]["html"])
        st = self.client.get("/api/notify/status").json()
        self.assertEqual((st["mail_queued"], st["mail_sent_24h"]), (1, 0))

        # 微信：管理员 + 项目群各 1 条；邮件 1 封
        self.assertEqual(notify.drain(), {"sent": 3, "failed": 0})
        payload = self._mail_payloads()[0]
        self.assertEqual(payload["to"], {"userids": ["woar_admin_001"]})
        self.assertEqual(payload["content_type"], "html")
        self.assertIn("<!doctype html>", payload["content"])
        st = self.client.get("/api/notify/status").json()
        self.assertEqual((st["mail_queued"], st["mail_sent_24h"]), (0, 1))

        # 企业微信总开关关闭时，邮件仍按同一时机发送
        self.client.patch("/api/notify", json={"enabled": False})
        with db.connect(write=True) as conn:
            self.assertEqual(
                notify.enqueue(conn, "repair.more", "P1", bug["number"]), 1
            )
        self.client.patch("/api/notify", json={"enabled": True})

        # 管理员确认关闭：操作者本人不收，邮件只发给提报人
        with db.connect(write=True) as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            inserted = notify.enqueue(
                conn, "bug.closed", "P1", bug["number"], actor_id=admin_id
            )
        self.assertEqual(inserted, 3)
        self.assertEqual(
            [json.loads(row["recipients"]) for row in self._mail_rows()[1:]],
            [["woar_member_001"], ["woar_member_001"]],
        )

        # 发送失败进入重试；wecom-cli 报错原文保留在队列里（微信侧 2 条照常发出）
        os.environ["STUB_MODE"] = "mail_fail"
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 2})
        rows = self._mail_rows()
        self.assertEqual([row["status"] for row in rows[1:]], ["queued", "queued"])
        self.assertEqual({row["attempts"] for row in rows[1:]}, {1})
        self.assertIn("855001", rows[1]["error"])
        st = self.client.get("/api/notify/status").json()
        self.assertEqual((st["mail_queued"], st["mail_failed_24h"]), (2, 0))
        self.assertIn("855001", st["mail_last_error"])

        # 到期重试成功
        os.environ["STUB_MODE"] = "ok"
        with db.connect(write=True) as conn:
            conn.execute("UPDATE mail_notifications SET next_retry_at='' WHERE id>1")
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})

        # 测试邮件发给管理员的企业邮箱；成员无权调用
        sent = self.client.post("/api/notify/mail/test").json()
        self.assertTrue(sent["ok"])
        self.assertEqual(
            self._mail_payloads()[-1]["to"], {"userids": ["woar_admin_001"]}
        )
        self.assertEqual(member_client.post("/api/notify/mail/test").status_code, 403)

    def test_error_850003_and_retry_and_truncate(self):
        self.client.patch(
            "/api/notify",
            json={"enabled": True, "admin_wecom_userid": "woar_admin_001"},
        )
        self.client.post("/api/projects/P1/bugs", json={"description": "测试错误码"})
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.manual", "P1", 1, detail="修复失败")
        os.environ["STUB_MODE"] = "850003"
        res = notify.drain()
        self.assertEqual(res, {"sent": 0, "failed": 1})
        with db.connect() as conn:
            row = conn.execute(
                "SELECT status, error, attempts FROM notifications"
            ).fetchone()
            self.assertEqual(row["status"], "queued")
            self.assertEqual(row["attempts"], 1)
            self.assertIn("850003", row["error"])
            self.assertIn("https://work.weixin.qq.com/stub", row["error"])

        # UTF-8 截断不超 20480 字节
        long_text = "中" * 10000
        cut = notify._truncate_utf8(long_text)
        self.assertLessEqual(len(cut.encode("utf-8")), 20480)

    def test_self_service_scan_bind_and_bot_qr_upload(self):
        import io
        import re
        from PIL import Image

        # 管理员上传机器人二维码（合法 PNG），普通成员禁止上传
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (255, 255, 255)).save(buf, format="PNG")
        png_bytes = buf.getvalue()
        up = self.client.put(
            "/api/notify/bot-qr",
            files={"file": ("bot.png", png_bytes, "image/png")},
        )
        self.assertEqual(up.status_code, 200)
        self.assertTrue(up.json()["bot_qr_ready"])

        # 邀请普通成员并用成员身份登录
        member_code = self.client.post(
            "/api/projects/P1/members",
            json={"name": "李四", "email": ""},
        ).json()["code"]
        member_client = TestClient(create_app("lan"), base_url="http://127.0.0.1")
        self.assertEqual(
            member_client.post("/api/login", json={"code": member_code}).status_code,
            200,
        )
        # 普通成员不能上传或删除机器人二维码
        self.assertEqual(
            member_client.put(
                "/api/notify/bot-qr",
                files={"file": ("bot.png", png_bytes, "image/png")},
            ).status_code,
            403,
        )
        # 普通成员可以读取机器人二维码与自己的绑定状态
        self.assertEqual(member_client.get("/api/me/wecom/bot-qr").status_code, 200)
        me = member_client.get("/api/me/wecom").json()
        self.assertFalse(me["bound"])
        self.assertTrue(me["bot_qr_ready"])

        # 发起扫码绑定 -> 未发消息时轮询为 waiting
        started = member_client.post("/api/me/wecom/bind/start").json()
        bind_id = started["bind_id"]
        poll1 = member_client.post(f"/api/me/wecom/bind/{bind_id}/poll").json()
        self.assertEqual(poll1["status"], "waiting")

        # 管理员不能代为轮询或核验他人的 bind_id
        self.assertEqual(
            self.client.post(f"/api/me/wecom/bind/{bind_id}/poll").status_code, 409
        )

        # 模拟成员扫码后给机器人发了一条消息 -> 轮询感应到新单聊并发送 6 位验证码
        self.stub_log.unlink(missing_ok=True)
        os.environ["STUB_NEW_SINGLE"] = "1"
        poll2 = member_client.post(f"/api/me/wecom/bind/{bind_id}/poll").json()
        self.assertEqual(poll2["status"], "code_sent")
        self.assertEqual(poll2["candidate_name"], "扫码成员")

        # 从 stub 记录里取出机器人发出的 6 位验证码
        send_calls = [
            c for c in self._stub_calls() if c[:3] == ["message", "aibot", "send"]
        ]
        self.assertEqual(len(send_calls), 1)
        sent_payload = json.loads(send_calls[0][4])
        m = re.search(r"\*\*(\d{6})\*\*", sent_payload["markdown"]["content"])
        self.assertIsNotNone(m)
        code = m.group(1)

        # 错误验证码被拒绝
        bad = member_client.post(
            f"/api/me/wecom/bind/{bind_id}/verify",
            json={"code": "000000" if code != "000000" else "111111"},
        )
        self.assertEqual(bad.status_code, 409)

        # 正确验证码完成绑定
        ok = member_client.post(
            f"/api/me/wecom/bind/{bind_id}/verify", json={"code": code}
        )
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(ok.json()["bound"])
        self.assertEqual(ok.json()["wecom_name"], "扫码成员")

        # 成员自助发送测试消息与解绑
        test_res = member_client.post("/api/me/wecom/test").json()
        self.assertTrue(test_res["ok"])
        unbound = member_client.delete("/api/me/wecom").json()
        self.assertFalse(unbound["bound"])

    def test_unbound_reporter_fallback_to_admin(self):
        self.client.patch(
            "/api/notify",
            json={
                "enabled": True,
                "mail_enabled": True,
                "admin_wecom_userid": "woar_admin_001",
                "admin_wecom_name": "管理员甲",
            },
        )
        # 邀请未绑定企业微信的成员并由该成员提报 Bug
        member_code = self.client.post(
            "/api/projects/P1/members",
            json={"name": "王五", "email": ""},
        ).json()["code"]
        member_client = TestClient(create_app("lan"), base_url="http://127.0.0.1")
        member_client.post("/api/login", json={"code": member_code})
        bug = member_client.post(
            "/api/projects/P1/bugs",
            json={"description": "提报人未绑定兜底验证", "priority": 1},
        ).json()
        notify.drain()

        # 1. 无人值守事件（repair.more / preview.web_ready）兜底转通知管理员并注明未绑定
        with db.connect(write=True) as conn:
            inserted = notify.enqueue(
                conn, "repair.more", "P1", bug["number"], detail="请补充复现步骤"
            )
        self.assertEqual(inserted, 2)  # 1 条企微 + 1 封邮件
        with db.connect() as conn:
            row = conn.execute(
                "SELECT chat_id, content FROM notifications WHERE event='repair.more'"
            ).fetchone()
            mail_row = conn.execute(
                "SELECT recipients, html FROM mail_notifications WHERE event='repair.more'"
            ).fetchone()
        self.assertEqual(row["chat_id"], "woar_admin_001")
        self.assertIn("提报人 王五 未绑定企业微信，已转通知管理员", row["content"])
        self.assertEqual(json.loads(mail_row["recipients"]), ["woar_admin_001"])
        self.assertIn("未绑定企业微信", mail_row["html"])

        # 2. 管理员自己手动发布复测：严格遵守「操作者本人不收」
        with db.connect(write=True) as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            self.assertEqual(
                notify.enqueue(
                    conn, "bug.released", "P1", bug["number"], actor_id=admin_id
                ),
                0,
            )

        # 3. 未绑定提报人自己关闭 Bug：管理员正常收到，不附未绑定兜底提示
        with db.connect(write=True) as conn:
            reporter_id = conn.execute(
                "SELECT reporter_id FROM bugs WHERE project_id='P1' AND number=?",
                (bug["number"],),
            ).fetchone()[0]
            self.assertEqual(
                notify.enqueue(
                    conn, "bug.closed", "P1", bug["number"], actor_id=reporter_id
                ),
                2,
            )
            closed_row = conn.execute(
                "SELECT chat_id, content FROM notifications WHERE event='bug.closed'"
            ).fetchone()
        self.assertEqual(closed_row["chat_id"], "woar_admin_001")
        self.assertNotIn("未绑定企业微信", closed_row["content"])

    def test_channel_errors_circuit_breaker_and_ttl(self):
        from datetime import UTC, datetime, timedelta

        self.client.patch(
            "/api/notify",
            json={"enabled": True, "admin_wecom_userid": "woar_admin_001"},
        )
        self.client.post("/api/projects/P1/bugs", json={"description": "通道熔断测试"})
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.manual", "P1", 1, detail="第一条")
            notify.enqueue(conn, "preview.web_failed", "P1", 1, detail="第二条")

        # 1. 850003 触发同表熔断：只调用 1 次 wecom-cli，第 2 条回退 queued 且 attempts=0
        os.environ["STUB_MODE"] = "850003"
        self.stub_log.unlink(missing_ok=True)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        sends = [c for c in self._stub_calls() if c[:3] == ["message", "aibot", "send"]]
        self.assertEqual(len(sends), 1)
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT id, status, attempts, next_retry_at FROM notifications ORDER BY id"
            ).fetchall()
        self.assertEqual([r["status"] for r in rows], ["queued", "queued"])
        self.assertEqual([r["attempts"] for r in rows], [1, 0])
        self.assertTrue(all(r["next_retry_at"] for r in rows))

        # 2. 853004 即使 attempts 已达 3 次，24h 内仍不标 failed；超 24h 后标 failed
        os.environ["STUB_MODE"] = "853004"
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE notifications SET attempts=5, next_retry_at='' WHERE id=?",
                (rows[0]["id"],),
            )
            conn.execute(
                "UPDATE notifications SET next_retry_at='2099-01-01T00:00:00.000+00:00' WHERE id=?",
                (rows[1]["id"],),
            )
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        with db.connect() as conn:
            r0 = conn.execute(
                "SELECT status, attempts FROM notifications WHERE id=?",
                (rows[0]["id"],),
            ).fetchone()
        self.assertEqual(r0["status"], "queued")
        self.assertEqual(r0["attempts"], 6)

        old_stamp = (datetime.now(UTC) - timedelta(hours=25)).isoformat(
            timespec="milliseconds"
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE notifications SET created_at=?, next_retry_at='' WHERE id=?",
                (old_stamp, rows[0]["id"]),
            )
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        with db.connect() as conn:
            r0 = conn.execute(
                "SELECT status FROM notifications WHERE id=?", (rows[0]["id"],)
            ).fetchone()
        self.assertEqual(r0["status"], "failed")

        # 3. 45009 频控：保留 queued 并熔断同批剩余
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "merge.waiting", "P1", 1, detail="等待本地改动")
            conn.execute(
                "UPDATE notifications SET next_retry_at='' WHERE status='queued'"
            )
        os.environ["STUB_MODE"] = "45009"
        self.stub_log.unlink(missing_ok=True)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        sends = [c for c in self._stub_calls() if c[:3] == ["message", "aibot", "send"]]
        self.assertEqual(len(sends), 1)

        # 4. 853006 企业无权：立即标 failed 并熔断同批剩余
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE notifications SET next_retry_at='' WHERE status='queued'"
            )
        os.environ["STUB_MODE"] = "853006"
        self.stub_log.unlink(missing_ok=True)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        sends = [c for c in self._stub_calls() if c[:3] == ["message", "aibot", "send"]]
        self.assertEqual(len(sends), 1)
        with db.connect() as conn:
            statuses = [
                r["status"]
                for r in conn.execute(
                    "SELECT status FROM notifications ORDER BY id"
                ).fetchall()
            ]
        self.assertEqual(statuses, ["failed", "failed", "queued"])

    def test_drain_bounded_loop_picks_up_newly_enqueued(self):
        from unittest.mock import patch

        self.client.patch(
            "/api/notify",
            json={"enabled": True, "admin_wecom_userid": "woar_admin_001"},
        )
        self.client.post(
            "/api/projects/P1/bugs", json={"description": "派发期间新入队"}
        )
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.manual", "P1", 1, detail="第一条")

        real_send = notify._send_markdown
        added = False

        def send_and_enqueue(chat_id: str, content: str) -> None:
            nonlocal added
            real_send(chat_id, content)
            if not added:
                added = True
                with db.connect(write=True) as conn:
                    notify.enqueue(conn, "merge.waiting", "P1", 1, detail="第二条")

        with patch.object(notify, "_send_markdown", side_effect=send_and_enqueue):
            res = notify.drain()
        self.assertEqual(res, {"sent": 2, "failed": 0})

    def test_poll_bind_rollback_and_cli_runs_outside_write_lock(self):
        from unittest.mock import patch

        self.client.patch(
            "/api/notify",
            json={"enabled": True, "admin_wecom_userid": "woar_admin_001"},
        )
        # 验证 CLI 调用期间不持有 SQLite 写锁（并发写事务可立即提交）
        real_list = notify.list_sessions
        write_ok = False

        def list_while_writing():
            nonlocal write_ok
            with db.connect(write=True) as conn:
                db.save_setting(conn, "concurrent_probe", "ok")
            write_ok = True
            return real_list()

        with patch.object(notify, "list_sessions", side_effect=list_while_writing):
            started = self.client.post("/api/me/wecom/bind/start")
        self.assertEqual(started.status_code, 200)
        self.assertTrue(write_ok)
        bind_id = started.json()["bind_id"]

        # 发送验证码失败时回退占位，不提前置为 code_sent，后续重试可正常发码
        os.environ["STUB_NEW_SINGLE"] = "1"
        os.environ["STUB_MODE"] = "send_fail"
        failed_poll = self.client.post(f"/api/me/wecom/bind/{bind_id}/poll")
        self.assertEqual(failed_poll.status_code, 409)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT status, candidate_chat_id FROM wecom_binds WHERE id=?",
                (bind_id,),
            ).fetchone()
        self.assertEqual(row["status"], "waiting")
        self.assertEqual(row["candidate_chat_id"], "")

        os.environ["STUB_MODE"] = "ok"
        ok_poll = self.client.post(f"/api/me/wecom/bind/{bind_id}/poll")
        self.assertEqual(ok_poll.status_code, 200)
        self.assertEqual(ok_poll.json()["status"], "code_sent")

    def test_trusted_cli_paths_include_nvm_and_volta_installs(self):
        from unittest.mock import patch

        fake_home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        nvm_bin = fake_home / ".nvm/versions/node/v24.20.0/bin"
        nvm_bin.mkdir(parents=True)
        (nvm_bin / "node").write_text("#!/bin/sh\n")
        (nvm_bin / "node").chmod(0o755)
        (nvm_bin / "wecom-cli").write_text("#!/bin/sh\n")
        (nvm_bin / "wecom-cli").chmod(0o755)
        volta_bin = fake_home / ".volta/bin"
        volta_bin.mkdir(parents=True)
        (volta_bin / "wecom-cli").write_text("#!/bin/sh\n")
        (volta_bin / "wecom-cli").chmod(0o755)
        with patch.object(notify.Path, "home", return_value=fake_home):
            paths = notify._trusted_cli_paths()
        self.assertIn(nvm_bin / "wecom-cli", paths)
        self.assertIn(volta_bin / "wecom-cli", paths)


if __name__ == "__main__":
    unittest.main()
