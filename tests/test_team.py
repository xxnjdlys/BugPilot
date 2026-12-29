import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db, notify
from bugpilot.api import create_app
from bugpilot.models import Cloudflare


class TeamTest(unittest.TestCase):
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
        self.login(self.admin, db.admin_code())
        with db.connect(write=True) as conn:
            for pid in ("A", "B", "C"):
                repo = dict(
                    path="/test/" + pid,
                    name=pid,
                    branch="main",
                    stack="Python",
                    checks=[],
                    blockers=[],
                    guides=[],
                    managers=[],
                )
                conn.execute(
                    "INSERT INTO projects(id,name,access,root,repos) VALUES(?,?,'lan',?,?)",
                    (pid, pid, repo["path"], json.dumps([repo])),
                )

    def client(self):
        return self.enterContext(TestClient(self.app, base_url="http://127.0.0.1"))

    def login(self, client, code):
        result = client.post("/api/login", json={"code": code})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def invite(self, pid, name="成员", email=""):
        result = self.admin.post(
            f"/api/projects/{pid}/members", json={"name": name, "email": email}
        )
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def team_invite(self, **body):
        result = self.admin.post("/api/team/members", json={"name": "张三", **body})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def visible(self, client):
        return [p["id"] for p in client.get("/api/projects").json()]

    def team(self):
        rows = self.admin.get("/api/team/members").json()
        return [(row["id"], row["name"], row["projects"]) for row in rows]

    def test_upgrade_merges_same_email_identities(self):
        people = [
            ("yds", "yds@example.org", "c1"),
            ("于大双", "yds@example.org", "c2"),
            ("无邮箱甲", "", "c3"),
            ("无邮箱乙", "", "c4"),
            ("已绑甲", "c@example.org", "c5"),
            ("已绑乙", "c@example.org", "c6"),
        ]
        ids = {}
        with db.connect(write=True) as conn:
            for name, email, code in people:
                ids[code] = conn.execute(
                    "INSERT INTO users(name,email,code_hash,code) VALUES(?,?,?,?)",
                    (name, email, db.digest(code), code),
                ).lastrowid
            conn.executemany(
                "INSERT INTO members VALUES(?,?)",
                [
                    ("A", ids["c1"]),
                    ("B", ids["c2"]),
                    ("A", ids["c5"]),
                    ("B", ids["c6"]),
                ],
            )
            conn.executemany(
                "INSERT INTO user_wecom VALUES(?,?,?)",
                [
                    (ids["c2"], "wm2", "王二"),
                    (ids["c5"], "wm5", "赵五"),
                    (ids["c6"], "wm6", "赵六"),
                ],
            )
            conn.execute(
                "INSERT INTO sessions VALUES(?,?,?,?)",
                (db.digest("s2"), ids["c2"], "lan", 2**40),
            )
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,device,version,steps,expected,created_at,updated_at) "
                "VALUES('B',1,?,'于大双','登录失败',2,'登录','手机','1.0','打开','报错','t','t')",
                (ids["c2"],),
            )
            for pid in ("A", "B"):
                rid = conn.execute(
                    "INSERT INTO runs(project_id,stage,result,started_at,heartbeat,branch) "
                    "VALUES(?,'build','ready','t',0,'main')",
                    (pid,),
                ).lastrowid
                for owner in (ids["c1"], ids["c2"]):
                    token = db.digest(f"{pid}-{owner}")
                    conn.execute(
                        "INSERT INTO install_tokens VALUES(?,?,NULL,'ios',?,?,'t','z')",
                        (token, pid, rid, owner),
                    )
                    conn.execute(
                        "INSERT INTO ipa_ota_tokens VALUES(?,?,?,?,'t','z')",
                        (token, rid, pid, owner),
                    )
        db.setup()
        keep, gone = ids["c1"], ids["c2"]
        with db.connect() as conn:
            for table in ("install_tokens", "ipa_ota_tokens"):
                self.assertEqual(
                    [
                        tuple(r)
                        for r in conn.execute(f"SELECT project_id,user_id FROM {table}")
                    ],
                    [("A", keep)],
                )
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(
                [
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM users WHERE email='yds@example.org'"
                    )
                ],
                [keep],
            )
            self.assertEqual(
                {
                    row[0]
                    for row in conn.execute(
                        "SELECT project_id FROM members WHERE user_id=?", (keep,)
                    )
                },
                {"A", "B"},
            )
            self.assertEqual(
                conn.execute("SELECT reporter_id FROM bugs").fetchone()[0], keep
            )
            self.assertEqual(
                tuple(
                    conn.execute(
                        "SELECT wecom_userid, wecom_name FROM user_wecom WHERE user_id=?",
                        (keep,),
                    ).fetchone()
                ),
                ("wm2", "王二"),
            )
            # 保留的身份已有企业微信绑定时，不被被并身份的绑定覆盖。
            self.assertEqual(
                conn.execute(
                    "SELECT wecom_userid FROM user_wecom WHERE user_id=?", (ids["c5"],)
                ).fetchone()[0],
                "wm5",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM users WHERE email='c@example.org'"
                ).fetchone()[0],
                1,
            )
            # 没有邮箱的身份无法识别是否同一个人，保持原样。
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM users WHERE email='' AND admin=0"
                ).fetchone()[0],
                2,
            )
            for table, column in (
                ("sessions", "user_id"),
                ("user_wecom", "user_id"),
                ("members", "user_id"),
                ("users", "id"),
            ):
                self.assertIsNone(
                    conn.execute(
                        f"SELECT 1 FROM {table} WHERE {column}=?", (gone,)
                    ).fetchone()
                )
            self.assertEqual(
                conn.execute("SELECT count(*) FROM users").fetchone()[0], 5
            )
        # 再升级一次不再改动任何数据。
        db.setup()
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM users").fetchone()[0], 5
            )

    def test_project_invite_shares_one_identity_across_projects(self):
        first = self.invite("A", "张三", "Zhang@Example.org")
        again = self.invite("B", "张三丰", "zhang@example.org")
        self.assertEqual(again["code"], first["code"])
        uid = self.admin.get("/api/projects/B/members").json()[0]["id"]
        member = self.client()
        self.assertEqual(self.login(member, first["code"])["id"], uid)
        self.assertEqual(self.visible(member), ["A", "B"])
        self.assertEqual(
            [
                (row["id"], row["name"])
                for row in self.admin.get("/api/projects/B/members").json()
            ],
            [(uid, "张三")],
        )
        # 重复邀请同一项目不报错，仍共用这一份身份。
        self.assertEqual(
            self.invite("B", "张三", "zhang@example.org")["code"], first["code"]
        )
        self.assertEqual(len(self.admin.get("/api/projects/B/members").json()), 1)
        # 不填邮箱无法识别是否同一个人，仍各建一份身份。
        self.assertNotEqual(
            self.invite("A", "李四")["code"], self.invite("B", "李四")["code"]
        )

    def test_members_cannot_manage_the_team(self):
        member = self.client()
        self.login(member, self.invite("A", "m@example.org")["code"])
        self.assertEqual(member.get("/api/team/members").status_code, 403)
        self.assertEqual(
            member.post(
                "/api/team/members", json={"name": "x", "projects": ["A"]}
            ).status_code,
            403,
        )
        self.assertEqual(
            member.put(
                "/api/team/members/1/projects", json={"projects": ["A"]}
            ).status_code,
            403,
        )
        self.assertEqual(member.delete("/api/team/members/1").status_code, 403)
        self.assertEqual(member.get("/api/team/members/1/code").status_code, 403)
        self.assertEqual(member.post("/api/team/members/1/code").status_code, 403)
        self.assertEqual(self.client().get("/api/team/members").status_code, 401)

    def test_project_reinvite_rotates_code_after_last_grant_was_removed(self):
        email = "retired@example.org"
        code = self.invite("A", email=email)["code"]
        member = self.client()
        uid = self.login(member, code)["id"]
        member.post("/api/projects/A/bugs", json={"description": "保留历史提报身份"})
        self.assertEqual(self.admin.delete(f"/api/team/members/{uid}").status_code, 200)
        fresh = self.invite("B", email=email)["code"]
        self.assertEqual(
            member.post("/api/login", json={"code": code}).status_code, 401
        )
        self.assertEqual(
            member.post(
                "/api/mcp",
                headers={"Authorization": f"Bearer {code}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            ).status_code,
            401,
        )
        self.assertEqual(self.login(member, fresh)["id"], uid)
        self.assertEqual(self.visible(member), ["B"])

    def test_team_invite_grants_code_and_remove(self):
        self.assertEqual(self.team(), [])
        rejected = self.admin.post(
            "/api/team/members", json={"name": "张三", "projects": []}
        )
        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(
            self.admin.post(
                "/api/team/members", json={"name": "张三", "projects": ["A", "X"]}
            ).status_code,
            404,
        )

        data = self.team_invite(email="Zhang@Example.org", projects=["B", "A", "B"])
        code = data["code"]
        self.assertTrue(code)
        member = self.client()
        uid = self.login(member, code)["id"]
        self.assertEqual(self.visible(member), ["A", "B"])
        self.assertEqual(self.team(), [(uid, "张三", ["A", "B"])])
        self.assertEqual(
            [row["id"] for row in self.admin.get("/api/projects/A/members").json()],
            [uid],
        )
        self.assertEqual(
            self.admin.get("/api/team/members").json()[0]["email"], "zhang@example.org"
        )
        # 已在团队里的邮箱不能重复邀请。
        self.assertEqual(
            self.admin.post(
                "/api/team/members",
                json={"name": "张三", "email": "zhang@example.org", "projects": ["C"]},
            ).status_code,
            409,
        )

        # 保存授权：收回项目后旧会话失效，重新登录只看得到新的范围。
        path = f"/api/team/members/{uid}/projects"
        saved = self.admin.put(path, json={"projects": ["C"]})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["projects"], ["C"])
        self.assertEqual(member.get("/api/projects").status_code, 401)
        self.login(member, code)
        self.assertEqual(self.visible(member), ["C"])
        # 只新增授权时成员不下线。
        self.admin.put(path, json={"projects": ["C", "A"]})
        self.assertEqual(self.visible(member), ["A", "C"])
        self.assertEqual(
            self.admin.put(path, json={"projects": ["X"]}).status_code, 404
        )
        self.assertEqual(
            self.admin.put(
                "/api/team/members/999/projects", json={"projects": ["A"]}
            ).status_code,
            404,
        )

        # 邀请码可随时读取；重置后旧码与会话一起失效。
        code_path = f"/api/team/members/{uid}/code"
        self.assertEqual(self.admin.get(code_path).json()["code"], code)
        fresh = self.admin.post(code_path).json()["code"]
        self.assertNotEqual(fresh, code)
        self.assertEqual(self.admin.get(code_path).json()["code"], fresh)
        self.assertEqual(member.get("/api/projects").status_code, 401)
        self.assertEqual(
            self.client().post("/api/login", json={"code": code}).status_code, 401
        )
        self.login(member, fresh)
        self.assertEqual(self.visible(member), ["A", "C"])
        admin_id = self.admin.get("/api/me").json()["id"]
        self.assertEqual(
            self.admin.get(f"/api/team/members/{admin_id}/code").status_code, 404
        )

        # 移除后退出名单且无法登录；被提报记录引用的身份保留，同邮箱再次受邀时沿用。
        number = member.post(
            "/api/projects/A/bugs", json={"description": "提报"}
        ).json()["number"]
        self.assertEqual(self.admin.delete(f"/api/team/members/{uid}").status_code, 200)
        self.assertEqual(self.team(), [])
        self.assertEqual(member.get("/api/projects").status_code, 401)
        self.assertEqual(self.admin.delete(f"/api/team/members/{uid}").status_code, 404)
        with db.connect() as conn:
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone()
            )
        again = self.team_invite(
            name="张三丰", email="zhang@example.org", projects=["B"]
        )
        rejoined = self.client()
        self.assertEqual(self.login(rejoined, again["code"])["id"], uid)
        self.assertNotEqual(again["code"], fresh)
        self.assertEqual(self.visible(rejoined), ["B"])
        self.assertEqual(
            self.admin.get(f"/api/projects/A/bugs/{number}").json()["bug"][
                "reporter_id"
            ],
            uid,
        )

        # 没有提报记录的成员，移除后身份一并删除。
        plain_uid = self.login(self.client(), self.team_invite(projects=["B"])["code"])[
            "id"
        ]
        self.assertEqual(
            self.team(), [(uid, "张三丰", ["B"]), (plain_uid, "张三", ["B"])]
        )
        self.admin.delete(f"/api/team/members/{plain_uid}")
        self.assertEqual(self.team(), [(uid, "张三丰", ["B"])])
        with db.connect() as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM users WHERE id=?", (plain_uid,)).fetchone()
            )

    def test_team_invite_syncs_email_only_for_external_projects(self):
        cf = Cloudflare(
            team="sample",
            aud="b" * 64,
            hostname="bugpilot-123456abcdef.test.workers.dev",
            admin_email="admin@example.org",
        )
        sync = self.enterContext(patch("bugpilot.site.allow_member"))
        with db.connect(write=True) as conn:
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
            db.save_setting(conn, "site_host", cf.hostname)
            conn.execute("UPDATE projects SET access='both' WHERE id='B'")
        # 只选局域网项目或没填邮箱时不需要同步，响应里也不带同步状态。
        self.assertNotIn(
            "access_sync", self.team_invite(email="a@example.org", projects=["A"])
        )
        self.assertNotIn("access_sync", self.team_invite(projects=["B"]))
        sync.assert_not_called()
        synced = self.team_invite(email="B@Example.org", projects=["A", "B"])
        self.assertEqual(synced["access_sync"], "synced")
        sync.assert_called_once_with(cf, "b@example.org")
        self.assertEqual(
            self.admin.get("/api/team/members").json()[-1]["email"], "b@example.org"
        )
        sync.side_effect = RuntimeError("private-fixture")
        failed = self.admin.post(
            "/api/team/members",
            json={"name": "张三", "email": "c@example.org", "projects": ["B"]},
        )
        self.assertEqual(failed.status_code, 200)
        self.assertEqual(failed.json()["access_sync"], "failed")
        self.assertNotIn("private-fixture", failed.text)
        self.assertEqual(
            self.login(self.client(), failed.json()["code"])["name"], "张三"
        )

    def test_notification_grants_do_not_follow_historical_reporter_on_reinvite(self):
        member = self.client()
        email = "member@example.org"
        code = self.team_invite(email=email, projects=["A", "B"])["code"]
        uid = self.login(member, code)["id"]
        for pid in ("A", "B"):
            member.post(f"/api/projects/{pid}/bugs", json={"description": pid})
        with db.connect(write=True) as conn:
            notify.set_enabled(conn, True)
            notify.set_mail_enabled(conn, True)
            conn.execute("INSERT INTO user_wecom VALUES(?, 'member', '')", (uid,))
            for pid in ("A", "B"):
                self.assertEqual(notify.enqueue(conn, "repair.more", pid, 1), 2)

        def pending():
            with db.connect() as conn:
                return [
                    [
                        r[0]
                        for r in conn.execute(
                            f"SELECT project_id FROM {table} WHERE status IN ('queued','sending') ORDER BY id"
                        )
                    ]
                    for table in ("notifications", "mail_notifications")
                ]

        path = f"/api/team/members/{uid}"
        self.assertEqual(
            self.admin.put(path + "/projects", json={"projects": ["B"]}).status_code,
            200,
        )
        self.assertEqual(pending(), [["B"], ["B"]])
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "repair.more", "A", 1), 0)
        self.invite("A", email=email)
        self.assertEqual(pending(), [["B"], ["B"]])
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "repair.more", "A", 1), 2)
        self.assertEqual(self.admin.delete(path).status_code, 200)
        self.assertEqual(pending(), [[], []])
        again = self.team_invite(email=email, projects=["A", "B"])
        self.assertEqual(self.login(member, again["code"])["id"], uid)
        self.assertEqual(pending(), [[], []])
        with db.connect(write=True) as conn:
            self.assertEqual(notify.enqueue(conn, "repair.more", "B", 1), 2)
