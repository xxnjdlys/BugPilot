import json
import os
import sqlite3
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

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

        # 管理员确认关闭：操作者本人不收，邮件只发给提报人
        with db.connect(write=True) as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            inserted = notify.enqueue(
                conn, "bug.closed", "P1", bug["number"], actor_id=admin_id
            )
        self.assertEqual(inserted, 3)
        self.assertEqual(
            [json.loads(row["recipients"]) for row in self._mail_rows()[1:]],
            [["woar_member_001"]],
        )

        # 企业微信总开关关闭时，邮件仍按同一时机发送
        self.client.patch("/api/notify", json={"enabled": False})
        with db.connect(write=True) as conn:
            self.assertEqual(
                notify.enqueue(conn, "repair.more", "P1", bug["number"]), 1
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
