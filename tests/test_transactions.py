import base64
import fcntl
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

import test_mcp
import test_ipa

from bugpilot import attachments, db, notify
from bugpilot.previews import android, ios


class AttachmentTransactions(unittest.TestCase):
    def setUp(self):
        self.fixture = test_mcp.McpServerTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.client = self.fixture.client
        self.files = self.fixture.root / "attachments"
        self.path = "/api/projects/P0001/bugs"
        response = self.client.post(
            self.path + "?uploading=true", json={"description": "上传中"}
        )
        self.assertEqual(response.status_code, 200)
        self.path += "/1/attachments"

    def upload(self):
        return self.client.post(
            self.path, files={"file": ("shot.png", test_mcp._png_bytes(), "image/png")}
        )

    def finalize(self):
        return self.fixture.call_tool(
            self.fixture.member_code,
            "bugpilot_upload_attachment",
            {
                "project_id": "P0001",
                "number": 1,
                "image_base64": base64.b64encode(test_mcp._png_bytes()).decode(),
                "finalize": True,
            },
        )

    def assert_clean(self):
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM attachments").fetchone()[0], 0
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM events WHERE kind='attachment'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT status FROM bugs").fetchone()[0], "more"
            )
        self.assertEqual(list(self.files.iterdir()), [])

    def test_event_failure_rolls_back_file_and_association(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "CREATE TRIGGER fail_event BEFORE INSERT ON events WHEN NEW.kind='attachment' "
                "BEGIN SELECT RAISE(ABORT, 'failed event'); END"
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "failed event"):
            self.upload()
        self.assert_clean()

    def test_deferred_constraint_failure_at_commit_leaves_no_file(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "CREATE TABLE fail_upload (uid INTEGER REFERENCES users(id) DEFERRABLE INITIALLY DEFERRED)"
            )
            conn.execute(
                "CREATE TRIGGER fail_commit AFTER INSERT ON attachments "
                "BEGIN INSERT INTO fail_upload VALUES(-1); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.upload()
        self.assert_clean()

    def test_mcp_denied_finalize_rolls_back_entire_request(self):
        # The member can attach a screenshot, but cannot retry the admin's issue.
        result, text, _ = self.finalize()
        self.assertTrue(result["isError"])
        self.assertIn("403", text)
        self.assert_clean()

    def test_rollback_and_commit_callbacks_do_not_cross_connections(self):
        calls = []
        with self.assertRaises(InterruptedError), db.connect(write=True) as conn:
            db.on_rollback(conn, lambda: calls.append("first"))
            db.on_rollback(conn, lambda: calls.append("second"))
            db.on_commit(conn, lambda: calls.append("wrong"))
            raise InterruptedError
        with db.connect(write=True) as conn:
            db.on_commit(conn, lambda: calls.append("saved"))
            db.on_rollback(conn, lambda: calls.append("unexpected"))
        self.assertEqual(calls, ["second", "first", "saved"])

    def test_http_session_and_mcp_bearer_rechecked_after_decoding(self):
        clean = attachments.clean_image_bytes

        def revoke_during_decode(raw):
            with (
                closing(
                    sqlite3.connect(self.fixture.root / "bugpilot.sqlite3", timeout=0)
                ) as conn,
                conn,
            ):
                conn.execute("DELETE FROM sessions")
                conn.execute("UPDATE users SET code_hash='revoked' WHERE admin=0")
            return clean(raw)

        with patch.object(
            attachments, "clean_image_bytes", side_effect=revoke_during_decode
        ):
            self.assertEqual(self.upload().status_code, 401)
        self.assert_clean()
        # A valid ambient admin cookie cannot substitute for a revoked Bearer.
        self.assertEqual(
            self.client.post(
                "/api/login", json={"code": self.fixture.admin_code}
            ).status_code,
            200,
        )
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE users SET code_hash=? WHERE admin=0",
                (db.digest(self.fixture.member_code),),
            )

        def revoke_member(raw):
            with db.connect(write=True) as conn:
                conn.execute("DELETE FROM members")
            return clean(raw)

        with patch.object(attachments, "clean_image_bytes", side_effect=revoke_member):
            res = self.fixture.rpc(
                self.fixture.member_code,
                "tools/call",
                {
                    "name": "bugpilot_upload_attachment",
                    "arguments": {
                        "project_id": "P0001",
                        "number": 1,
                        "image_base64": base64.b64encode(
                            test_mcp._png_bytes()
                        ).decode(),
                    },
                },
            )
            self.assertEqual(res.status_code, 401)
        self.assert_clean()

    def test_last_slot_serializes_only_after_parallel_decode(self):
        for _ in range(7):
            self.assertEqual(self.upload().status_code, 200)
        barrier = threading.Barrier(2, timeout=5)
        clean = attachments.clean_image_bytes

        def decode(raw):
            barrier.wait()
            return clean(raw)

        with (
            patch.object(attachments, "clean_image_bytes", side_effect=decode),
            ThreadPoolExecutor(2) as pool,
        ):
            responses = list(pool.map(lambda _: self.upload(), range(2)))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        with db.connect() as conn:
            rows = conn.execute("SELECT filename FROM attachments").fetchall()
            self.assertEqual(len(rows), 8)
            self.assertEqual(
                {r[0] for r in rows}, {f.name for f in self.files.iterdir()}
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(DISTINCT attachment_id) FROM events"
                ).fetchone()[0],
                8,
            )

    def test_interrupted_write_and_name_collision_preserve_unrelated_files(self):
        with patch.object(attachments.os, "fsync", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.upload()
        self.assert_clean()
        token = "a" * 40
        existing = self.files / f"{token}.png"
        existing.write_bytes(b"keep")
        with patch.object(attachments.secrets, "token_hex", return_value=token):
            with self.assertRaises(FileExistsError):
                self.upload()
        self.assertEqual(existing.read_bytes(), b"keep")
        existing.unlink()
        self.assert_clean()

    def test_recovery_only_reclaims_our_uncommitted_inactive_files(self):
        self.assertEqual(self.upload().status_code, 200)
        (committed,) = self.files.iterdir()
        marker = self.files / f".{committed.name}.pending"
        os.link(committed, marker)
        orphan = self.files / ("a" * 40 + ".jpeg")
        orphan.write_bytes(b"orphan")
        orphan.chmod(0o600)
        uncommitted = self.files / f".{orphan.name}.pending"
        os.link(orphan, uncommitted)
        outside = self.fixture.root / "keep"
        outside.write_bytes(b"private")
        link = self.files / ("." + "b" * 40 + ".png.pending")
        link.symlink_to(outside)
        active = self.files / ("." + "c" * 40 + ".png.pending")
        with active.open("xb") as file:
            active.chmod(0o600)
            fcntl.flock(file.fileno(), fcntl.LOCK_EX)
            attachments.recover()
            self.assertEqual(set(self.files.iterdir()), {active, committed, link})
        attachments.recover()
        self.assertTrue(link.is_symlink())
        self.assertEqual(outside.read_bytes(), b"private")
        self.assertEqual(set(self.files.iterdir()), {committed, link})
        self.assertEqual(committed.stat().st_nlink, 1)
        self.assertEqual(self.client.get("/api/attachments/1").status_code, 200)

    def test_status_change_during_processing_cannot_finalize_a_different_state(self):
        clean = attachments.clean_image_bytes

        def close(raw):
            with db.connect(write=True) as conn:
                conn.execute("UPDATE bugs SET status='closed'")
            return clean(raw)

        with patch.object(attachments, "clean_image_bytes", side_effect=close):
            self.assertEqual(self.upload().status_code, 409)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT status FROM bugs").fetchone()[0], "closed"
            )
            self.assertFalse(conn.execute("SELECT * FROM attachments").fetchall())
        self.assertEqual(list(self.files.iterdir()), [])

    def test_committed_upload_survives_a_cleanup_failure(self):
        from pathlib import Path

        unlink = Path.unlink

        def fail_marker(path, *args, **kwargs):
            if path.suffix == ".pending":
                raise PermissionError
            return unlink(path, *args, **kwargs)

        with (
            patch.object(Path, "unlink", fail_marker),
            self.assertLogs("bugpilot.db", level="WARNING"),
        ):
            result = self.upload()
        self.assertEqual(result.status_code, 200)
        attachments.recover()
        self.assertEqual(len(list(self.files.iterdir())), 1)
        self.assertEqual(self.client.get("/api/attachments/1").status_code, 200)

    def test_bot_qr_rechecks_admin_after_decoding_and_preserves_old_file_on_failure(
        self,
    ):
        url = "/api/notify/bot-qr"
        files = {"file": ("qr.png", test_mcp._png_bytes(), "image/png")}
        self.assertEqual(self.client.put(url, files=files).status_code, 200)
        old = notify.bot_qr_path()
        initial = old.read_bytes()
        with patch.object(notify.os, "replace", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.client.put(url, files=files)
        self.assertEqual(list(old.parent.iterdir()), [old])
        encode = notify.encode_bot_qr

        def expire(raw):
            with db.connect(write=True) as conn:
                conn.execute("DELETE FROM sessions")
            return encode(raw)

        with patch.object(notify, "encode_bot_qr", side_effect=expire):
            self.assertEqual(self.client.put(url, files=files).status_code, 401)
        self.assertEqual(old.read_bytes(), initial)


class PackageAuthorization(test_ipa.IpaCase):
    def test_expired_session_after_offline_inspection_rejects_both_packages(self):
        with db.connect() as conn:
            code = conn.execute("SELECT code FROM users WHERE admin=1").fetchone()[0]
        for module, upload in ((android, self.upload), (ios, self.upload_ipa)):
            with self.subTest(platform=module.BUILDER):
                self.assertEqual(
                    self.client.post("/api/login", json={"code": code}).status_code, 200
                )
                inspect = module.inspect

                def revoke(path, repos):
                    result = inspect(path, repos)
                    with db.connect(write=True) as conn:
                        conn.execute("DELETE FROM sessions")
                    return result

                with patch.object(module, "inspect", side_effect=revoke):
                    upload(check=401)
                self.assertEqual(list(module.root().iterdir()), [])
