import atexit
import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db, notify
from bugpilot.api import create_app


_STUB_SCRIPT = """import json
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
        print(json.dumps({"success": False}), file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"success": True}, ensure_ascii=False))
    sys.exit(0)
print(json.dumps({"ok": True}))
"""

_NOTIFY_REPO_TEMPLATE: tempfile.TemporaryDirectory[str] | None = None


def _notify_repo_template() -> Path:
    global _NOTIFY_REPO_TEMPLATE
    if _NOTIFY_REPO_TEMPLATE is None:
        template = tempfile.TemporaryDirectory(prefix="bugpilot-notify-tpl-")
        atexit.register(template.cleanup)
        tpl = Path(template.name).resolve() / "repo"
        tpl.mkdir()
        git_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tpl),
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
            "commit.gpgsign=false",
            "-c",
            "user.email=t@example.com",
            "-c",
            "user.name=Tester",
        ]
        subprocess.run(
            [*base_git, "init", "-q", "-b", "develop"],
            env=git_env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        (tpl / "README.md").write_text("hi\n", encoding="utf-8")
        subprocess.run([*base_git, "add", "."], env=git_env, check=True)
        subprocess.run(
            [*base_git, "commit", "-qm", "init"],
            env=git_env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        _NOTIFY_REPO_TEMPLATE = template
    return Path(_NOTIFY_REPO_TEMPLATE.name).resolve() / "repo"


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.repo = self.root / "repo"
        shutil.copytree(_notify_repo_template(), self.repo)

        self.stub_log = self.root / "stub.jsonl"
        self.stub_bin = self.root / "wecom-cli-stub"
        # Kernel shebangs cannot quote a Python path or hold arbitrarily long paths.
        self.stub_bin.with_suffix(".py").write_text(_STUB_SCRIPT, encoding="utf-8")
        self.stub_bin.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -S "$0.py" "$@"\n',
            encoding="utf-8",
        )
        self.stub_bin.chmod(stat.S_IRWXU)

        self.old_env = {
            k: os.environ.get(k)
            for k in (
                "BUGPILOT_HOME",
                "BUGPILOT_PREVIEWS",
                "BUGPILOT_WORKTREES",
                "BUGPILOT_CACHE",
                "BUGPILOT_WECOM_CLI",
                "BUGPILOT_NOTIFY_NO_WAKE",
                "BUGPILOT_PREVIEW_ID",
                "STUB_LOG",
                "STUB_MODE",
                "STUB_NEW_SINGLE",
            )
        }
        os.environ["BUGPILOT_HOME"] = str(self.home)
        os.environ["BUGPILOT_PREVIEWS"] = str(self.root / "previews")
        os.environ["BUGPILOT_WORKTREES"] = str(self.root / "worktrees")
        os.environ["BUGPILOT_CACHE"] = str(self.root / "cache")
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
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.manual", "P1", 1)
        self.stub_log.unlink(missing_ok=True)
        os.environ["BUGPILOT_PREVIEW_ID"] = "99"
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "bug.closed", "P1", 1), 0)
        with self.assertRaises(notify.NotifyError):
            notify.send_test("woar_member_001")
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        for send, args in (
            (notify._send_markdown, ("member", "stub")),
            (notify._send_image, ("member", "image")),
            (notify._upload_image, (qr_file,)),
            (notify._send_mail, (["member"], "stub", "stub")),
        ):
            with (
                self.subTest(send=send.__name__),
                self.assertRaises(notify.NotifyError),
            ):
                send(*args)
        self.assertEqual(self._stub_calls(), [])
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

    def test_recheck_after_claim_cancels_messages_and_shrinks_mail(self):
        uid = self._bound_reporter()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "bug.closed", "P1", 1)

        def revoke(table):
            with db.connect(write=True) as conn:
                if table == "notifications":
                    notify.set_enabled(conn, False)
                else:
                    notify.clear_user_wecom(conn, uid)

        delivery_row = notify._delivery_row

        def after_claim(conn, table, row_id, status):
            row = delivery_row(conn, table, row_id, status)
            if status == "queued" and row:
                db.on_commit(conn, lambda: revoke(table))
            return row

        with patch.object(notify, "_delivery_row", side_effect=after_claim):
            self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        self.assertEqual(self._chat_ids(), [])
        self.assertEqual(
            [m["to"]["userids"] for m in self._mail_payloads()], [["admin"]]
        )
        with db.connect() as conn:
            self.assertFalse(notify.status(conn, probe=False).last_attempt_at)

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

        # 发送失败进入重试，队列只保存脱敏原因与错误码（微信侧 2 条照常发出）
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
            self.assertNotIn("https://work.weixin.qq.com/stub", row["error"])
            self.assertNotIn("https://", row["error"])
        self.assertNotIn("https://", self.client.get("/api/notify/status").text)

        # UTF-8 截断不超 20480 字节
        long_text = "中" * 10000
        cut = notify._truncate_utf8(long_text)
        self.assertLessEqual(len(cut.encode("utf-8")), 20480)

    def test_cli_errors_on_either_stream_before_redaction(self):
        private = "private@example.org https://example.org/token " + "x" * 1200
        for code, body, daily in (
            (850003, {"errcode": 850003, "help_message": private}, False),
            (853004, {"errcode": 0, "error": {"code": "853004"}}, False),
            (93001, {"error": {"code": 93001, "message": private}}, False),
            (45009, {"errcode": "45009", "errmsg": private + "每日发送次数超限"}, True),
            (
                45009,
                {
                    "error": {
                        "code": 45009,
                        "message": "daily quota exceeded",
                        "retry_after": 7200,
                    }
                },
                True,
            ),
            (
                45009,
                {"error": {"code": 45009, "message": "api freq out of limit"}},
                False,
            ),
            (45009, {"errcode": 45009, "errmsg": "已超出日调用次数限制"}, True),
            (45009, {"errcode": 45009, "errmsg": "daily_limit_exceeded"}, True),
            (45009, {"errcode": 45009, "errmsg": "每日发送邮件数量达到限制"}, True),
            (
                45009,
                {"errcode": 45009, "errmsg": "freq limit: daily@example.org"},
                False,
            ),
        ):
            raw = "warning\n" + json.dumps(body) + "\n" + private
            for out, err in ((raw, ""), ("{}", raw), ("", '{"log":"info"}\n' + raw)):
                for rc in (0, 1):
                    proc = subprocess.CompletedProcess([], rc, out, err)
                    with (
                        self.subTest(code=code, rc=rc, stderr=bool(err)),
                        patch.object(notify.subprocess, "run", return_value=proc),
                    ):
                        with self.assertRaises(notify.NotifyError) as raised:
                            notify._send_markdown("member", "示例")
                        exc = raised.exception
                        self.assertEqual(exc.errcode, code)
                        self.assertEqual(exc.daily_limit, daily)
                        self.assertEqual(
                            exc.retry_after, body.get("error", {}).get("retry_after")
                        )
                        self.assertFalse(exc.unknown)
                        self.assertNotIn("example.org", str(exc))
                        self.assertLess(len(str(exc)), 100)

    def test_cli_combines_error_details_across_streams_and_layers(self):
        short = '{"errcode":45009,"errmsg":"api freq out of limit","retry_after":60}'
        daily = (
            '{"error":{"code":45009,"message":"每日发送次数超限","retry_after":7200}}'
        )
        for out, err, code in (
            (short, daily, 45009),
            (daily, short, 45009),
            (
                '{"errcode":45009}',
                '{"message":"每日发送次数超限","retry_after":7200}',
                45009,
            ),
            (
                '{"error":{"message":"daily quota exceeded","retry_after":7200}}',
                '{"errcode":45009}',
                45009,
            ),
            (
                "",
                '{"log":"info"}\n' + json.dumps({"error": {"code": 850003}}, indent=2),
                850003,
            ),
            ('{"errcode":1,"error":{"code":850003}}', "", 850003),
            ('{"errcode":1}', '{"error":{"code":"850003"}}', 850003),
            ('{"errcode":850003}', "[12:00:01] warning", 850003),
            ("", '[2026-12-30 12:00:00] warning\n{"error":{"code":850003}}', 850003),
            ("", '\x1b[31merror\x1b[0m {"errcode":850003}', 850003),
        ):
            proc = subprocess.CompletedProcess([], 1, out, err)
            with (
                self.subTest(out=out),
                patch.object(notify.subprocess, "run", return_value=proc),
            ):
                with self.assertRaises(notify.NotifyError) as raised:
                    notify._send_mail(["member"], "标题", "示例")
                exc = raised.exception
                self.assertEqual(exc.errcode, code)
                self.assertEqual(exc.daily_limit, code == 45009)
                self.assertEqual(exc.retry_after, 7200 if code == 45009 else None)

    def test_cli_requires_an_unambiguous_send_receipt(self):
        for send, args, receipt in (
            (notify._send_markdown, ("member", "示例"), '{"success":true}'),
            (notify._send_image, ("member", "media"), '{"success":true}'),
            (notify._send_mail, (["member"], "标题", "示例"), '{"mail_id":"m"}'),
        ):
            for out, rc, err in (
                ("", 0, ""),
                ("{}", 0, ""),
                ("invalid " + receipt, 0, ""),
                ('invalid {"success":false}', 0, ""),
                ('{"success":false,"errcode":true}', 0, ""),
                ('{"success":1,"mail_id":true}', 0, ""),
                ('{"success":"true","mail_id":" "}', 0, ""),
                (receipt, -9, ""),
                (receipt, 1, ""),
                (receipt, 0, '{"error":{"code":850003}}'),
                (
                    receipt,
                    0,
                    '{"log":"info"}\n'
                    + json.dumps({"error": {"code": 850003}}, indent=2),
                ),
                (receipt, 0, "DNS error: failed"),
                (receipt, 0, '{"success":"false"}'),
                ('{"mail_id":"m","success":"false"}', 0, ""),
                ('{"mail_id":"m"}', 0, '{"mail_id":"other"}'),
                (receipt, 0, '{"errcode":850003,"errcode":0}'),
                (
                    '{"log":"info"}\n' + json.dumps(json.loads(receipt), indent=2),
                    1,
                    '{"errcode":850003}',
                ),
                ('{"errcode":93001}', 1, '{"error":{"code":850003}}'),
                ('{"errcode":850003}', 0, '{"error":{"code":93001}}'),
                ('{"errcode":93001,"error":{"code":850003}}', 1, ""),
                ("", 1, json.dumps([{"error": {"code": 93001}}], indent=2)),
                (receipt, 0, '{"errcode":true}'),
                (receipt, 0, '{"error":{"code":"not-a-number"}}'),
                (receipt, 1, '{"errcode":45009}'),
                (receipt + '\n{"errcode":850003}', 0, ""),
                (receipt[:-1] + ',"errcode":850003}', 0, ""),
                (receipt[:-1] + ',"invalid":NaN}', 0, ""),
                (receipt[:-1] + ',"errcode":1,"errcode":0}', 0, ""),
                ("", 1, "send failed"),
                ("", 1, "消息正文含 DNS error: private@example.org"),
                ("", 1, '{"request":{"content":"getaddrinfo ENOTFOUND"}}'),
                ("", 1, "https://example.org/freq private@example.org"),
            ):
                proc = subprocess.CompletedProcess([], rc, out, err)
                with (
                    self.subTest(send=send.__name__, out=out, rc=rc),
                    patch.object(notify.subprocess, "run", return_value=proc),
                ):
                    with self.assertRaises(notify.NotifyError) as raised:
                        send(*args)
                    self.assertTrue(raised.exception.unknown)
                    self.assertNotIn("example.org", str(raised.exception))
            with (
                patch.object(
                    notify.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired(["private@example.org"], 20),
                ),
                self.assertRaises(notify.NotifyError) as raised,
            ):
                send(*args)
            self.assertTrue(raised.exception.unknown)
            self.assertNotIn("example.org", str(raised.exception))

    def test_cli_dns_failure_is_retryable_without_echoing_stderr(self):
        for rc, out, err in (
            (1, "", "DNS error: private@example.org"),
            (0, '{"errmsg":"DNS error: private@example.org"}', ""),
        ):
            proc = subprocess.CompletedProcess([], rc, out, err)
            with (
                patch.object(notify.subprocess, "run", return_value=proc),
                self.assertRaises(notify.NotifyError) as raised,
            ):
                notify._send_mail(["member"], "标题", "示例")
            self.assertFalse(raised.exception.unknown)
            self.assertIn("DNS", str(raised.exception))
            self.assertNotIn("example.org", str(raised.exception))

    def test_cli_auth_status_is_exact_and_private(self):
        for status in (
            "AUTHORIZED",
            "unauthorized",
            "not authorized",
            "authorized expired",
            "",
        ):
            with (
                self.subTest(status=status),
                patch.object(
                    notify,
                    "_run_cli",
                    side_effect=[
                        ({}, "wecom-cli 1.3.6 private@example.org"),
                        ({}, f"Status: {status}\nBot ID: private@example.org"),
                    ],
                ),
            ):
                ready, version, authorized, detail = notify.probe_cli()
                self.assertTrue(ready)
                self.assertIn("1.3.6", version)
                self.assertEqual(authorized, status == "AUTHORIZED")
                self.assertNotIn("example.org", version + detail)

        conflict = subprocess.CompletedProcess(
            [], 0, "Status: authorized", "Status: unauthorized"
        )
        with patch.object(notify.subprocess, "run", return_value=conflict):
            self.assertFalse(notify.probe_cli()[2])

    def test_bind_requires_a_valid_session_baseline(self):
        for raw in (
            "",
            "invalid",
            "{}",
            '{"sessions":null}',
            '{"sessions":[null]}',
            '{"sessions":[{"chat_id":"member"}]}',
            '{"sessions":[{"chat_id":"member","chat_type":"single"}]}',
            '{"success":false,"sessions":[]}',
        ):
            with (
                self.subTest(raw=raw),
                patch.object(
                    subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, raw, ""),
                ),
                self.assertRaises(notify.NotifyError),
            ):
                notify.start_bind(1)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM wecom_binds").fetchone()[0], 0
            )
        with patch.object(notify, "_run_cli", return_value=({"sessions": []}, "")):
            self.assertEqual(notify.list_sessions(), [])

    def test_bind_poll_ignores_stale_activity_and_expiry_during_lookup(self):
        from datetime import timedelta

        clock = self._delivery_clock()
        os.environ["STUB_NEW_SINGLE"] = "1"
        single = notify.list_sessions()[0]
        older = single.model_copy(update={"last_msg_time": "2026-12-22 15:29:00"})
        newer = single.model_copy(update={"last_msg_time": "2026-12-22 15:31:00"})
        with patch.object(notify, "list_sessions", return_value=[single, older]):
            started = self.client.post("/api/me/wecom/bind/start").json()
        url = f"/api/me/wecom/bind/{started['bind_id']}/poll"

        def slow_lookup():
            clock.now.return_value += timedelta(minutes=3)
            return [newer]

        with patch.object(notify, "_send_markdown") as send:
            with patch.object(
                notify, "_list_sessions_cached", return_value=[single, older]
            ):
                self.assertEqual(self.client.post(url).json()["status"], "waiting")
            with patch.object(notify, "_list_sessions_cached", return_value=[older]):
                self.assertEqual(self.client.post(url).json()["status"], "waiting")
            with patch.object(notify, "_list_sessions_cached", side_effect=slow_lookup):
                self.assertEqual(self.client.post(url).json()["status"], "expired")
            send.assert_not_called()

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

    def test_expiry_precedes_claim_retry_and_interrupted_delivery(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            for _ in range(3):
                notify.enqueue(conn, "repair.more", "P1", 1)
            for table in ("notifications", "mail_notifications"):
                conn.execute(
                    f"UPDATE {table} SET next_retry_at=?, attempts=1 WHERE id=2",
                    ((clock.now.return_value + timedelta(days=2)).isoformat(),),
                )
                conn.execute(
                    f"UPDATE {table} SET status='sending', attempts=1 WHERE id=3"
                )
        clock.now.return_value += timedelta(hours=24)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 6})
        self.assertEqual(self._stub_calls(), [])
        with db.connect() as conn:
            for table in ("notifications", "mail_notifications"):
                rows = conn.execute(
                    f"SELECT status, attempts, next_retry_at FROM {table} ORDER BY id"
                )
                self.assertEqual(
                    list(map(tuple, rows)), [("failed", n, "") for n in (0, 1, 1)]
                )
            status = notify.status(conn, probe=False)
            self.assertEqual(
                (status.last_attempt_at, status.mail_last_attempt_at), ("", "")
            )
            self.assertIn("24 小时", status.last_error)
            self.assertEqual(status.failed_24h, 3)

    def test_expiry_at_claim_commit_prevents_the_first_call(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
        clock.now.return_value += timedelta(days=1, milliseconds=-1)
        delivery_row = notify._delivery_row

        def expire():
            clock.now.return_value += timedelta(milliseconds=1)

        def after_claim(conn, table, row_id, status):
            row = delivery_row(conn, table, row_id, status)
            if status == "queued" and row:
                db.on_commit(conn, expire)
            return row

        with patch.object(notify, "_delivery_row", side_effect=after_claim):
            self.assertEqual(notify.drain(), {"sent": 0, "failed": 2})
        self.assertEqual(self._stub_calls(), [])
        with db.connect() as conn:
            self.assertFalse(notify.status(conn, probe=False).last_attempt_at)
            self.assertEqual(
                conn.execute("SELECT attempts FROM notifications").fetchone()[0], 0
            )

    def test_expiry_during_upload_and_before_next_send(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        qr = self.home / "wechat" / "qr.png"
        qr.write_bytes(b"stub")
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "preview.qr_ready", "P1", 1, image_path=qr)
            notify.enqueue(conn, "repair.manual", "P1", 1)

        def upload(_):
            clock.now.return_value += timedelta(hours=24)
            return "media"

        with patch.object(notify, "_upload_image", side_effect=upload) as upload_image:
            result = notify.drain()
        upload_image.assert_called_once()
        self.assertEqual(result, {"sent": 1, "failed": 4})
        self.assertEqual(self._chat_ids(), ["member"])
        self.assertEqual(self._mail_payloads(), [])
        with db.connect() as conn:
            self.assertEqual(
                [
                    r[0]
                    for r in conn.execute(
                        "SELECT status FROM notifications ORDER BY id"
                    )
                ],
                ["sent", "failed", "failed"],
            )

    def test_missing_image_and_upload_rejection_do_not_block_a_group(self):
        self._bound_reporter()
        qr = self.home / "wechat" / "qr.png"
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "active"})
        for missing in (True, False):
            qr.write_bytes(b"stub")
            with db.connect(write=True) as conn:
                notify.set_mail_enabled(conn, False)
                notify.enqueue(conn, "preview.qr_ready", "P1", 1, image_path=qr)
                conn.execute(
                    "DELETE FROM notifications WHERE msg_type!='image' OR chat_id!='active'"
                )
            if missing:
                qr.unlink()
            with patch.object(
                notify,
                "_upload_image",
                side_effect=notify.NotifyError("上传失败", errcode=93001),
            ) as upload:
                notify.drain()
            with db.connect() as conn:
                status = notify.status(conn, probe=False)
                self.assertFalse(status.group_warning)
                if missing:
                    upload.assert_not_called()
                    self.assertFalse(status.last_attempt_at)
                    self.assertEqual(
                        conn.execute("SELECT attempts FROM notifications").fetchone()[
                            0
                        ],
                        0,
                    )
                else:
                    upload.assert_called_once()
        self.assertEqual(self._stub_calls(), [])

    def test_migrate_delivery_state_once_and_keep_retry_visible(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        retry = (clock.now.return_value + timedelta(seconds=30)).isoformat(
            timespec="milliseconds"
        )
        with db.connect(write=True) as conn:
            for _ in range(2):
                notify.enqueue(conn, "repair.more", "P1", 1)
            conn.execute("ALTER TABLE project_notify DROP COLUMN group_rejected")
            for table in ("notifications", "mail_notifications"):
                conn.execute(f"ALTER TABLE {table} DROP COLUMN normal_failures")
                conn.execute(f"ALTER TABLE {table} DROP COLUMN failed_at")
                conn.execute(
                    f"UPDATE {table} SET next_retry_at=?,attempts=5 WHERE id=1",
                    (retry,),
                )
        with db.read_only(), db.connect() as conn:
            self.assertEqual(notify.status(conn, probe=False).next_retry_at, retry)
        db.setup()
        db.setup()
        with db.connect() as conn:
            st = notify.status(conn, probe=False)
            self.assertEqual((st.queued, st.mail_queued), (2, 2))
            self.assertEqual((st.next_retry_at, st.mail_next_retry_at), (retry, retry))
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})
        self.assertEqual(self._mail_rows()[0]["attempts"], 5)
        self.assertEqual(self._mail_rows()[0]["normal_failures"], 0)

    def test_delivery_interruption_never_replays_an_unconfirmed_send(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            for _ in range(2):
                notify.enqueue(conn, "repair.more", "P1", 1)
        with (
            patch.object(notify, "_send_markdown", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            notify.drain()
        db.setup()
        clock.now.return_value += timedelta(minutes=3)
        notify.drain()
        self.assertEqual(self._chat_ids(), ["member"])
        self.assertEqual(len(self._mail_payloads()), 2)
        with db.connect() as conn:
            first = conn.execute("SELECT * FROM notifications WHERE id=1").fetchone()
            self.assertEqual((first["status"], first["attempts"]), ("failed", 1))
            self.assertIn("未知", first["error"])
            self.assertIn("未知", notify.status(conn, probe=False).last_error)

    def test_unknown_receipts_stop_without_leaking_or_replaying(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
        secret = "private@example.invalid https://example.invalid/token"
        with patch.object(
            subprocess,
            "run",
            side_effect=[
                subprocess.CompletedProcess([], 0, "", secret),
                subprocess.CompletedProcess([], 0, "invalid", secret),
            ],
        ) as run:
            self.assertEqual(notify.drain(), {"sent": 0, "failed": 2})
        self.assertEqual(run.call_count, 2)
        clock.now.return_value += timedelta(minutes=20)
        db.setup()
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        self.assertEqual(self._stub_calls(), [])
        with db.connect() as conn:
            status = notify.status(conn, probe=False)
            for prefix in ("", "mail_"):
                self.assertEqual(getattr(status, prefix + "failed_24h"), 1)
                self.assertIn("未知", getattr(status, prefix + "last_error"))
                self.assertTrue(getattr(status, prefix + "last_attempt_at"))
                self.assertFalse(getattr(status, prefix + "last_success_at"))
                self.assertFalse(getattr(status, prefix + "next_retry_at"))
            self.assertNotIn("example.invalid", status.model_dump_json())
            self.assertNotIn("example.invalid", " ".join(conn.iterdump()))

    def test_diagnostics_track_real_attempts_and_hide_legacy_errors(self):
        from argparse import Namespace
        from contextlib import redirect_stdout
        from datetime import timedelta
        from io import StringIO
        from unittest.mock import Mock

        from bugpilot import __main__ as cli

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
            notify.enqueue(conn, "repair.more", "P1", 1)
            conn.execute(
                "UPDATE notifications SET status='sent',sent_at='bad@example.invalid' WHERE id=2"
            )
            conn.execute(
                "UPDATE mail_notifications SET next_retry_at='https://example.invalid/token' WHERE id=2"
            )
            conn.execute(
                "UPDATE notifications SET error='https://example.invalid/private'"
            )
            self.assertNotIn(
                "example.invalid", notify.status(conn, probe=False).model_dump_json()
            )
            conn.execute("DELETE FROM mail_notifications WHERE id=2")
        with patch.object(
            notify,
            "_send_mail",
            side_effect=notify.NotifyError("private@example.invalid", errcode=850003),
        ):
            self.assertEqual(notify.drain(), {"sent": 1, "failed": 1})
        attempted = db.now()
        clock.now.return_value += timedelta(seconds=1)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        result = self.client.get("/api/notify/status").json()
        self.assertEqual(result["last_success_at"], attempted)
        self.assertEqual(result["mail_last_attempt_at"], attempted)
        self.assertEqual(result["mail_last_failure_at"], attempted)
        self.assertIn("850003", result["mail_last_error"])
        self.assertNotIn("example.invalid", json.dumps(result))
        self.assertEqual(result["mail_queued"], 1)
        self.assertTrue(result["mail_next_retry_at"])
        out = StringIO()
        with redirect_stdout(out):
            cli._run_notify_cli(Namespace(notify_action="status"), Mock())
        self.assertIn("850003", out.getvalue())
        self.assertNotIn("example.invalid", out.getvalue())
        self.assertNotIn("admin", out.getvalue())
        clock.now.return_value += timedelta(minutes=15)
        self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        with db.connect() as conn:
            st = notify.status(conn, probe=False)
            self.assertEqual(st.mail_last_attempt_at, db.now())
            self.assertEqual(st.mail_last_success_at, db.now())
            self.assertEqual(st.mail_last_failure_at, attempted)
            self.assertEqual((st.mail_next_retry_at, st.mail_cooldown_reason), ("", ""))

    def test_channel_errors_circuit_breaker_and_ttl(self):
        from datetime import UTC, datetime, timedelta

        clock = self._delivery_clock()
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
        clock.now.return_value += timedelta(minutes=15)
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
        clock.now.return_value += timedelta(minutes=15)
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
        clock.now.return_value += timedelta(minutes=1)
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

    def _delivery_clock(self):
        from datetime import UTC, datetime

        clock = self.enterContext(patch.object(notify, "datetime", wraps=datetime))
        clock.now.return_value = datetime.now(UTC).replace(microsecond=0)
        self.enterContext(patch.object(db, "datetime", clock))
        return clock

    def test_channel_cooldown_covers_next_batch_new_events_and_restart(self):
        import fcntl
        import sys
        from datetime import timedelta
        from bugpilot import worker

        self._bound_reporter()
        with db.connect(write=True) as conn:
            notify.set_mail_enabled(conn, False)
            for _ in range(51):
                self.assertEqual(notify.enqueue(conn, "repair.manual", "P1", 1), 1)
        os.environ["STUB_MODE"] = "850003"
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
        self.assertEqual(self._chat_ids(), ["admin"])

        # 新进程仅继承临时数据目录与假 CLI，第 51 条和新消息都必须遵守冷却。
        with db.connect(write=True) as conn:
            notify.set_mail_enabled(conn, True)
            self.assertEqual(notify.enqueue(conn, "repair.more", "P1", 1), 2)
        subprocess.run(
            [
                sys.executable,
                "-c",
                "from bugpilot import db, notify; db.setup(); notify.drain()",
            ],
            cwd=self.root,
            env={
                "HOME": str(self.root),
                "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
                "PYTHONPATH": str(Path(notify.__file__).resolve().parents[1]),
                "BUGPILOT_HOME": str(self.home),
                "BUGPILOT_WECOM_CLI": str(self.stub_bin),
                "BUGPILOT_NOTIFY_NO_WAKE": "1",
                "STUB_LOG": str(self.stub_log),
            },
            check=True,
            timeout=20,
        )
        # 下一分钟定时兜底仍执行派发，不启动预览、证书维护、合入或修复。
        clock = self._delivery_clock()
        clock.now.return_value += timedelta(minutes=1)
        with (
            (self.home / "worker.lock").open("a") as lock,
            patch.object(worker.wechat, "tick"),
            patch.object(worker.android, "tick"),
            patch.object(worker.ios, "tick"),
            patch.object(worker.domain, "maintain_if_needed"),
            patch.object(worker, "drain_merges", return_value=[]),
            patch.object(notify, "drain", wraps=notify.drain) as drain,
        ):
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(worker.run(scheduled=True), [])
            drain.assert_called_once()
        self.assertEqual(self._chat_ids(), ["admin"])
        self.assertEqual(
            [p["to"] for p in self._mail_payloads()], [{"userids": ["member"]}]
        )
        with db.connect() as conn:
            attempts = conn.execute(
                "SELECT attempts FROM notifications WHERE status='queued' ORDER BY id"
            )
            self.assertEqual([r[0] for r in attempts], [1] + [0] * 51)

    def test_daily_mail_quota_and_short_message_limit_are_independent(self):
        from datetime import datetime, timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
        short = json.dumps({"errcode": 45009, "errmsg": "api freq out of limit"})
        daily = json.dumps({"error": {"code": 45009, "message": "每日发送次数超限"}})
        with patch.object(
            subprocess,
            "run",
            side_effect=[
                subprocess.CompletedProcess([], 0, short, ""),
                subprocess.CompletedProcess([], 1, "", daily),
            ],
        ):
            self.assertEqual(notify.drain(), {"sent": 0, "failed": 2})
        with db.connect() as conn:
            status = notify.status(conn, probe=False)
        now = clock.now.return_value
        self.assertTrue(status.next_retry_at)
        self.assertEqual(
            datetime.fromisoformat(status.next_retry_at), now + timedelta(minutes=1)
        )
        self.assertIn("日", status.mail_cooldown_reason)
        retry = datetime.fromisoformat(status.mail_next_retry_at)
        self.assertGreater(retry, now + timedelta(minutes=15))
        self.assertLess(retry, now + timedelta(hours=24))

        clock.now.return_value += timedelta(seconds=61)
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.more", "P1", 1)
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})
        self.assertEqual(self._chat_ids(), ["member", "member"])
        self.assertEqual(self._mail_payloads(), [])
        clock.now.return_value = retry
        self.assertEqual(notify.drain(), {"sent": 2, "failed": 0})
        self.assertEqual(len(self._mail_payloads()), 2)

    def test_status_uses_first_eligible_row_during_cooldown(self):
        from datetime import timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        deadline = (clock.now.return_value + timedelta(minutes=1)).isoformat(
            timespec="milliseconds"
        )
        later = (clock.now.return_value + timedelta(minutes=2)).isoformat(
            timespec="milliseconds"
        )
        with db.connect(write=True) as conn:
            notify.enqueue(conn, "repair.manual", "P1", 1)
            for table in ("notifications", "mail_notifications"):
                conn.execute(f"UPDATE {table} SET next_retry_at=?", (later,))
                db.save_setting(conn, f"{table}:cooldown_until", deadline)
                db.save_setting(conn, f"{table}:cooldown_reason", "短时频控")
            notify.enqueue(conn, "repair.more", "P1", 1)
            status = notify.status(conn, probe=False)
            self.assertEqual(
                (status.next_retry_at, status.mail_next_retry_at), (deadline, deadline)
            )
            notify.set_enabled(conn, False)
            status = notify.status(conn, probe=False)
            self.assertEqual((status.next_retry_at, status.cooldown_reason), ("", ""))
            notify.set_enabled(conn, True)
            notify.enqueue(conn, "repair.more", "P1", 1)
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        clock.now.return_value += timedelta(minutes=1)
        self.assertEqual(notify.drain(), {"sent": 3, "failed": 0})
        self.assertEqual(self._chat_ids(), ["member"])

    def test_group_denial_is_scoped_and_old_messages_never_move(self):
        self._bound_reporter()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(id,name,root,access,repos) "
                "VALUES('P2','另一项目',?,'lan','[]')",
                (str(self.root / "other"),),
            )
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                "priority,module,device,version,steps,expected,created_at,updated_at) "
                "SELECT 'P2',1,id,name,'另一问题',1,'','','','','',?,? FROM users WHERE admin=1",
                (db.now(), db.now()),
            )
            conn.execute(
                "INSERT INTO project_notify(project_id,wecom_chatid) "
                "VALUES('P1','removed'),('P2','active')"
            )
            for pid in ("P1", "P1", "P2"):
                self.assertEqual(notify.enqueue(conn, "repair.more", pid, 1), 3)

        denied = 0
        run_stub = subprocess.run

        def send(args, **kwargs):
            nonlocal denied
            if args[1] == "message" and json.loads(args[-1])["chat_id"] == "removed":
                denied += 1
                error = json.dumps({"error": {"code": 93001, "message": "拒绝发送"}})
                return subprocess.CompletedProcess(args, 1, "", error)
            return run_stub(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=send):
            notify.drain()
            response = self.client.patch(
                "/api/projects/P1",
                json={"wecom_chatid": "removed", "notify_events": ["repair.more"]},
            )
            self.assertEqual(response.status_code, 200)
            with db.connect(write=True) as conn:
                self.assertEqual(notify._project_notify(conn, "P1")[0], "removed")
                status = notify.status(conn, probe=False)
                notify.enqueue(conn, "repair.more", "P1", 1)
            notify.drain()
        self.assertEqual(denied, 1)
        self.assertIn("93001", status.last_error)
        self.assertIn("群", status.group_warning)
        self.assertNotIn("removed", status.group_warning)
        self.assertEqual(
            self._chat_ids(), ["member", "member", "admin", "active", "member"]
        )
        self.assertEqual(len(self._mail_payloads()), 4)
        with db.connect() as conn:
            self.assertFalse(
                conn.execute(
                    "SELECT 1 FROM notifications WHERE chat_id='removed' "
                    "AND status IN ('queued','sending')"
                ).fetchone()
            )
        self.client.patch("/api/projects/P1", json={"wecom_chatid": "replacement"})
        self.assertEqual(notify.drain(), {"sent": 0, "failed": 0})
        with db.connect(write=True) as conn:
            self.assertFalse(notify.status(conn, probe=False).group_warning)
            self.assertEqual(notify.enqueue(conn, "repair.more", "P1", 1), 3)
        self.assertEqual(notify.drain(), {"sent": 3, "failed": 0})
        self.assertEqual(self._chat_ids().count("replacement"), 1)

    def test_group_denial_survives_event_cancellation_during_send(self):
        self._bound_reporter()
        with db.connect(write=True) as conn:
            notify.set_project_notify(conn, "P1", "group", "项目群")
            for event in ("repair.more", "bug.closed"):
                notify.enqueue(conn, event, "P1", 1)

        denied = []

        def send(chat, _):
            if chat == "group":
                denied.append(chat)
                with db.connect(write=True) as conn:
                    notify.set_project_notify(
                        conn, "P1", "group", "改名", '["bug.closed"]'
                    )
                raise notify.NotifyError("拒收", errcode=93001)

        with patch.object(notify, "_send_markdown", side_effect=send):
            notify.drain()
        self.assertEqual(denied, ["group"])
        with db.connect() as conn:
            self.assertTrue(notify.status(conn, probe=False).group_warning)

    def test_channel_backoff_does_not_spend_dns_retries(self):
        from datetime import datetime, timedelta

        self._bound_reporter()
        clock = self._delivery_clock()
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, False)
            notify.enqueue(conn, "repair.more", "P1", 1)
        os.environ["STUB_MODE"] = "850003"
        for _ in range(4):
            self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
            clock.now.return_value += timedelta(minutes=15)
        os.environ["STUB_MODE"] = "ok"
        dns = subprocess.CompletedProcess(
            [], 1, "", "getaddrinfo ENOTFOUND mail.invalid"
        )
        with patch.object(subprocess, "run", return_value=dns):
            for seconds in (30, 120):
                self.assertEqual(notify.drain(), {"sent": 0, "failed": 1})
                row = self._mail_rows()[0]
                self.assertEqual(row["status"], "queued")
                self.assertIn("DNS", row["error"])
                clock.now.return_value += timedelta(seconds=seconds)
                self.assertEqual(
                    datetime.fromisoformat(row["next_retry_at"]), clock.now.return_value
                )
        self.assertEqual(notify.drain(), {"sent": 1, "failed": 0})
        self.assertEqual(self._mail_rows()[0]["attempts"], 7)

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

    def test_poll_bind_stops_automatic_retry_after_explicit_refusal(self):
        for code in (850003, 853006, 45009, 93001):
            os.environ["STUB_NEW_SINGLE"] = "0"
            bind_id = self.client.post("/api/me/wecom/bind/start").json()["bind_id"]
            os.environ["STUB_NEW_SINGLE"] = "1"
            url = f"/api/me/wecom/bind/{bind_id}/poll"
            with (
                self.subTest(code=code),
                patch.object(
                    notify,
                    "_send_markdown",
                    side_effect=notify.NotifyError("private@example.org", errcode=code),
                ) as send,
            ):
                for _ in range(2):
                    res = self.client.post(url)
                    self.assertEqual(res.json().get("status"), "expired")
                    self.assertNotIn("private@example.org", res.text)
                send.assert_called_once()

    def test_poll_bind_unknown_does_not_send_a_second_code(self):
        bind_id = self.client.post("/api/me/wecom/bind/start").json()["bind_id"]
        os.environ["STUB_NEW_SINGLE"] = "1"
        with (
            patch.object(
                notify,
                "_send_markdown",
                side_effect=notify.NotifyError("未知", unknown=True),
            ) as send,
            patch.object(notify.secrets, "randbelow", return_value=123456),
        ):
            url = f"/api/me/wecom/bind/{bind_id}"
            poll = self.client.post(f"{url}/poll").json()
            self.assertEqual(poll["status"], "code_sent")
            self.assertIn("未确认", poll["detail"])
            self.assertEqual(
                self.client.post(f"{url}/poll").json()["status"], "code_sent"
            )
            send.assert_called_once()
        verified = self.client.post(f"{url}/verify", json={"code": "123456"})
        self.assertTrue(verified.json()["bound"])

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

    def test_bot_qr_accepts_over_200kb_png_and_rejects_decompression_bomb(self):
        import io
        from unittest.mock import patch
        from PIL import Image

        # 构造 >200 KB 的随机噪点 PNG，验证中间件与 encode_bot_qr 均放行
        raw_pixels = os.urandom(320 * 320 * 3)
        img = Image.frombytes("RGB", (320, 320), raw_pixels)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        payload = buf.getvalue()
        self.assertGreater(len(payload), 200_000)

        res = self.client.put(
            "/api/notify/bot-qr",
            files={"file": ("qr.png", payload, "image/png")},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertTrue(notify.bot_qr_path() is not None)

        # 解压炸弹应返回 400 而非未捕获 500
        with patch.object(
            notify.Image,
            "open",
            side_effect=Image.DecompressionBombError("bomb"),
        ):
            bad = self.client.put(
                "/api/notify/bot-qr",
                files={"file": ("bomb.png", b"fake", "image/png")},
            )
        self.assertEqual(bad.status_code, 400, bad.text)


if __name__ == "__main__":
    unittest.main()
