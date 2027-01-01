import io
import json
import os
import selectors
import shutil
from pathlib import Path
import signal
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bugpilot import db, preview, repair
from bugpilot.previews import shared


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
        requirements_file = Path(__file__).resolve().parents[1] / "requirements.txt"
        (path / "requirements.txt").write_bytes(requirements_file.read_bytes())


class RunLoggedTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = io.BytesIO()

    def check_closed(self, child):
        self.assertIsNotNone(child.returncode)
        self.assertTrue(child.stdout.closed)
        if child.stdin is not None:
            self.assertTrue(child.stdin.closed)

    def step(
        self, code, *, timeout=5, cancel=lambda: False, hold_writer=False, **kwargs
    ):
        # Exercise the real POSIX pipes/session with just this test's Python
        # snippets. The Seatbelt profile itself is exercised separately below.
        popen = subprocess.Popen

        def launch(argv, **options):
            if argv[0] != shared.isolation.SANDBOX:
                return popen(argv, **options)
            if hold_writer:
                # Simulate a writer outside the process group without creating
                # an actual detached daemon that could outlive the test.
                read, write = os.pipe()
                self.addCleanup(os.close, write)
                pipe = self.enterContext(os.fdopen(read, "rb", buffering=0))
                options["stdout"] = write
            self.child = popen(argv[3:], **options)
            if hold_writer:
                self.child.stdout = pipe
            self.addCleanup(self.check_closed, self.child)
            return self.child

        with patch.object(subprocess, "Popen", launch):
            return shared.run_logged(
                [sys.executable, "-IS", "-c", code],
                cwd=self.root,
                env={"HOME": str(self.root), "PATH": "/usr/bin:/bin"},
                profile="",
                log=self.log,
                timeout=timeout,
                cancel=cancel,
                **kwargs,
            )

    def test_duplex_pipes_larger_than_capacity_and_nonzero_exit(self):
        code, leader = self.step(
            "import sys; sys.stdout.buffer.write(b'x' * 1048576); sys.stdout.flush(); "
            "print(len(sys.stdin.buffer.read()), file=sys.stderr); sys.exit(7)",
            stdin=b"y" * 1048576,
        )
        self.assertEqual((code, leader), (7, self.child.pid))
        self.assertEqual(self.log.getvalue(), b"x" * 1048576 + b"1048576\n")

    def test_timeout_cancel_and_start_failure_release_both_pipes(self):
        sleeper = "import time; time.sleep(10)"
        with self.assertRaisesRegex(shared.Cancelled, "超时"):
            self.step(sleeper, timeout=0.1, stdin=b"x" * 1048576)
        with self.assertRaisesRegex(shared.Cancelled, "已取消"):
            self.step(sleeper, cancel=lambda: True, stdin=b"x")

        def refuse(pid):
            raise RuntimeError("revoked")

        with self.assertRaisesRegex(RuntimeError, "revoked"):
            self.step(sleeper, on_start=refuse, stdin=b"x")

    def test_leader_exit_does_not_hide_a_writer_or_leave_its_group_alive(self):
        with self.assertRaisesRegex(shared.PreviewError, "管道"):
            self.step(
                "import subprocess; "
                "print(subprocess.Popen(['/bin/sleep', '10']).pid, flush=True)"
            )
        self.assertFalse(shared.pid_exists(int(self.log.getvalue())))

    def test_writer_outside_group_cannot_keep_reader_alive(self):
        with self.assertRaisesRegex(shared.PreviewError, "管道"):
            self.step("print('done')", hold_writer=True)
        self.assertEqual(self.log.getvalue(), b"done\n")

    def test_silent_child_in_a_different_group_of_the_session_is_ended(self):
        code, leader = self.step(
            "import os, subprocess; "
            "pid = subprocess.Popen(['/bin/sleep', '10'], process_group=0, "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid; "
            "print(pid, os.getpgid(pid), os.getsid(pid))"
        )
        pid, group, session = map(int, self.log.getvalue().split())
        try:
            self.assertEqual((code, group, session), (0, pid, leader))
            self.assertFalse(shared.pid_exists(pid))
        finally:
            if shared.pid_exists(pid) and pid in shared.session_members(leader):
                shared.end_processes([pid], grace=1)

    def test_success_requires_a_readable_session_listing(self):
        with (
            patch.object(shared, "_ps", return_value=None),
            self.assertRaisesRegex(shared.PreviewError, "无法检查构建残留进程"),
        ):
            self.step("pass")

    def test_zombie_detection_preserves_the_owners_wait_status(self):
        child = subprocess.Popen(["/bin/sleep", "10"])
        try:
            self.assertEqual(shared.end_processes([child.pid], grace=0.5), [])
            self.assertEqual(child.wait(timeout=1), -signal.SIGTERM)
        finally:
            child.kill()
            child.wait(timeout=1)

    def _require_real_sandbox(self):
        if sys.platform != "darwin" or not os.access(shared.isolation.SANDBOX, os.X_OK):
            self.skipTest("requires macOS sandbox-exec")
        probe = subprocess.run(
            [
                shared.isolation.SANDBOX,
                "-p",
                "(version 1)(allow default)",
                "/usr/bin/true",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
        )
        if probe.returncode != 0:
            self.skipTest("sandbox-exec unavailable (e.g. nested sandbox)")

    def test_path_a_reparented_zombie_and_escaped_session_member_in_real_sandbox(self):
        """Path A (run #182/#183): leader exits cleanly while a zombie grandchild stays
        in pgrp=leader (making XNU killpg return EPERM) and a middle process M escapes
        into its own process group within the same session."""
        self._require_real_sandbox()
        script = (
            "import os, time\n"
            "r, w = os.pipe()\n"
            "m = os.fork()\n"
            "if m == 0:\n"
            "    os.close(r)\n"
            "    devnull = os.open(os.devnull, os.O_RDWR)\n"
            "    os.dup2(devnull, 1); os.dup2(devnull, 2); os.close(devnull)\n"
            "    g = os.fork()\n"
            "    if g == 0:\n"
            "        os.close(w); os._exit(0)\n"
            "    os.setpgid(0, 0)\n"
            "    os.waitid(os.P_PID, g, os.WEXITED | os.WNOWAIT)\n"
            "    os.write(w, b'1'); os.close(w)\n"
            "    time.sleep(5)\n"
            "    os._exit(0)\n"
            "os.close(w); os.read(r, 1); os.close(r)\n"
            "print(m, flush=True)\n"
        )
        log_path = self.root / "path-a.log"
        m_pid = 0
        try:
            with shared.RunLog(log_path) as log:
                code, leader = shared.run_logged(
                    [sys.executable, "-IS", "-c", script],
                    cwd=self.root,
                    env={"HOME": str(self.root), "PATH": "/usr/bin:/bin"},
                    profile="(version 1)(allow default)",
                    log=log,
                    timeout=5,
                    cancel=lambda: False,
                )
            m_pid = int(log_path.read_text().strip().splitlines()[0])
            self.assertEqual(code, 0)
            self.assertFalse(shared.pid_exists(m_pid))
            self.assertEqual(shared.session_members(leader), [])
        finally:
            if m_pid and shared.pid_exists(m_pid):
                shared.end_processes([m_pid], grace=1)

    def test_path_b_zombie_leader_reaped_by_kill_group_even_on_eperm(self):
        """Path B: an unreaped zombie leader causes macOS killpg to return EPERM;
        kill_group must still wait and reap the leader rather than returning early."""
        child = subprocess.Popen(
            ["/usr/bin/true"],
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            assert child.stdout is not None
            child.stdout.read()
            child.stdout.close()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and not shared._direct_child_zombie(
                child.pid
            ):
                time.sleep(0.01)
            if sys.platform == "darwin":
                self.assertEqual(
                    shared.signal_process_group(child.pid, signal.SIGKILL), "eperm"
                )
            shared.kill_group(child, grace=1)
            self.assertEqual(child.returncode, 0)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=1)

        # Even if killpg reports EPERM against a still-running child, kill_group falls
        # back to SIGKILL on the leader PID and waits to reap it.
        sleeper = subprocess.Popen(["/bin/sleep", "10"], start_new_session=True)
        try:
            with patch.object(shared, "signal_process_group", return_value="eperm"):
                shared.kill_group(sleeper, grace=1)
            self.assertIsNotNone(sleeper.returncode)
        finally:
            if sleeper.poll() is None:
                sleeper.kill()
                sleeper.wait(timeout=1)

    def test_try_exception_is_not_masked_by_finally_sweep_failure(self):
        log_path = self.root / "masked.log"
        with (
            patch.object(shared, "_ps", return_value=None),
            shared.RunLog(log_path) as log,
        ):
            self.log = log
            with self.assertRaisesRegex(shared.Cancelled, "已取消"):
                self.step("import time; time.sleep(10)", cancel=lambda: True)
        self.assertIn("无法检查构建残留进程", log_path.read_text())

    def test_eperm_fault_injection_still_enforces_surviving_member_invariant(self):
        log_path = self.root / "eperm-diag.log"
        with (
            patch.object(shared, "signal_process_group", return_value="eperm"),
            shared.RunLog(log_path) as log,
        ):
            self.log = log
            code, _ = self.step("print('ok')")
        self.assertEqual(code, 0)
        text = log_path.read_text()
        self.assertIn("ok", text)
        self.assertIn("EPERM", text)

        with (
            patch.object(shared, "signal_process_group", return_value="eperm"),
            patch.object(shared, "session_members", return_value=[999999]),
            patch.object(shared, "end_processes", return_value=[999999]),
            self.assertRaisesRegex(shared.PreviewError, "构建残留进程未退出"),
        ):
            self.log = io.BytesIO()
            self.step("pass")

    def test_real_sandbox_four_process_models_exit_cleanly(self):
        self._require_real_sandbox()
        cases = (
            ("fast-exit", "print('fast')"),
            (
                "fast-grandchild",
                "import subprocess, sys; "
                "p = subprocess.Popen([sys.executable, '-IS', '-c', 'pass'], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                "p.wait(); print('gc-done')",
            ),
            (
                "sigterm-ignoring-grandchild",
                "import os, signal, subprocess, sys; "
                "p = subprocess.Popen([sys.executable, '-IS', '-c', "
                "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)'], "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                "print(p.pid)",
            ),
            (
                "new-pgrp-grandchild",
                "import subprocess; "
                "p = subprocess.Popen(['/bin/sleep', '10'], process_group=0, "
                "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
                "print(p.pid)",
            ),
        )
        for name, script in cases:
            with self.subTest(case=name):
                log_path = self.root / f"model-{name}.log"
                with shared.RunLog(log_path) as log:
                    code, leader = shared.run_logged(
                        [sys.executable, "-IS", "-c", script],
                        cwd=self.root,
                        env={"HOME": str(self.root), "PATH": "/usr/bin:/bin"},
                        profile="(version 1)(allow default)",
                        log=log,
                        timeout=5,
                        cancel=lambda: False,
                    )
                self.assertEqual(code, 0)
                self.assertEqual(shared.session_members(leader), [])
                if name in ("sigterm-ignoring-grandchild", "new-pgrp-grandchild"):
                    pid = int(log_path.read_text().strip())
                    self.assertFalse(shared.pid_exists(pid))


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
                "INSERT INTO users VALUES(5,'tester','tester@example.invalid',0,?,?)",
                (db.digest("member-original"), "member-original"),
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos,fault,round) VALUES('P0001','BugPilot',?,'both',1,?,'',1)",
                (str(self.source), json.dumps(repos)),
            )
            conn.execute("INSERT INTO members VALUES('P0001',5)")
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,module,device,version,steps,expected,test_version,status,created_at,updated_at) "
                "VALUES('P0001',1,5,'tester','预览问题',2,'web','Mac','0.2.0','步骤','期望','','modified',?,?)",
                (db.now(), db.now()),
            )
            conn.execute(
                "INSERT INTO attachments VALUES(1,'P0001',1,'image.png','image/png')"
            )
            (self.data / "attachments/image.png").write_bytes(b"png")
            conn.execute(
                "INSERT INTO events(project_id,number,kind,actor,text,created_at,attachment_id) VALUES('P0001',1,'created','tester','提交',?,1)",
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
        # Model a separate BugPilot installation regardless of the test runner's
        # virtual environment. Only preview.snapshot sees this temporary prefix.
        runtime = SimpleNamespace(**vars(sys))
        runtime.prefix = str(self.root / ".venv")
        shutil.copyfile(
            self.source / "requirements.txt", self.root / "requirements.txt"
        )
        self.enterContext(patch.object(preview, "sys", runtime))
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

    def test_snapshot_rejects_changed_or_missing_installed_requirements(self):
        req, _ = self.make_repo()
        installed = self.root / "requirements.txt"
        for state in ("changed", "missing"):
            with self.subTest(state=state):
                if state == "changed":
                    installed.write_text("other==1.0\n")
                else:
                    installed.unlink()
                destination = self.root / state
                destination.mkdir()
                with self.assertRaisesRegex(preview.PreviewError, "Python 依赖变化"):
                    preview.snapshot(req, destination, self.root / "git-home")

    def test_clone_is_sanitized_and_never_copies_production_secrets(self):
        home = self.root / "preview-home"
        control = self.root / "control"
        snapshot = self.root / "snapshot"
        with db.connect(write=True) as original:
            rid = original.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch) "
                "VALUES('P0001',1,'merge','waiting',?,0,'bugpilot/bug-P0001-1')",
                (db.now(),),
            ).lastrowid
            original.execute(
                "INSERT INTO merge_authorizations(run_id,kind,repair_id,repository,target_branch) "
                "VALUES(?,'admin',?,'original','main')",
                (rid, self.repair_run),
            )
            original.execute(
                "INSERT INTO merge_repairs(project_id,number,source_id,admin_id,repository,target_branch,"
                "original_branch,original_fix,base,incoming,incoming_branch,paths,conflicts,tree) "
                "VALUES('P0001',1,?,1,'original','main','bugpilot/bug-P0001-1','old','base','old',"
                "'bugpilot/bug-P0001-1','[]','[]','tree')",
                (rid,),
            )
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
        self.assertEqual(
            conn.execute("SELECT count(*) FROM merge_authorizations").fetchone()[0], 0
        )
        self.assertEqual(
            conn.execute("SELECT count(*) FROM merge_repairs").fetchone()[0], 0
        )
        self.assertIsNone(
            conn.execute("SELECT id FROM runs WHERE id=?", (rid,)).fetchone()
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
        profile = preview.sandbox_profile(
            self.data, Path(sys.prefix), [allowed], outbound=False
        )
        code = r"""
import json, pathlib, socket, sys
allowed, secret = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
report = {}
try:
    secret.read_bytes()
    report['read'] = 'allowed'
except OSError as exc:
    report['read'] = exc.errno
listener = socket.socket()
listener.bind(('127.0.0.1', 0))
port = listener.getsockname()[1]
listener.listen(1)
listener.settimeout(10)
print(f'ready {port}', flush=True)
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
            ],
            env={"HOME": str(allowed), "PATH": "/usr/bin:/bin"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as ready:
                ready.register(process.stdout, selectors.EVENT_READ)
                self.assertTrue(ready.select(timeout=5), "sandbox did not signal ready")
                # The child writes a single short line. Never wait for a newline
                # if it emitted only part of the message and then stalled.
                ready_line = os.read(process.stdout.fileno(), 64)
            if not ready_line.startswith(b"ready ") or not ready_line.endswith(b"\n"):
                self.fail(
                    f"sandbox exited before listening: {ready_line!r} {process.communicate(timeout=2)}"
                )
            port = int(ready_line.split()[1])
            client = socket.create_connection(("127.0.0.1", port), timeout=2.0)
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
            process.wait(timeout=2)
            process.stdout.close()
            process.stderr.close()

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

    def test_preview_ignores_arbitrary_path_and_redirected_node_or_npm(self):
        home = self.root / "home"
        elsewhere = self.root / "unrelated"
        exe = elsewhere / "bin/node"
        npm = elsewhere / "lib/node_modules/npm/bin/npm-cli.js"
        exe.parent.mkdir(parents=True)
        npm.parent.mkdir(parents=True)
        exe.write_text("#!/bin/sh\necho v24.20.0\n")
        exe.chmod(0o700)
        npm.touch()
        base = home / ".n/n/versions/node/24.20.0"
        base.parent.mkdir(parents=True)
        base.symlink_to(elsewhere, target_is_directory=True)
        with (
            patch.dict(
                os.environ, {"HOME": str(home), "PATH": str(exe.parent)}, clear=True
            ),
            patch("bugpilot.host.homebrew_roots", return_value=(), create=True),
            patch.object(preview.subprocess, "run") as run,
        ):
            with self.assertRaises(preview.PreviewError):
                preview.node_tools()
            run.assert_not_called()
            base.unlink()
            (base / "bin").mkdir(parents=True)
            (base / "bin/node").touch(mode=0o700)
            (base / "lib").symlink_to(elsewhere / "lib", target_is_directory=True)
            with self.assertRaises(preview.PreviewError):
                preview.node_tools()
            run.assert_not_called()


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

    def test_preview_stop_and_rebind_cli_dispatch(self):
        from bugpilot.__main__ import main

        with (
            patch("bugpilot.db.setup"),
            patch("bugpilot.preview.stop") as stop,
            patch("bugpilot.preview.rebind_lan") as rebind_lan,
        ):
            self.assertEqual(main(["preview-stop"]), 0)
            self.assertEqual(main(["preview-rebind", "--ip", "192.168.1.20"]), 0)
        stop.assert_called_once_with()
        rebind_lan.assert_called_once_with("192.168.1.20")


class PreviewRebindTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.previews = self.root / "previews"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.home),
                    "BUGPILOT_PREVIEWS": str(self.previews),
                    "BUGPILOT_LAN_IP": "192.168.1.20",
                },
                clear=False,
            )
        )
        db.setup()

    def _write_active(self, payload: dict, caddyfile: str = ""):
        control = self.previews / "active" / "control"
        control.mkdir(parents=True, exist_ok=True)
        (control / "state.json").write_text(json.dumps(payload))
        if caddyfile:
            (control / "Caddyfile").write_text(caddyfile)

    def test_rebind_lan_stops_stale_project_static_preview_and_wakes_replacement(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos) "
                "VALUES('P0001','demo',?,'lan',1,'[]')",
                (str(self.root),),
            )
        # No lan_ip field in state.json: falls back to Caddyfile bind IP.
        self._write_active(
            {
                "run_id": 12,
                "project_id": "P0001",
                "number": None,
                "kind": "static",
                "status": "ready",
                "access": "lan",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            },
            caddyfile="https://192.168.1.10:18443 {\n\tbind 127.0.0.1 192.168.1.10\n}\n",
        )
        fake_entry = type("Entry", (), {"platform": "static"})()
        fake_view = type("View", (), {"platforms": [fake_entry]})()
        with (
            patch.object(preview, "stop", return_value=True) as stop,
            patch.object(preview, "project_view", return_value=fake_view),
            patch.object(preview, "enqueue_project_static", return_value=62) as enqueue,
            patch.object(preview, "wake") as wake,
        ):
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        stop.assert_called_once_with(expected_run_id=12)
        enqueue.assert_called_once()
        # Rebind passes conn=None so enqueue_project_static acquires flock before SQLite write lock.
        self.assertIsNone(enqueue.call_args.args[0])
        wake.assert_called_once_with(62, lan_ip="192.168.1.20")

    def test_rebind_lan_skips_healthy_matching_ip_loopback_and_non_private_ip(self):
        self._write_active(
            {
                "run_id": 30,
                "project_id": "P0001",
                "number": None,
                "kind": "static",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.20",
                "url": "https://192.168.1.20:18443",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        with (
            patch.object(preview, "_supervisor_alive", return_value=True),
            patch.object(preview, "_pid_exists", return_value=True),
            patch.object(preview, "_current_domain_cert", return_value=("", 0)),
            patch.object(preview, "stop") as stop,
        ):
            self.assertFalse(preview.lan_binding_stale("192.168.1.20"))
            self.assertFalse(preview.rebind_lan("192.168.1.20"))
            # Non-private IP is rejected without disturbing the running preview.
            self.assertFalse(preview.lan_binding_stale("8.8.8.8"))
            self.assertFalse(preview.rebind_lan("8.8.8.8"))
        stop.assert_not_called()

        self._write_active(
            {
                "run_id": 31,
                "project_id": "P0001",
                "number": None,
                "kind": "static",
                "status": "ready",
                "access": "loopback",
                "lan_ip": "",
            }
        )
        with (
            patch.object(preview, "_current_domain_cert") as cert_check,
            patch.object(preview, "stop") as stop,
        ):
            self.assertFalse(preview.lan_binding_stale("192.168.1.20"))
            self.assertFalse(preview.rebind_lan("192.168.1.20"))
        cert_check.assert_not_called()
        stop.assert_not_called()

    def test_lan_binding_stale_fast_path_and_process_or_starting_states(self):
        # No active state.json: fast False with zero subprocess checks.
        with (
            patch.object(preview, "_current_domain_cert") as cert_check,
            patch.object(preview, "_supervisor_alive") as alive_check,
        ):
            self.assertFalse(preview.lan_binding_stale("192.168.1.20"))
        cert_check.assert_not_called()
        alive_check.assert_not_called()

        # Ready LAN preview on matching IP, but caddy process died -> stale & rebind.
        self._write_active(
            {
                "run_id": 35,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.20",
                "url": "https://192.168.1.20:18443",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        with (
            patch.object(preview, "_current_domain_cert", return_value=("", 0)),
            patch.object(preview, "_supervisor_alive", return_value=True),
            patch.object(preview, "_pid_exists", return_value=False),
            patch.object(preview, "stop", return_value=True) as stop,
            patch.object(preview, "enqueue", return_value=36) as enqueue,
            patch.object(preview, "wake") as wake,
        ):
            self.assertTrue(preview.lan_binding_stale("192.168.1.20"))
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        stop.assert_called_once_with(expected_run_id=35)
        enqueue.assert_called_once_with("P0002", 5, allow_retest=True)
        wake.assert_called_once_with(36, lan_ip="192.168.1.20")

        # Starting LAN preview: matching IP + alive supervisor stays undisturbed; moved IP rebinds.
        self._write_active(
            {
                "run_id": 37,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "starting",
                "access": "lan",
                "lan_ip": "192.168.1.20",
                "supervisor_pid": 11111,
                "caddy_pid": 0,
            }
        )
        with patch.object(preview, "_supervisor_alive", return_value=True):
            self.assertFalse(preview.lan_binding_stale("192.168.1.20"))
            self.assertTrue(preview.lan_binding_stale("192.168.1.30"))

    def test_rebind_lan_stops_stale_issue_preview_and_re_enqueues_with_allow_retest(
        self,
    ):
        self._write_active(
            {
                "run_id": 40,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.10",
                "url": "https://192.168.1.10:18443",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        with (
            patch.object(preview, "stop", return_value=True) as stop,
            patch.object(preview, "enqueue", return_value=41) as enqueue,
            patch.object(preview, "wake") as wake,
        ):
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        stop.assert_called_once_with(expected_run_id=40)
        enqueue.assert_called_once_with("P0002", 5, allow_retest=True)
        wake.assert_called_once_with(41, lan_ip="192.168.1.20")

    def test_rebind_lan_refreshes_when_custom_domain_cert_or_url_changes(self):
        self._write_active(
            {
                "run_id": 50,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.20",
                "url": "https://lan.example.com:18443",
                "domain_cert_mtime": 1000,
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        # Custom domain removed: URL host no longer matches expected IP.
        with (
            patch.object(preview, "_supervisor_alive", return_value=True),
            patch.object(preview, "_pid_exists", return_value=True),
            patch.object(preview, "_current_domain_cert", return_value=("", 0)),
            patch.object(preview, "stop", return_value=True) as stop,
            patch.object(preview, "enqueue", return_value=51) as enqueue,
            patch.object(preview, "wake") as wake,
        ):
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        stop.assert_called_once_with(expected_run_id=50)
        enqueue.assert_called_once_with("P0002", 5, allow_retest=True)
        wake.assert_called_once_with(51, lan_ip="192.168.1.20")

        # Custom domain renewed: cert mtime changed on same domain & IP.
        with (
            patch.object(preview, "_supervisor_alive", return_value=True),
            patch.object(preview, "_pid_exists", return_value=True),
            patch.object(
                preview,
                "_current_domain_cert",
                return_value=("lan.example.com", 2000),
            ),
            patch.object(preview, "stop", return_value=True) as stop,
            patch.object(preview, "enqueue", return_value=52) as enqueue,
            patch.object(preview, "wake") as wake,
        ):
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        stop.assert_called_once_with(expected_run_id=50)
        enqueue.assert_called_once_with("P0002", 5, allow_retest=True)
        wake.assert_called_once_with(52, lan_ip="192.168.1.20")

        # Legacy state missing domain_cert_mtime must still refresh when cert exists.
        self._write_active(
            {
                "run_id": 53,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.20",
                "url": "https://lan.example.com:18443",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        with (
            patch.object(preview, "_supervisor_alive", return_value=True),
            patch.object(preview, "_pid_exists", return_value=True),
            patch.object(
                preview,
                "_current_domain_cert",
                return_value=("lan.example.com", 2000),
            ),
        ):
            self.assertTrue(preview.lan_binding_stale("192.168.1.20"))

        # Ready state with empty URL is treated as mismatched, never silently healthy.
        self._write_active(
            {
                "run_id": 54,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.20",
                "url": "",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        with (
            patch.object(preview, "_supervisor_alive", return_value=True),
            patch.object(preview, "_pid_exists", return_value=True),
            patch.object(preview, "_current_domain_cert", return_value=("", 0)),
        ):
            self.assertTrue(preview.lan_binding_stale("192.168.1.20"))

    def test_rebind_lan_aborts_when_stop_returns_false_and_rolls_back_wake_error(self):
        self._write_active(
            {
                "run_id": 60,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.10",
                "url": "https://192.168.1.10:18443",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        # If stop() indicates the preview was already stopped/replaced by another actor,
        # rebind_lan must not resurrect or re-enqueue it.
        with (
            patch.object(preview, "stop", return_value=False) as stop,
            patch.object(preview, "enqueue") as enqueue,
            patch.object(preview, "wake") as wake,
        ):
            self.assertFalse(preview.rebind_lan("192.168.1.20"))
        stop.assert_called_once_with(expected_run_id=60)
        enqueue.assert_not_called()
        wake.assert_not_called()

        # Real stop() returns True when stopping an active preview, and False when
        # state.json is already stopped, swapped, or the DB run was already stopped.
        self._write_active(
            {
                "run_id": 60,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "supervisor_pid": 0,
            }
        )
        self.assertTrue(preview.stop(expected_run_id=60))
        self.assertFalse(preview.stop(expected_run_id=60))
        self.assertFalse(preview.stop(expected_run_id=61))

        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos) "
                "VALUES('P0002','demo',?,'lan',1,'[]')",
                (str(self.root),),
            )
            cursor = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES('P0002',NULL,'preview','stopped','2026-01-01T00:00:00Z',1,'main','[]')"
            )
            stopped_run_id = int(cursor.lastrowid)
        self._write_active(
            {
                "run_id": stopped_run_id,
                "project_id": "P0002",
                "number": None,
                "kind": "static",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.10",
                "supervisor_pid": 0,
            }
        )
        with patch.object(preview, "wake") as wake:
            self.assertFalse(preview.rebind_lan("192.168.1.20"))
        wake.assert_not_called()
        self.assertEqual(preview.state()["status"], "stopped")

        # Re-enqueue failure (e.g. closed bug) logs error and returns True without waking.
        self._write_active(
            {
                "run_id": 61,
                "project_id": "P0002",
                "number": 9,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.10",
                "url": "https://192.168.1.10:18443",
                "supervisor_pid": 0,
            }
        )
        with patch.object(preview, "wake") as wake:
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        wake.assert_not_called()
        log_text = (self.home / "logs" / "preview-supervisor.log").read_text()
        self.assertIn("重绑后重新入队失败", log_text)

        # If wake() raises OSError after enqueue, mark_failed & state reset release the slot.
        self._write_active(
            {
                "run_id": 62,
                "project_id": "P0002",
                "number": 5,
                "kind": "web",
                "status": "ready",
                "access": "lan",
                "lan_ip": "192.168.1.10",
                "url": "https://192.168.1.10:18443",
                "supervisor_pid": 11111,
                "caddy_pid": 22222,
            }
        )
        with (
            patch.object(preview, "stop", return_value=True),
            patch.object(
                preview,
                "enqueue",
                side_effect=lambda *a, **kw: (
                    self._write_active({"run_id": 63, "status": "starting"}) or 63
                ),
            ),
            patch.object(preview, "wake", side_effect=OSError("spawn failed")),
            patch.object(preview, "mark_failed") as mark_failed,
        ):
            self.assertTrue(preview.rebind_lan("192.168.1.20"))
        mark_failed.assert_called_once()
        self.assertEqual(mark_failed.call_args.args[0], 63)
        self.assertEqual(preview.state()["status"], "failed")
        log_text = (self.home / "logs" / "preview-supervisor.log").read_text()
        self.assertIn("spawn failed", log_text)

    def test_wake_injects_validated_lan_ip_and_rejects_invalid_ip(self):
        with patch("subprocess.Popen") as popen:
            preview.wake(77, lan_ip=" 192.168.1.25 ")
            self.assertEqual(
                popen.call_args.kwargs["env"]["BUGPILOT_LAN_IP"], "192.168.1.25"
            )
            preview.wake(78)
            self.assertIsNone(popen.call_args.kwargs["env"])
        with self.assertRaises(preview.PreviewError):
            preview.wake(79, lan_ip="8.8.8.8")

    def test_enqueue_allow_retest_supports_multi_platform_rebind(self):
        repo_dir = self.root / "demo-repo"
        (repo_dir / "web").mkdir(parents=True)
        (repo_dir / "src/bugpilot").mkdir(parents=True)
        (repo_dir / "web/package.json").write_text('{"name":"bugpilot-web"}')
        (repo_dir / "web/package-lock.json").write_text("{}")
        (repo_dir / "src/bugpilot/__main__.py").write_text("")
        repos = [{"name": "demo-repo", "path": str(repo_dir), "branch": "main"}]
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO users(name,code_hash,admin,email) VALUES('admin','h',1,'a@example.com')"
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos) "
                "VALUES('P0001','demo',?,'lan',1,?)",
                (str(repo_dir), json.dumps(repos)),
            )
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,"
                "priority,module,device,version,steps,expected,status,created_at,updated_at) "
                "VALUES('P0001',1,1,'admin','desc',1,'','','','','','retest',"
                "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES('P0001',1,'commit','modified','2026-01-01T00:00:00Z',1,'bugpilot/bug-1-1',?)",
                (json.dumps(["demo-repo: " + "a" * 40]),),
            )
        with self.assertRaises(preview.PreviewError):
            preview.enqueue("P0001", 1)
        run_id = preview.enqueue("P0001", 1, allow_retest=True)
        self.assertGreater(run_id, 0)


if __name__ == "__main__":
    unittest.main()
