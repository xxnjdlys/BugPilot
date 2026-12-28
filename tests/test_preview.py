import json
import os
import shutil
from pathlib import Path
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from bugpilot import db, preview, repair


FIX = "1234567890abcdef1234567890abcdef12345678"


def git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", "-C", str(cwd), *args],
        env={
            "PATH": "/usr/bin:/bin",
            "HOME": str(cwd),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.strip()


def self_tree(path: Path, requirements=True):
    (path / "src/bugpilot").mkdir(parents=True)
    (path / "web").mkdir()
    (path / "src/bugpilot/__main__.py").write_text("# preview fixture\n")
    (path / "web/package.json").write_text(json.dumps({"name": "bugpilot-web"}))
    (path / "web/package-lock.json").write_text("{}\n")
    (path / ".node-version").write_text("24.20.0\n")
    if requirements:
        installed = Path(sys.prefix).parent / "requirements.txt"
        (path / "requirements.txt").write_bytes(installed.read_bytes())


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "data with spaces"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.data),
                    "BUGPILOT_PREVIEWS": str(self.root / "previews"),
                    "BUGPILOT_CACHE": str(self.root / "cache"),
                    "BUGPILOT_WORKTREES": str(self.root / "worktrees"),
                },
            )
        )
        db.setup()
        self.source = self.root / "source"
        self.source.mkdir()
        self_tree(self.source)
        self.seed_project()

    def seed_project(self):
        repos = [
            {
                "path": str(self.source),
                "name": "bugpilot",
                "stack": "Vue",
                "branch": "develop",
                "checks": [],
                "blockers": [],
                "managers": ["npm"],
                "guides": [],
                "verify": "agent",
                "unverified": [],
            }
        ]
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO users VALUES(1,'管理员','admin@example.invalid',1,?,?)",
                (db.digest("admin-original"), "admin-original"),
            )
            conn.execute(
                "INSERT INTO users VALUES(5,'YDS','yds@example.invalid',0,?,?)",
                (db.digest("member-original"), "member-original"),
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos,fault,round) VALUES('P0001','BugPilot',?,'both',1,?,'',1)",
                (str(self.source), json.dumps(repos)),
            )
            conn.execute("INSERT INTO members VALUES('P0001',5)")
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,module,device,version,steps,expected,test_version,status,created_at,updated_at) "
                "VALUES('P0001',1,5,'YDS','预览问题',2,'web','Mac','0.1.1','步骤','期望','','modified',?,?)",
                (db.now(), db.now()),
            )
            conn.execute(
                "INSERT INTO attachments VALUES(1,'P0001',1,'image.png','image/png')"
            )
            (self.data / "attachments/image.png").write_bytes(b"png")
            conn.execute(
                "INSERT INTO events(project_id,number,kind,actor,text,created_at,attachment_id) VALUES('P0001',1,'created','YDS','提交',?,1)",
                (db.now(),),
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) VALUES('P0001',1,'finished','modified',?,0,'bugpilot/bug-P0001-1',?)",
                (db.now(), json.dumps([f"bugpilot: {FIX}"])),
            )
            self.repair_run = conn.execute("SELECT id FROM runs").fetchone()[0]
            conn.execute(
                "INSERT INTO sessions VALUES(?,1,'lan',9999999999)",
                (db.digest("production-session"),),
            )
            conn.execute(
                "INSERT INTO settings VALUES('cloudflare','private-production-config')"
            )
            conn.execute("INSERT INTO run_requests VALUES('P0001',?)", (db.now(),))

    def make_repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        self_tree(repo)
        (repo / "value.txt").write_text("base\n")
        git(repo, "init", "-q", "-b", "develop")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "Baseline")
        work = self.root / "work"
        git(
            repo,
            "worktree",
            "add",
            "-q",
            "-b",
            "bugpilot/bug-P0001-1",
            str(work),
            "develop",
        )
        (work / "value.txt").write_text("fixed\n")
        git(work, "add", ".")
        git(work, "commit", "-qm", "Fix")
        fix = git(work, "rev-parse", "HEAD")
        item = repair.Repo(
            "bugpilot",
            repo,
            work,
            "develop",
            "",
            [],
            [],
            work_branch="bugpilot/bug-P0001-1",
        )
        return preview.Request(99, "P0001", 1, item, fix), work

    def test_snapshot_uses_exact_commit_and_rejects_branch_change(self):
        req, work = self.make_repo()
        destination = self.root / "snapshot"
        destination.mkdir()
        preview.snapshot(req, destination, self.root / "git-home")
        self.assertEqual((destination / "value.txt").read_text(), "fixed\n")
        self.assertFalse((destination / ".git").exists())
        (work / "value.txt").write_text("late\n")
        git(work, "add", ".")
        git(work, "commit", "-qm", "Late")
        other = self.root / "other-snapshot"
        other.mkdir()
        with self.assertRaisesRegex(preview.PreviewError, "分支已变化"):
            preview.snapshot(req, other, self.root / "git-home")

    def test_clone_is_sanitized_and_never_copies_production_secrets(self):
        home = self.root / "preview-home"
        control = self.root / "control"
        snapshot = self.root / "snapshot"
        preview.clone_database(self.data, home, control, "P0001", 88, snapshot)
        credentials = json.loads((control / "credentials.json").read_text())
        self.assertEqual(set(credentials["codes"]), {"1", "5"})
        self.assertNotIn("admin-original", (control / "credentials.json").read_text())
        self.assertNotIn("member-original", (control / "credentials.json").read_text())
        conn = sqlite3.connect(home / "bugpilot.sqlite3")
        conn.row_factory = sqlite3.Row
        self.assertEqual(conn.execute("SELECT count(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT count(*) FROM settings").fetchone()[0], 0)
        self.assertEqual(
            conn.execute("SELECT count(*) FROM run_requests").fetchone()[0], 0
        )
        project = conn.execute("SELECT * FROM projects").fetchone()
        self.assertEqual(project["access"], "lan")
        self.assertEqual(project["enabled"], 0)
        self.assertEqual(project["root"], str(snapshot))
        self.assertIn("自动修复已禁用", project["fault"])
        users = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
        for user in users:
            self.assertEqual(user["code"], "")
            self.assertEqual(user["email"], "")
            self.assertEqual(
                user["code_hash"], db.digest(credentials["codes"][str(user["id"])])
            )
        self.assertEqual(conn.execute("SELECT count(*) FROM bugs").fetchone()[0], 1)
        self.assertEqual((home / "attachments/image.png").read_bytes(), b"png")
        conn.close()
        with db.connect() as original:
            self.assertEqual(
                original.execute("SELECT count(*) FROM sessions").fetchone()[0], 1
            )
            self.assertEqual(
                original.execute("SELECT code FROM users WHERE id=1").fetchone()[0],
                "admin-original",
            )

    def test_enqueue_is_idempotent_and_view_scopes_login_code(self):
        run_id = preview.enqueue("P0001", 1)
        with self.assertRaisesRegex(preview.PreviewError, "已有预览"):
            preview.enqueue("P0001", 2)
        req = preview.request(run_id)
        self.assertEqual(req.fix, FIX)
        self.assertEqual(req.repo.work_branch, "bugpilot/bug-P0001-1")
        with db.connect() as conn:
            self.assertEqual(preview.view(conn, "P0001", 1, 1, admin=True).commit, FIX)
        root = preview._root()
        preview._reset(root)
        preview._save(
            root,
            run_id=run_id,
            project_id="P0001",
            number=1,
            status="starting",
            supervisor_pid=123,
        )
        with patch.object(preview, "_supervisor_alive", return_value=True):
            self.assertEqual(preview.enqueue("P0001", 1), run_id)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM runs WHERE stage='preview'"
                ).fetchone()[0],
                1,
            )
            initial = preview.view(conn, "P0001", 1, 5, admin=False)
            self.assertEqual(initial.status, "starting")
            self.assertEqual(initial.target_branch, "develop")
            conn.execute(
                "UPDATE runs SET result='ready',summary='https://192.168.1.8:9443' WHERE id=?",
                (run_id,),
            )
            conn.execute(
                "UPDATE bugs SET status='retest',test_version=? WHERE project_id='P0001' AND number=1",
                (f"Preview run #{run_id}",),
            )
            preview._save(
                root,
                run_id=run_id,
                status="ready",
                codes={"1": "admin-preview", "5": "member-preview"},
            )
            member = preview.view(conn, "P0001", 1, 5, admin=False)
            other = preview.view(conn, "P0001", 1, 6, admin=False)
            admin = preview.view(conn, "P0001", 1, 1, admin=True)
            self.assertEqual(member.login_code, "member-preview")
            self.assertEqual(other.login_code, "")
            self.assertEqual(admin.login_code, "admin-preview")
            self.assertEqual(preview.accepted(conn, "P0001", 1)["id"], run_id)

    def test_ready_and_failure_drive_bug_state_without_touching_closed_bug(self):
        run_id = preview.enqueue("P0001", 1)
        preview._mark(run_id, "ready", url="https://192.168.1.8:9443")
        with db.connect() as conn:
            bug = conn.execute("SELECT * FROM bugs").fetchone()
            self.assertEqual(bug["status"], "retest")
            self.assertEqual(bug["test_version"], f"Preview run #{run_id}")
        preview.mark_failed(run_id, "构建失败")
        with db.connect() as conn:
            bug = conn.execute("SELECT * FROM bugs").fetchone()
            self.assertEqual(bug["status"], "modified")
            self.assertEqual(bug["test_version"], "")
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE id=?", (run_id,)
                ).fetchone()[0],
                "failed",
            )

    def test_mark_failed_enqueues_preview_web_failed_and_stopped_does_not(self):
        from bugpilot import notify

        with db.connect(write=True) as conn:
            conn.execute("UPDATE projects SET access='lan' WHERE id='P0001'")
            notify.set_enabled(conn, True)
            conn.execute(
                "INSERT OR REPLACE INTO user_wecom(user_id, wecom_userid, wecom_name) VALUES(1,'woar_admin_001','管理员')"
            )
            conn.execute("DELETE FROM notifications")
        # 1. starting 阶段失败：即使 Bug 状态未变动也应入队 preview.web_failed 并写事件
        run1 = preview.enqueue("P0001", 1)
        with patch.object(notify, "wake") as wake1:
            preview.mark_failed(run1, "npm 构建失败")
        wake1.assert_called_once()
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT event, chat_id, content FROM notifications ORDER BY id"
            ).fetchall()
            events = [
                r["text"]
                for r in conn.execute(
                    "SELECT text FROM events WHERE kind='preview' ORDER BY id"
                ).fetchall()
            ]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event"], "preview.web_failed")
        self.assertEqual(rows[0]["chat_id"], "woar_admin_001")
        self.assertIn("npm 构建失败", rows[0]["content"])
        self.assertTrue(any("npm 构建失败" in text for text in events))

        # 2. stopped 不应入队 preview.web_failed
        run2 = preview.enqueue("P0001", 1)
        with patch.object(notify, "wake") as wake2:
            preview._mark(run2, "stopped")
        wake2.assert_not_called()
        with db.connect() as conn:
            failed_count = conn.execute(
                "SELECT count(*) FROM notifications WHERE event='preview.web_failed'"
            ).fetchone()[0]
        self.assertEqual(failed_count, 1)

    def test_caddy_and_sandbox_profiles_keep_production_paths_private(self):
        config = preview.caddy_config("192.168.1.8", 9443, 19001)
        for text in (
            "https://192.168.1.8:9443",
            "bind 127.0.0.1 192.168.1.8",
            "remote_ip private_ranges",
            "reverse_proxy 127.0.0.1:19001",
        ):
            self.assertIn(text, config)
        with self.assertRaises(preview.PreviewError):
            preview.caddy_config("8.8.8.8", 9443, 19001)
        runtime = self.data / "current/.venv"
        writable = [
            self.data / "previews/active/home",
            self.data / "previews/active/source",
        ]
        profile = preview.sandbox_profile(self.data, runtime, writable, outbound=False)
        self.assertIn("(deny network-outbound)", profile)
        self.assertLess(profile.index(str(self.data)), profile.index(str(runtime)))
        self.assertNotIn("previews/active/control", profile)
        build = preview.sandbox_profile(self.data, runtime, writable, outbound=True)
        self.assertNotIn("(deny network-outbound)", build)

    @unittest.skipUnless(shutil.which("caddy"), "requires installed Caddy")
    def test_real_caddy_validates_dynamic_lan_config(self):
        folder = self.root / "caddy-check"
        folder.mkdir()
        config = folder / "Caddyfile"
        config.write_text(preview.caddy_config("192.168.1.8", 19443, 19001))
        done = subprocess.run(
            [
                shutil.which("caddy"),
                "validate",
                "--config",
                str(config),
                "--adapter",
                "caddyfile",
            ],
            env={
                "HOME": str(folder),
                "PATH": os.environ["PATH"],
                "XDG_DATA_HOME": str(folder / "data"),
                "XDG_CONFIG_HOME": str(folder / "config"),
                "XDG_CACHE_HOME": str(folder / "cache"),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_cleanup_removes_data_and_plaintext_codes(self):
        root = preview._root()
        preview._reset(root)
        preview._save(root, run_id=88, status="stopped", codes={"5": "temporary"})
        preview._cleanup(root)
        self.assertFalse((root / "home").exists())
        self.assertFalse((root / "source").exists())
        self.assertEqual(preview.state(root)["codes"], {})
        self.assertNotIn("temporary", (root / "control/state.json").read_text())

    @unittest.skipUnless(
        sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
        "requires macOS sandbox-exec",
    )
    def test_real_node_starts_inside_build_sandbox(self):
        node, npm = preview.node_tools()
        work = self.data / "previews/active/source/web"
        home = self.data / "previews/active/home"
        tmp = self.data / "previews/active/tmp"
        for path in (work, home, tmp):
            path.mkdir(parents=True)
        profile = preview.sandbox_profile(
            self.data, Path(sys.prefix), [work, home, tmp], outbound=True
        )
        done = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", profile, node, npm, "--version"],
            cwd=work,
            env={
                "HOME": str(home),
                "TMPDIR": str(tmp),
                "PATH": f"{node.parent}:/usr/bin:/bin",
            },
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(done.stdout.strip())

    @unittest.skipUnless(
        sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
        "requires macOS sandbox-exec",
    )
    def test_real_sandbox_denies_data_and_outbound_but_serves_loopback(self):
        allowed = self.root / "sandbox-allowed"
        allowed.mkdir()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        profile = preview.sandbox_profile(
            self.data, Path(sys.prefix), [allowed], outbound=False
        )
        code = r"""
import json, pathlib, socket, sys
allowed, secret, port = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), int(sys.argv[3])
report = {}
try:
    secret.read_bytes()
    report['read'] = 'allowed'
except OSError as exc:
    report['read'] = exc.errno
listener = socket.socket()
listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
listener.bind(('127.0.0.1', port))
listener.listen(1)
listener.settimeout(10)
print('ready', flush=True)
conn, _ = listener.accept()
conn.recv(1024)
conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok')
conn.close()
try:
    outbound = socket.create_connection(('127.0.0.1', port), timeout=1)
    report['outbound'] = 'allowed'
    outbound.close()
except OSError as exc:
    report['outbound'] = exc.errno
listener.close()
(allowed / 'result.json').write_text(json.dumps(report))
"""
        process = subprocess.Popen(
            [
                "/usr/bin/sandbox-exec",
                "-p",
                profile,
                sys.executable,
                "-I",
                "-c",
                code,
                str(allowed),
                str(self.data / "bugpilot.sqlite3"),
                str(port),
            ],
            env={"HOME": str(allowed), "PATH": "/usr/bin:/bin"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for _ in range(100):
                try:
                    client = socket.create_connection(("127.0.0.1", port), timeout=0.2)
                    break
                except OSError:
                    if process.poll() is not None:
                        self.fail(f"sandbox exited: {process.communicate()}")
                    time.sleep(0.05)
            else:
                self.fail("sandbox server did not listen")
            with client:
                client.sendall(b"GET /healthz HTTP/1.1\r\nHost: localhost\r\n\r\n")
                chunks = []
                while chunk := client.recv(1024):
                    chunks.append(chunk)
            self.assertTrue(b"".join(chunks).endswith(b"ok"))
            stdout, stderr = process.communicate(timeout=15)
            self.assertEqual(process.returncode, 0, stdout + stderr)
            report = json.loads((allowed / "result.json").read_text())
            self.assertNotEqual(report["read"], "allowed")
            self.assertNotEqual(report["outbound"], "allowed")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_stop_during_first_build_command_is_stopped_not_failed(self):
        req, _ = self.make_repo()
        supervisor = preview.Supervisor(req)

        def halt(instance, *args, **kwargs):
            instance.stopping = True

        with (
            patch.object(
                preview, "node_tools", return_value=(Path("/node"), Path("/npm"))
            ),
            patch.object(
                preview.Supervisor, "_command", autospec=True, side_effect=halt
            ) as command,
        ):
            supervisor.run()
        self.assertEqual(command.call_count, 1)
        self.assertEqual(preview.state(supervisor.root)["status"], "stopped")

    def test_node_selection_uses_existing_version_without_installing(self):
        prefix = self.root / "n"
        node = prefix / "n/versions/node/24.20.0/bin/node"
        npm = prefix / "n/versions/node/24.20.0/lib/node_modules/npm/bin/npm-cli.js"
        node.parent.mkdir(parents=True)
        npm.parent.mkdir(parents=True)
        node.write_text("#!/bin/sh\necho v23.0.0\n")
        node.chmod(0o700)
        npm.write_text("")
        with patch.dict(
            os.environ,
            {"N_PREFIX": str(prefix), "HOME": str(self.root / "missing-home")},
        ):
            with self.assertRaises(preview.PreviewError):
                preview.node_tools()
            node.write_text("#!/bin/sh\necho v24.20.0\n")
            self.assertEqual(preview.node_tools(), (node, npm))

    def test_node_selection_accepts_newer_24_x_and_non_n_managers(self):
        self.assertTrue(preview._node_supported("24.20.0"))
        self.assertTrue(preview._node_supported("v24.21.3"))
        self.assertFalse(preview._node_supported("24.19.9"))
        self.assertFalse(preview._node_supported("25.0.0"))
        home = self.root / "nvm-home"
        node = home / ".nvm/versions/node/v24.21.0/bin/node"
        npm = home / ".nvm/versions/node/v24.21.0/lib/node_modules/npm/bin/npm-cli.js"
        node.parent.mkdir(parents=True)
        npm.parent.mkdir(parents=True)
        node.write_text("#!/bin/sh\necho v24.21.0\n")
        node.chmod(0o700)
        npm.write_text("")
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(preview.node_tools(), (node.resolve(), npm.resolve()))


class CommitOidTest(unittest.TestCase):
    def test_accepts_bare_and_repo_prefixed_oid_only(self):
        oid = "1234567890abcdef1234567890abcdef12345678"
        self.assertEqual(repair.commit_oid(oid), oid)
        self.assertEqual(repair.commit_oid(f"bugpilot: {oid}"), oid)
        self.assertEqual(repair.commit_oid(f"bugpilot: {oid.upper()}"), oid)
        self.assertEqual(repair.commit_oid(f"bugpilot: {oid}", "bugpilot"), oid)
        self.assertEqual(repair.commit_oid(f"other: {oid}", "bugpilot"), "")
        self.assertEqual(repair.commit_oid("client: test-checkpoint"), "")
        self.assertEqual(repair.commit_oid(f"{oid} "), "")
        self.assertEqual(repair.commit_oid(None), "")
        self.assertEqual(repair.commit_oid(f"bugpilot: {oid}\nextra"), "")


class PreviewCliTest(unittest.TestCase):
    def test_serve_accepts_isolated_loopback_port(self):
        from bugpilot.__main__ import main

        with (
            patch("bugpilot.api.create_app", return_value="app"),
            patch("uvicorn.run") as serve,
        ):
            self.assertEqual(main(["serve", "--entry", "lan", "--port", "19001"]), 0)
        self.assertEqual(serve.call_args.kwargs["host"], "127.0.0.1")
        self.assertEqual(serve.call_args.kwargs["port"], 19001)

    def test_preview_worker_dispatches_without_opening_main_data(self):
        from bugpilot.__main__ import main

        with patch("bugpilot.preview.run") as run:
            self.assertEqual(main(["preview-worker", "88"]), 0)
        run.assert_called_once_with(88)


if __name__ == "__main__":
    unittest.main()
