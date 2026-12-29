"""Android & iOS 30 分钟短期免登扫码直装：令牌边界、落地页、Range 下载、双端独立作废与真证书联动。

全部在临时数据根与临时 Git 仓库中运行，不联网、不调真实模型。"""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta
import hashlib
import os
from pathlib import Path
import plistlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import db, domain
from bugpilot.api import create_app
from bugpilot.models import Cloudflare
from bugpilot.previews import android, install_page, ios
from test_apk import CERT, package as apk_package
from test_domain import _self_signed_cert
from test_ipa import BUNDLE_ID, IpaCase, ipa_package
from test_wechat_preview import PID


class InstallLinkTests(IpaCase):
    def test_member_can_only_rotate_their_own_install_links(self):
        rid = self._upload_and_release_both()
        path = f"/api/projects/{PID}/runs/{rid}/install-link"

        def issue(client, rotate=False):
            response = client.post(
                path, json={"platform": "android", "revoke_previous": rotate}
            )
            self.assertEqual(response.status_code, 200)
            return response.json()["install_url"].rsplit("/", 1)[1]

        with patch.dict(os.environ, BUGPILOT_LAN_IP="192.168.8.88"):
            admin = issue(self.client)
            previous = issue(self.member)
            fresh = issue(self.member, rotate=True)
        with db.connect() as conn:
            self.assertIsNotNone(install_page.resolve_token(conn, admin))
            self.assertIsNone(install_page.resolve_token(conn, previous))
            self.assertIsNotNone(install_page.resolve_token(conn, fresh))

    def test_revoke_stops_member_downloads_and_ota_even_after_regrant(self):
        rid = self._upload_and_release_both()
        with db.connect(write=True) as conn:
            uid = conn.execute(
                "SELECT user_id FROM members WHERE project_id=?", (PID,)
            ).fetchone()[0]
            admin = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]

            def links(owner):
                apk = install_page.issue_token(
                    conn, PID, rid, owner, platform="android"
                )[0]
                ipa = install_page.issue_token(conn, PID, rid, owner, platform="ios")[0]
                ota = ios.issue_ota_token(conn, PID, rid, owner)[0]
                return [
                    (f"/install/{apk}", 410),
                    (f"/install/{ipa}", 410),
                    (f"/api/install/{apk}/apk", 410),
                    (f"/api/install/{ipa}/ipa", 410),
                    (f"/api/install/{ipa}/manifest.plist", 410),
                    (
                        f"/api/projects/{PID}/runs/{rid}/ipa/manifest.plist?token={ota}",
                        401,
                    ),
                    (f"/api/projects/{PID}/runs/{rid}/ipa?token={ota}", 401),
                ]

            member_links, admin_links = links(uid), links(admin)
        anon = self.enterContext(
            TestClient(create_app("lan"), base_url="https://192.168.9.6:8443")
        )

        def check(items, active):
            for index, (url, expired) in enumerate(items):
                with self.subTest(index=index, active=active):
                    self.assertEqual(
                        anon.get(url).status_code, 200 if active else expired
                    )

        check(member_links, True)
        grant = f"/api/team/members/{uid}/projects"
        self.assertEqual(
            self.client.put(grant, json={"projects": [PID, "P0002"]}).status_code, 200
        )
        self.assertEqual(
            self.client.delete(f"/api/projects/{PID}/members/{uid}").status_code, 200
        )
        check(member_links, False)
        check(admin_links, True)
        self.assertEqual(
            self.client.put(grant, json={"projects": [PID, "P0002"]}).status_code, 200
        )
        check(member_links, False)
        for path in (grant, f"/api/team/members/{uid}"):
            with db.connect(write=True) as conn:
                member_links = links(uid)
            self.assertEqual(
                self.client.put(grant, json={"projects": [PID]}).status_code, 200
            )
            check(member_links, True)
            if path == grant:
                self.assertEqual(
                    self.client.put(grant, json={"projects": ["P0002"]}).status_code,
                    200,
                )
                self.assertEqual(
                    self.client.put(grant, json={"projects": [PID]}).status_code, 200
                )
            else:
                self.assertEqual(self.client.delete(path).status_code, 200)
            check(member_links, False)
            check(admin_links, True)

    def test_unprivileged_historical_tokens_cannot_be_resolved(self):
        rid = self._upload_and_release_both()
        with db.connect(write=True) as conn:
            uid = conn.execute(
                "SELECT user_id FROM members WHERE project_id=?", (PID,)
            ).fetchone()[0]
            apk = install_page.issue_token(conn, PID, rid, uid, platform="android")[0]
            ota = ios.issue_ota_token(conn, PID, rid, uid)[0]
            conn.execute(
                "DELETE FROM members WHERE project_id=? AND user_id=?", (PID, uid)
            )
            self.assertIsNone(install_page.resolve_token(conn, apk))
            self.assertFalse(ios.verify_ota_token(conn, PID, rid, ota))

    def _upload_and_release_both(self) -> int:
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET description=? WHERE project_id=? AND number=1",
                ("需要保密的内部问题正文 SECRET-NOTE-999", PID),
            )
        apk_bytes = apk_package(
            label='Demo <script>"APK"</script>', version="2.0.1", code=21
        )
        up_apk = self.client.post(
            f"/api/projects/{PID}/apk",
            content=apk_bytes,
            headers={"content-type": "application/vnd.android.package-archive"},
        )
        self.assertEqual(up_apk.status_code, 200, up_apk.text)
        apk_token = up_apk.json()["token"]

        ipa_bytes = ipa_package(
            bundle_id=BUNDLE_ID,
            version="2.0.1",
            build_number="21",
            label="Demo iOS App",
            cert=CERT,
            padding=2048,
        )
        up_ipa = self.upload_ipa(ipa_bytes)
        ipa_token = up_ipa.json()["token"]

        rel = self.client.post(
            self.transition,
            json={
                "action": "release",
                "expected_revision": self.detail()["preview"]["revision"],
                "version": "2.0.1-rc1",
                "apk": apk_token,
                "ipa": ipa_token,
            },
        )
        self.assertEqual(rel.status_code, 200, rel.text)
        detail = self.client.get(f"/api/projects/{PID}/bugs/1").json()
        return int(detail["preview"]["acceptance_run_id"])

    def test_dual_release_tokens_landing_downloads_and_independent_revocation(
        self,
    ) -> None:
        with patch.dict(
            os.environ, {"BUGPILOT_LAN_IP": "192.168.8.88", "BUGPILOT_LAN_PORT": "8443"}
        ):
            run_id = self._upload_and_release_both()

            # Anonymous cannot issue an install link
            anon = TestClient(create_app("lan"), base_url="https://192.168.8.88:8443")
            self.assertEqual(
                anon.post(
                    f"/api/projects/{PID}/runs/{run_id}/install-link",
                    json={"platform": "android"},
                ).status_code,
                401,
            )

            # Dual release without platform must ask caller to pick platform
            ambiguous = self.client.post(
                f"/api/projects/{PID}/runs/{run_id}/install-link",
                json={},
            )
            self.assertEqual(ambiguous.status_code, 404)

            # Project member can issue Android & iOS 30-minute direct-install links
            res_apk = self.member.post(
                f"/api/projects/{PID}/runs/{run_id}/install-link",
                json={"platform": "android"},
            )
            self.assertEqual(res_apk.status_code, 200, res_apk.text)
            apk_link = res_apk.json()
            self.assertEqual(apk_link["platform"], "android")
            self.assertFalse(apk_link["trusted_cert"])
            self.assertTrue(
                apk_link["install_url"].startswith("https://192.168.8.88:8443/install/")
            )
            self.assertTrue(
                apk_link["qr_data_url"].startswith("data:image/png;base64,")
            )
            apk_tok = apk_link["install_url"].rsplit("/", 1)[-1]

            res_ipa = self.client.post(
                f"/api/projects/{PID}/runs/{run_id}/install-link",
                json={"platform": "ios"},
            )
            self.assertEqual(res_ipa.status_code, 200, res_ipa.text)
            ipa_link = res_ipa.json()
            self.assertEqual(ipa_link["platform"], "ios")
            ipa_tok = ipa_link["install_url"].rsplit("/", 1)[-1]

            # Unauthenticated phone opens Android landing page (XSS escaped, no bug text leaked)
            page_apk = anon.get(f"/install/{apk_tok}")
            self.assertEqual(page_apk.status_code, 200)
            self.assertNotIn("<script>", page_apk.text)
            self.assertIn("&lt;script&gt;", page_apk.text)
            self.assertNotIn("SECRET-NOTE-999", page_apk.text)
            self.assertIn('src="/install/page.js"', page_apk.text)
            self.assertIn(f"/api/install/{apk_tok}/apk", page_apk.text)

            # Static same-origin script served cleanly
            js_resp = anon.get("/install/page.js")
            self.assertEqual(js_resp.status_code, 200)
            self.assertIn("MicroMessenger", js_resp.text)

            # Android token serves APK with HEAD & Range, rejects IPA
            head_apk = anon.head(f"/api/install/{apk_tok}/apk")
            self.assertEqual(head_apk.status_code, 200)
            part_apk = anon.get(
                f"/api/install/{apk_tok}/apk", headers={"Range": "bytes=0-15"}
            )
            self.assertEqual(part_apk.status_code, 206)
            self.assertEqual(len(part_apk.content), 16)
            self.assertEqual(anon.get(f"/api/install/{apk_tok}/ipa").status_code, 410)

            # iOS landing page has itms-services:// and falls back to /cert mobileconfig without custom domain
            page_ipa = anon.get(f"/install/{ipa_tok}")
            self.assertEqual(page_ipa.status_code, 200)
            self.assertIn(
                "itms-services://?action=download-manifest&amp;url=", page_ipa.text
            )
            self.assertIn("/cert/bugpilot-root-ca.mobileconfig", page_ipa.text)

            # Manifest plist & IPA Range fetch for iOS appstored
            manifest = anon.get(f"/api/install/{ipa_tok}/manifest.plist")
            self.assertEqual(manifest.status_code, 200)
            parsed = plistlib.loads(manifest.content)
            asset_url = parsed["items"][0]["assets"][0]["url"]
            self.assertEqual(
                asset_url, f"https://192.168.8.88:8443/api/install/{ipa_tok}/ipa"
            )
            self.assertEqual(anon.head(f"/api/install/{ipa_tok}/ipa").status_code, 200)
            part_ipa = anon.get(
                f"/api/install/{ipa_tok}/ipa", headers={"Range": "bytes=0-31"}
            )
            self.assertEqual(part_ipa.status_code, 206)
            self.assertEqual(len(part_ipa.content), 32)

            # Loopback HTTP rejects iOS manifest
            http_local = TestClient(
                create_app("lan"), base_url="http://127.0.0.1:18761"
            )
            self.assertEqual(
                http_local.get(f"/api/install/{ipa_tok}/manifest.plist").status_code,
                409,
            )

            # Revoke previous Android link -> old token dies immediately, new works
            rotated = self.client.post(
                f"/api/projects/{PID}/runs/{run_id}/install-link",
                json={"platform": "android", "revoke_previous": True},
            )
            self.assertEqual(rotated.status_code, 200)
            new_apk_tok = rotated.json()["install_url"].rsplit("/", 1)[-1]
            self.assertEqual(anon.get(f"/install/{apk_tok}").status_code, 410)
            self.assertEqual(anon.get(f"/api/install/{apk_tok}/apk").status_code, 410)
            self.assertEqual(anon.get(f"/install/{new_apk_tok}").status_code, 200)

            # Stopping Android alone revokes Android token while leaving sibling iOS token alive
            stop_apk = self.client.post(
                self.transition,
                json={
                    "action": "stop_preview",
                    "platform": "android",
                    "expected_run_id": run_id,
                },
            )
            self.assertEqual(stop_apk.status_code, 200)
            self.assertEqual(
                anon.get(f"/api/install/{new_apk_tok}/apk").status_code, 410
            )
            self.assertEqual(anon.get(f"/install/{ipa_tok}").status_code, 200)

            # Expired token fails with 410
            past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat(
                timespec="milliseconds"
            )
            with db.connect(write=True) as conn:
                conn.execute("UPDATE install_tokens SET expires_at=?", (past,))
            self.assertEqual(anon.get(f"/install/{ipa_tok}").status_code, 410)
            self.assertEqual(anon.get(f"/api/install/{ipa_tok}/ipa").status_code, 410)

    def test_project_preview_tokens_keep_null_number_and_install_normally(self) -> None:
        with patch.dict(
            os.environ, {"BUGPILOT_LAN_IP": "192.168.8.88", "BUGPILOT_LAN_PORT": "8443"}
        ):
            now = db.now()
            apk_data = apk_package(label="项目预览 APK", version="1.2.3", code=9)
            ipa_data = ipa_package(
                bundle_id=BUNDLE_ID,
                version="1.2.3",
                build_number="9",
                label="项目预览 iOS",
                cert=CERT,
                padding=512,
            )
            with db.connect(write=True) as conn:
                apk_run = conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,"
                    "finished_at,summary,branch) VALUES(?,NULL,'build','ready',?,0,?,?,?)",
                    (PID, now, now, "项目预览 Android", "main"),
                ).lastrowid
                conn.execute(
                    "INSERT INTO build_runs(run_id,platform,origin,step) "
                    "VALUES(?,'android','manual','ready')",
                    (apk_run,),
                )
                conn.execute(
                    "INSERT INTO apks(run_id,size,sha256,package_name,version_name,"
                    "version_code,label,cert_sha256,ready_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (
                        apk_run,
                        len(apk_data),
                        hashlib.sha256(apk_data).hexdigest(),
                        "com.example.app",
                        "1.2.3",
                        9,
                        "项目预览 APK",
                        CERT,
                        now,
                    ),
                )
                ipa_run = conn.execute(
                    "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,"
                    "finished_at,summary,branch) VALUES(?,NULL,'build','ready',?,0,?,?,?)",
                    (PID, now, now, "项目预览 iOS", "main"),
                ).lastrowid
                conn.execute(
                    "INSERT INTO build_runs(run_id,platform,origin,step) "
                    "VALUES(?,'ios','manual','ready')",
                    (ipa_run,),
                )
                conn.execute(
                    "INSERT INTO ipas(run_id,size,sha256,bundle_id,version_name,"
                    "build_number,label,cert_sha256,export_method,ready_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        ipa_run,
                        len(ipa_data),
                        hashlib.sha256(ipa_data).hexdigest(),
                        BUNDLE_ID,
                        "1.2.3",
                        "9",
                        "项目预览 iOS",
                        CERT,
                        "development",
                        now,
                    ),
                )
            apk_path = android.apk_path(apk_run)
            apk_path.write_bytes(apk_data)
            apk_path.chmod(0o600)
            ipa_path = ios.ipa_path(ipa_run)
            ipa_path.write_bytes(ipa_data)
            ipa_path.chmod(0o600)

            with db.connect(write=True) as conn:
                _, _, chosen, number = install_page.issue_token(
                    conn, PID, apk_run, 1, platform="android"
                )
            self.assertEqual((chosen, number), ("android", None))

            res_apk = self.client.post(
                f"/api/projects/{PID}/runs/{apk_run}/install-link",
                json={"platform": "android"},
            )
            self.assertEqual(res_apk.status_code, 200, res_apk.text)
            apk_tok = res_apk.json()["install_url"].rsplit("/", 1)[-1]
            res_ipa = self.client.post(
                f"/api/projects/{PID}/runs/{ipa_run}/install-link",
                json={"platform": "ios"},
            )
            self.assertEqual(res_ipa.status_code, 200, res_ipa.text)
            ipa_tok = res_ipa.json()["install_url"].rsplit("/", 1)[-1]

            with db.connect() as conn:
                rows = {
                    row["run_id"]: row["number"]
                    for row in conn.execute(
                        "SELECT run_id, number FROM install_tokens "
                        "WHERE token_hash IN (?,?)",
                        (db.digest(apk_tok), db.digest(ipa_tok)),
                    )
                }
                self.assertEqual(rows, {apk_run: None, ipa_run: None})
                resolved_apk = install_page.resolve_token(conn, apk_tok)
                resolved_ipa = install_page.resolve_token(conn, ipa_tok)
            if resolved_apk is None or resolved_ipa is None:
                self.fail("项目预览安装令牌无法解析")
            self.assertEqual(
                (resolved_apk.number, resolved_apk.run_id), (None, apk_run)
            )
            self.assertEqual(
                (resolved_ipa.number, resolved_ipa.run_id), (None, ipa_run)
            )

            anon = TestClient(create_app("lan"), base_url="https://192.168.8.88:8443")
            page_apk = anon.get(f"/install/{apk_tok}")
            self.assertEqual(page_apk.status_code, 200)
            self.assertIn(f"运行 #{apk_run}", page_apk.text)
            self.assertEqual(anon.get(f"/api/install/{apk_tok}/apk").content, apk_data)
            page_ipa = anon.get(f"/install/{ipa_tok}")
            self.assertEqual(page_ipa.status_code, 200)
            self.assertIn(f"运行 #{ipa_run}", page_ipa.text)
            self.assertIn(
                "itms-services://?action=download-manifest&amp;url=", page_ipa.text
            )
            self.assertEqual(anon.head(f"/api/install/{ipa_tok}/ipa").status_code, 200)

    def test_custom_trusted_domain_and_external_isolation(self) -> None:
        cert_pem, key_pem = _self_signed_cert("bugpilotlan.example.com", days=60)
        home = db.home()
        domain.cert_dir(home).mkdir(mode=0o700, parents=True, exist_ok=True)
        domain.fullchain_path(home).write_bytes(cert_pem)
        domain.privkey_path(home).write_bytes(key_pem)
        domain.save_state({"hostname": "bugpilotlan.example.com"}, home)

        with db.connect(write=True) as conn:
            cf = Cloudflare(
                team="teamx",
                hostname="bugpilot-123456789abc.teamx.workers.dev",
                aud="aud-test-0123456789abcdef",
                admin_email="admin@example.com",
            )
            db.save_setting(conn, "cloudflare", cf.model_dump_json())
            conn.execute("UPDATE projects SET access='both' WHERE id=?", (PID,))

        with patch.dict(
            os.environ, {"BUGPILOT_LAN_IP": "192.168.8.88", "BUGPILOT_LAN_PORT": "8443"}
        ):
            run_id = self._upload_and_release_both()

            res_ipa = self.client.post(
                f"/api/projects/{PID}/runs/{run_id}/install-link",
                json={"platform": "ios"},
            )
            self.assertEqual(res_ipa.status_code, 200, res_ipa.text)
            payload = res_ipa.json()
            self.assertTrue(payload["trusted_cert"])
            self.assertTrue(
                payload["install_url"].startswith(
                    "https://bugpilotlan.example.com:8443/install/"
                )
            )
            tok = payload["install_url"].rsplit("/", 1)[-1]

            # Trusted cert mode hides the self-signed root CA install guide
            anon = TestClient(
                create_app("lan"), base_url="https://bugpilotlan.example.com:8443"
            )
            html_page = anon.get(f"/install/{tok}").text
            self.assertIn("无需安装任何根证书", html_page)
            self.assertNotIn("/cert/bugpilot-root-ca.mobileconfig", html_page)

            # External entry blocks /install and /api/install with 404 before Access check
            ext = TestClient(
                create_app("external"),
                base_url="https://bugpilot-123456789abc.teamx.workers.dev",
            )
            self.assertEqual(ext.get(f"/install/{tok}").status_code, 404)
            self.assertEqual(ext.get("/install/page.js").status_code, 404)
            self.assertEqual(ext.get(f"/api/install/{tok}/ipa").status_code, 404)


class LegacyDatabaseMigrationTest(unittest.TestCase):
    """旧库原地升级：保留旧运行、安装包与免登令牌，迁移后约束生效。"""

    LEGACY_TOKEN = "legacy-install-token-0123456789abcdef"

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "data"
        self.home.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, {"BUGPILOT_HOME": str(self.home)}))
        self.now = db.now()
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat(
            timespec="milliseconds"
        )
        conn = sqlite3.connect(self.home / "bugpilot.sqlite3")
        try:
            conn.executescript(db.SCHEMA)
            conn.executescript(
                """
                DROP TABLE install_tokens;
                DROP TABLE runs;
                CREATE TABLE runs (
                    id INTEGER PRIMARY KEY, project_id TEXT NOT NULL, number INTEGER NOT NULL,
                    stage TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'running', started_at TEXT NOT NULL,
                    heartbeat INTEGER NOT NULL, finished_at TEXT NOT NULL DEFAULT '', analysis TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '', tests TEXT NOT NULL DEFAULT '[]', commits TEXT NOT NULL DEFAULT '[]',
                    error TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL, FOREIGN KEY(project_id,number) REFERENCES bugs
                );
                CREATE UNIQUE INDEX serial_worker ON runs(result) WHERE result='running';
                CREATE UNIQUE INDEX wechat_active_run ON runs(project_id,number)
                    WHERE stage='wechat' AND result IN ('queued','building','uploading','ready');
                CREATE TABLE install_tokens (
                    token_hash TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    number INTEGER NOT NULL,
                    platform TEXT NOT NULL CHECK(platform IN ('android','ios')),
                    run_id INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX install_tokens_expiry ON install_tokens(expires_at);
                CREATE INDEX install_tokens_run ON install_tokens(run_id);
                """
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,repos) "
                "VALUES('P0001','旧项目','/tmp/legacy-p1','lan','[]')"
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,repos) "
                "VALUES('P0002','旧项目2','/tmp/legacy-p2','lan','[]')"
            )
            conn.execute(
                "INSERT INTO users(id,name,admin,code_hash,code) "
                "VALUES(1,'管理员',1,'legacy-admin','legacy-code')"
            )
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                "priority,module,device,version,steps,expected,created_at,updated_at) "
                "VALUES('P0001',1,1,'管理员','旧问题',2,'core','mac','1.0','步骤','预期',?,?)",
                (self.now, self.now),
            )
            conn.execute(
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,heartbeat,"
                "finished_at,summary,branch) VALUES(7,'P0001',1,'build','ready',?,0,?,?,?)",
                (self.now, self.now, "旧构建", "bugpilot/bug-P0001-1"),
            )
            conn.execute(
                "INSERT INTO build_runs(run_id,platform,origin,step) "
                "VALUES(7,'android','manual','ready')"
            )
            conn.execute(
                "INSERT INTO runs(id,project_id,number,stage,result,started_at,heartbeat,"
                "finished_at,summary,branch) VALUES(9,'P0001',1,'wechat','ready',?,0,?,?,?)",
                (self.now, self.now, "旧微信", "bugpilot/bug-P0001-1"),
            )
            conn.execute(
                "INSERT INTO wechat_runs(run_id,target,origin,appid) "
                "VALUES(9,'test','manual','wx0123456789abcdef')"
            )
            conn.execute(
                "INSERT INTO apks(run_id,size,sha256,package_name,version_name,"
                "version_code,label,cert_sha256,ready_at) "
                "VALUES(7,10,'a',?,?,1,'旧 APK','c',?)",
                ("com.example.app", "1.0", self.now),
            )
            conn.execute(
                "INSERT INTO ipas(run_id,size,sha256,bundle_id,version_name,build_number,"
                "label,cert_sha256,export_method,ready_at) "
                "VALUES(7,11,'b',?,?,'1','旧 IPA','c','development',?)",
                (BUNDLE_ID, "1.0", self.now),
            )
            conn.execute(
                "INSERT INTO install_tokens(token_hash,project_id,number,platform,run_id,"
                "user_id,created_at,expires_at) VALUES(?,?,1,'android',7,1,?,?)",
                (db.digest(self.LEGACY_TOKEN), PID, self.now, expires),
            )
            conn.commit()
        finally:
            conn.close()

    def _snapshot(self, conn: sqlite3.Connection) -> dict[str, list[tuple]]:
        tables = (
            "runs",
            "build_runs",
            "wechat_runs",
            "apks",
            "ipas",
            "install_tokens",
        )
        return {
            table: sorted(tuple(row) for row in conn.execute(f"SELECT * FROM {table}"))
            for table in tables
        }

    def test_preview_migration_does_not_validate_unrelated_legacy_tables(self):
        with closing(sqlite3.connect(self.home / "bugpilot.sqlite3")) as conn, conn:
            conn.execute("CREATE TABLE legacy(user_id INTEGER REFERENCES users(id))")
            conn.execute("INSERT INTO legacy VALUES(-1)")
        db.setup()
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT user_id FROM legacy").fetchone()[0], -1
            )

    def test_invalid_run_reference_rolls_back_migration(self):
        with closing(sqlite3.connect(self.home / "bugpilot.sqlite3")) as conn, conn:
            conn.execute("UPDATE runs SET project_id='missing'")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "runs.*已回滚"):
            db.setup()
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT project_id FROM runs LIMIT 1").fetchone()[0],
                "missing",
            )
            columns = {r[1]: r for r in conn.execute("PRAGMA table_info(runs)")}
            self.assertEqual(columns["number"][3], 1)

    def test_legacy_runs_packages_and_install_token_survive_upgrade_and_restart(
        self,
    ) -> None:
        conn = sqlite3.connect(self.home / "bugpilot.sqlite3")
        try:
            before = self._snapshot(conn)
        finally:
            conn.close()

        db.setup()
        with db.connect() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(self._snapshot(conn), before)
            runs_cols = {row[1]: row for row in conn.execute("PRAGMA table_info(runs)")}
            self.assertEqual(runs_cols["number"][3], 0)
            self.assertEqual(runs_cols["project_id"][3], 1)
            token_cols = {
                row[1]: row for row in conn.execute("PRAGMA table_info(install_tokens)")
            }
            self.assertEqual(token_cols["number"][3], 0)
            fks = [tuple(row) for row in conn.execute("PRAGMA foreign_key_list(runs)")]
            self.assertIn(("projects", "project_id"), {(row[2], row[3]) for row in fks})
            self.assertEqual(
                {row[3] for row in fks if row[2] == "bugs"},
                {"project_id", "number"},
            )
            runs_sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'"
            ).fetchone()[0]
            self.assertIn(
                "CHECK(number IS NOT NULL OR stage IN ('wechat','build','preview'))",
                runs_sql,
            )
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='index' AND sql IS NOT NULL"
                )
            }
            self.assertTrue(
                {
                    "serial_worker",
                    "wechat_active_run",
                    "wechat_project_active_run",
                    "install_tokens_expiry",
                    "install_tokens_run",
                }
                <= indexes
            )
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            pkg = install_page.resolve_token(conn, self.LEGACY_TOKEN)
            if pkg is None:
                self.fail("旧安装令牌迁移后无法解析")
            self.assertEqual(
                (pkg.project_id, pkg.number, pkg.run_id, pkg.platform),
                (PID, 1, 7, "android"),
            )

        # 旧库重启（重复 setup）不丢数据、不重复迁移、不留临时表。
        db.setup()
        with db.connect() as conn:
            self.assertEqual(self._snapshot(conn), before)
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE name IN ('runs_new','install_tokens_new')"
                ).fetchone()
            )

    def test_migrated_constraints_allow_only_wechat_build_without_issue_number(
        self,
    ) -> None:
        db.setup()
        insert = (
            "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
            "VALUES(?,?,?,?,?,?,?)"
        )

        def rejected(*values: object) -> None:
            with self.assertRaises(sqlite3.IntegrityError):
                with db.connect(write=True) as conn:
                    conn.execute(insert, values)

        rejected("P0001", None, "agent", "queued", "t", 0, "main")
        rejected("P0001", None, "release", "queued", "t", 0, "main")
        rejected("P9999", None, "build", "ready", "t", 0, "main")
        rejected("P0001", 42, "agent", "queued", "t", 0, "main")

        with db.connect(write=True) as conn:
            run_id = conn.execute(
                insert, ("P0001", None, "build", "ready", "t", 0, "main")
            ).lastrowid
            conn.execute(insert, ("P0001", None, "wechat", "ready", "t", 0, "main"))
            conn.execute(
                "INSERT INTO install_tokens(token_hash,project_id,number,platform,"
                "run_id,user_id,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    "null-number-token",
                    "P0001",
                    None,
                    "android",
                    run_id,
                    1,
                    "t",
                    "later",
                ),
            )
            token = conn.execute(
                "SELECT number FROM install_tokens WHERE token_hash='null-number-token'"
            ).fetchone()
            self.assertIsNone(token["number"])

        # 旧索引仍限制同一问题只保留一个活动微信预览。
        rejected("P0001", 1, "wechat", "queued", "t", 0, "main")
        # 新索引限制同一项目只保留一个 number IS NULL 的活动微信预览。
        rejected("P0001", None, "wechat", "building", "t", 0, "main")
        # 不同项目的项目级活动运行可并存，失败记录不占活动槽位。
        with db.connect(write=True) as conn:
            conn.execute(insert, ("P0002", None, "wechat", "ready", "t", 0, "main"))
            conn.execute(insert, ("P0001", None, "wechat", "failed", "t", 0, "main"))
            conn.execute(insert, ("P0001", None, "build", "running", "t", 0, "main"))
        # 全局 serial_worker 仍保证同一时间只有一个 running。
        rejected("P0002", None, "build", "running", "t", 0, "main")


if __name__ == "__main__":
    unittest.main()
