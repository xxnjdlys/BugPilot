"""Real sandbox-exec checks for the boundary around the Pi Agent's bash tool (real ~/.bugpilot layout)."""

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from bugpilot import isolation


# A stand-in for one of the Agent's bash commands: it reports what the sandbox let it do.
STAND_IN = r"""
import json, os, pathlib, socket, subprocess, sys
work, source, port = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), int(sys.argv[3])
out = {}
def attempt(name, call):
    try:
        out[name] = call()
    except OSError as exc:
        out[name] = exc.errno
def git(*args):
    done = subprocess.run(
        ["git", "-C", str(work), *args], capture_output=True, text=True
    )
    if args[0] == "commit" and done.returncode:
        out["commit_error"] = done.stderr.strip()[-200:]
    return done.returncode
def connect():
    with socket.create_connection(("127.0.0.1", port), timeout=5) as stream:
        return stream.recv(16).decode()

attempt("child", lambda: subprocess.run(
    ["/bin/sh", "-c", "echo child"], capture_output=True, text=True
).stdout.strip())
attempt("worktree", lambda: (work / "agent.txt").write_text("changed") and "ok")
attempt("read", lambda: (work / "tracked.txt").read_text().strip())
attempt("checkout", lambda: (source / "stray.txt").write_text("x") and "ok")
attempt("hook", lambda: (source / ".git/hooks/stray").write_text("x") and "ok")
attempt("home", lambda: (pathlib.Path(os.environ["HOME"]) / "note.txt").write_text("x") and "ok")
attempt("data", lambda: pathlib.Path(os.environ["BUGPILOT_DATA"], "agent-keys.json").read_text())
attempt("pi", lambda: pathlib.Path(os.environ["BUGPILOT_PI"], "auth.json").read_text().strip())
attempt("cache", lambda: (pathlib.Path(os.environ["npm_config_cache"]) / ".probe").write_text("x") and "ok")
attempt("realpath", lambda: os.path.realpath(work / "tracked.txt"))
attempt("network", connect)
out["commit"] = git("add", "agent.txt") or git("commit", "-m", "Agent commit")
out["other_branch"] = git("update-ref", "refs/heads/main", "HEAD")
out["repair_branch"] = git("update-ref", "refs/heads/bugpilot/next", "HEAD")
(work / "agent.txt").write_text("later change")
out["stash"] = git("stash")
print(json.dumps({"out": out, "env": {
    "HOME": os.environ.get("HOME"), "TMPDIR": os.environ.get("TMPDIR"),
    "PATH": os.environ.get("PATH"), "git": os.environ.get("GIT_CONFIG_GLOBAL"),
    "keys": sorted(os.environ),
    "node_path": os.environ.get("NODE_PATH"),
    "playwright": os.environ.get("PLAYWRIGHT_BROWSERS_PATH"),
    "leaked": sorted(key for key in os.environ if key in (
        "OPENAI_API_KEY", "SSH_AUTH_SOCK", "HTTPS_PROXY", "BUGPILOT_HOME"
    )),
}}))
"""


@unittest.skipUnless(
    sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
    "requires macOS sandbox-exec",
)
class AgentIsolationTest(unittest.TestCase):
    def setUp(self):
        # The user cache directory is outside everything the Agent may write.
        cache = subprocess.check_output(
            ["/usr/bin/getconf", "DARWIN_USER_CACHE_DIR"], text=True
        ).strip()
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=cache)))
        self.home = root.resolve()
        self.data = self.home / "Library/Application Support/BugPilot"
        self.data.mkdir(parents=True)
        (self.data / "agent-keys.json").write_text("synthetic provider key")
        self.pi = self.home / ".pi" / "agent"
        self.pi.mkdir(parents=True)
        (self.pi / "auth.json").write_text("synthetic pi login\n")
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        os.environ.pop("BUGPILOT_WORKTREES", None)
        os.environ.pop("BUGPILOT_CACHE", None)
        self.source = self.home / "repo"
        self.source.mkdir()
        (self.source / "tracked.txt").write_text("baseline\n")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@localhost",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@localhost",
        }
        # The real layout: ~/.bugpilot/worktrees/<task>, private to the user.
        self.root = self.home / ".bugpilot" / "worktrees"
        self.root.mkdir(parents=True, mode=0o700)
        for args in (
            ("init", "-q", "-b", "main"),
            ("add", "."),
            ("commit", "-qm", "Baseline"),
            (
                "worktree",
                "add",
                "-q",
                "-b",
                "bugpilot/bug-P0001-1",
                str(self.root / "bug-P0001-1"),
            ),
        ):
            subprocess.run(["git", "-C", str(self.source), *args], env=env, check=True)
        self.work = self.root / "bug-P0001-1"
        self.base = self.git("rev-parse", "HEAD")
        self.session = self.home / "session"
        for name in ("home", "tmp"):
            (self.session / name).mkdir(parents=True)
        # Test programs themselves must live in the task's private sandbox.
        self.script = self.session / "tmp" / "stand-in.py"
        self.script.write_text(STAND_IN)
        listener = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(listener.close)
        self.port = listener.getsockname()[1]

        def answer():
            with listener:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    # Tests that only inspect the environment close the unused listener.
                    if listener.fileno() == -1:
                        return
                    raise
                conn.sendall(b"reachable")
                conn.close()

        threading.Thread(target=answer, daemon=True).start()

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.source), *args],
            text=True,
            env={"PATH": "/usr/bin:/bin", "HOME": str(self.home)},
        ).strip()

    def sandbox(self, argv, task, cwd=None, extra_env=None, *, readonly_git=False):
        """Run argv exactly as the guard does: inside sandbox-exec with bash_profile and bash_env."""
        profile = self.session / "bash.sb"
        profile.write_text(
            isolation.bash_profile(
                task,
                [self.source],
                self.session,
                cwd=cwd or task,
                readonly_git=readonly_git,
            )
        )
        env = {**isolation.bash_env(self.session), **(extra_env or {})}
        done = subprocess.run(
            [isolation.SANDBOX, "-p", profile.read_text(), *argv],
            cwd=cwd or task,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def run_stand_in(self, work=None):
        return self.sandbox(
            [
                sys.executable,
                str(self.script),
                str(work or self.work),
                str(self.source),
                str(self.port),
            ],
            work or self.work,
            extra_env={"BUGPILOT_DATA": str(self.data), "BUGPILOT_PI": str(self.pi)},
        )

    def test_conflict_agent_can_edit_files_but_cannot_change_git_refs_or_index(self):
        report = self.sandbox(
            [
                sys.executable,
                str(self.script),
                str(self.work),
                str(self.source),
                str(self.port),
            ],
            self.work,
            readonly_git=True,
            extra_env={"BUGPILOT_DATA": str(self.data), "BUGPILOT_PI": str(self.pi)},
        )["out"]
        self.assertEqual(report["worktree"], "ok")
        for op in ("commit", "other_branch", "repair_branch"):
            self.assertNotEqual(report[op], 0)
        self.assertEqual(self.git("rev-parse", "bugpilot/bug-P0001-1"), self.base)

    def test_default_agent_bash_profile_keeps_source_git_readonly(self):
        profile = isolation.bash_profile(self.work, [self.source], self.session)
        self.assertNotIn(".git/objects", profile)
        self.assertNotIn("refs/heads/bugpilot", profile)
        env = isolation.bash_env(self.session)
        self.assertEqual(env.get("GIT_OPTIONAL_LOCKS"), "0")
        done = subprocess.run(
            [
                isolation.SANDBOX,
                "-p",
                profile,
                sys.executable,
                str(self.script),
                str(self.work),
                str(self.source),
                str(self.port),
            ],
            cwd=self.work,
            env={**env, "BUGPILOT_DATA": str(self.data), "BUGPILOT_PI": str(self.pi)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)["out"]
        self.assertEqual(report["worktree"], "ok")
        for op in ("commit", "other_branch", "repair_branch"):
            self.assertNotEqual(report[op], 0)
        self.assertEqual(self.git("rev-parse", "bugpilot/bug-P0001-1"), self.base)

    def test_agent_bash_runs_tools_but_cannot_reach_secrets_or_other_git_data(self):
        report = self.run_stand_in()
        self.assertEqual(
            report["out"],
            {
                "child": "child",
                "worktree": "ok",
                "read": "baseline",
                "checkout": 1,
                "hook": 1,
                "home": "ok",
                "data": 1,
                "pi": 1,
                "cache": "ok",
                "realpath": str((self.work / "tracked.txt").resolve()),
                "network": "reachable",
                "commit": 0,
                "other_branch": 128,
                "repair_branch": 0,
                "stash": 1,
            },
        )
        self.assertEqual(self.git("rev-parse", "refs/heads/main"), self.base)
        agent_commit = self.git("rev-parse", "bugpilot/bug-P0001-1")
        self.assertNotEqual(agent_commit, self.base)
        self.assertEqual(
            self.git("rev-parse", "refs/heads/bugpilot/next"), agent_commit
        )
        self.assertEqual(self.git("show", "bugpilot/bug-P0001-1:agent.txt"), "changed")
        for stray in ("stray.txt", ".git/hooks/stray"):
            self.assertFalse((self.source / stray).exists())
        self.assertTrue((self.session / "home" / "note.txt").is_file())
        # The persistent package caches were created private to the user under ~/.bugpilot/cache.
        for name in ("npm", "pip", "go/mod", "go/build", "gradle", "pub", "xdg"):
            directory = self.home / ".bugpilot" / "cache" / name
            self.assertTrue(directory.is_dir(), directory)
            self.assertEqual(directory.stat().st_mode & 0o077, 0)

    def test_task_under_a_private_directory_stays_readable(self):
        # Custom roots may still point inside ~/.codex, which the Agent must not read.
        codex = self.home / ".codex"
        (codex / "worktrees").mkdir(parents=True)
        secret = codex / "auth.json"
        secret.write_text("synthetic codex login\n")
        work = codex / "worktrees" / "bug-P0002-1"
        self.git("worktree", "add", "-q", "-b", "bugpilot/bug-P0002-1", str(work))
        with patch.dict(os.environ, BUGPILOT_WORKTREES=str(codex / "worktrees")):
            report = self.run_stand_in(work)
            # Only the task opens up; the rest of that directory stays unreadable.
            probe = self.session / "tmp" / "probe.py"
            probe.write_text(f"open({str(secret)!r}).read()\n")
            profile = self.session / "probe.sb"
            profile.write_text(
                isolation.bash_profile(work, [self.source], self.session)
            )
            denied = subprocess.run(
                [
                    isolation.SANDBOX,
                    "-p",
                    profile.read_text(),
                    sys.executable,
                    str(probe),
                ],
                env=isolation.bash_env(self.session),
                cwd=work,
                capture_output=True,
                timeout=60,
            )
            self.assertNotEqual(denied.returncode, 0)
        self.assertEqual(report["out"]["read"], "baseline")
        self.assertEqual(report["out"]["commit"], 0)
        self.assertEqual(self.git("show", "bugpilot/bug-P0002-1:agent.txt"), "changed")

    def test_bugpilot_worktrees_allow_ancestor_stat_and_hide_siblings(self):
        sibling = self.root / "bug-P0009-9"
        sibling.mkdir(mode=0o700)
        sibling_file = sibling / "secret.txt"
        sibling_file.write_text("sibling worktree\n")
        secret = self.pi / "auth.json"
        probe = self.session / "tmp" / "meta_probe.py"
        probe.write_text(
            """import os, pathlib, socket, sys
work, sibling, secret, port = (
    pathlib.Path(sys.argv[1]),
    pathlib.Path(sys.argv[2]),
    pathlib.Path(sys.argv[3]),
    int(sys.argv[4]),
)
for path in (work, work.parent, work.parent.parent):
    os.lstat(path)
print(os.path.realpath(work / "tracked.txt"))
for name, path in (("sibling", sibling), ("secret", secret)):
    try:
        path.read_text()
    except OSError:
        print(name, "denied")
    else:
        print(name, "leaked")
with socket.create_connection(("127.0.0.1", port), timeout=5):
    pass
""",
            encoding="utf-8",
        )
        done = subprocess.run(
            [
                isolation.SANDBOX,
                "-p",
                isolation.bash_profile(self.work, [self.source], self.session),
                sys.executable,
                str(probe),
                str(self.work),
                str(sibling_file),
                str(secret),
                str(self.port),
            ],
            env=isolation.bash_env(self.session),
            cwd=self.work,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        text = done.stdout
        self.assertIn(str((self.work / "tracked.txt").resolve()), text)
        self.assertIn("sibling denied", text)
        self.assertIn("secret denied", text)
        self.assertIn(
            "cache", isolation.bash_profile(self.work, [self.source], self.session)
        )

    def test_private_home_checkout_and_control_files_are_not_exposed(self):
        outside = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        files = [
            self.home / "personal.txt",
            self.home / ".config/bugpilot/credentials.json",
            self.home / ".gradle/gradle.properties",
            self.source / "draft.txt",
            self.session / "control.json",
            outside / "other-session.txt",
        ]
        for path in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture")
        cache = self.home / ".gradle/caches/modules-2"
        cache.mkdir(parents=True, mode=0o700)
        (cache / "read-only").write_text("cached")
        probe = """
import json,sys,pathlib
blocked = []
for name in sys.argv[1:]:
    path = pathlib.Path(name)
    for operation in (path.read_bytes, lambda: path.write_bytes(b"changed")):
        try:
            operation()
        except PermissionError:
            blocked.append(True)
        else:
            blocked.append(False)
print(json.dumps(blocked))
"""
        results = self.sandbox(
            [sys.executable, "-c", probe, *files, cache / "read-only"], self.work
        )
        self.assertEqual(results, [True] * (2 * len(files)) + [False, True])
        self.assertTrue(all(path.read_text() == "fixture" for path in files))

    def test_reserved_local_services_are_out_of_bounds_but_local_tests_still_work(self):
        with patch.dict(os.environ, BUGPILOT_API_PORT=str(self.port)):
            profile = isolation.bash_profile(self.work, [self.source], self.session)
            self.assertIn("(deny network*)", profile)
            self.assertIn('(remote ip "*:443")', profile)
            self.assertIn('(remote ip "*:53")', profile)
            self.assertIn("(deny appleevent-send)", profile)
            result = self.sandbox(
                [
                    sys.executable,
                    "-c",
                    """import json,socket,sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1).close()
except PermissionError:
    print(json.dumps("denied"))
else:
    print(json.dumps("unexpected"))
""",
                    str(self.port),
                ],
                self.work,
            )
            self.assertEqual(result, "denied")

    def test_agent_gets_a_temporary_home_and_no_inherited_credentials(self):
        with patch.dict(
            os.environ,
            OPENAI_API_KEY="synthetic-leak",
            SSH_AUTH_SOCK="/tmp/agent.sock",
            HTTPS_PROXY="http://127.0.0.1:8080",
        ):
            report = self.run_stand_in()["env"]
        self.assertEqual(report["HOME"], str(self.session / "home"))
        self.assertEqual(report["TMPDIR"], str(self.session / "tmp"))
        self.assertEqual(report["git"], os.devnull)
        self.assertTrue(report["PATH"].endswith("/usr/bin:/bin:/usr/sbin:/sbin"))
        self.assertEqual(report["leaked"], [])
        for name in (
            "npm_config_cache",
            "PIP_CACHE_DIR",
            "GOMODCACHE",
            "GOCACHE",
            "GRADLE_USER_HOME",
            "PUB_CACHE",
            "XDG_CACHE_HOME",
        ):
            self.assertIn(name, report["keys"])
        # Playwright: the module from the global packages, the browsers under the service
        # user's HOME rather than the temporary one.
        self.assertEqual(
            report["node_path"], os.pathsep.join(isolation._GLOBAL_NODE_MODULES)
        )
        self.assertEqual(
            report["playwright"], str(self.home / "Library/Caches/ms-playwright")
        )

    def test_extra_secret_directories_such_as_a_custom_pi_agent_dir_are_denied(self):
        # Even if an operator puts a private directory inside a manager root,
        # the runtime read exception must not make it accessible.
        custom = self.home / ".n" / "custom-agent"
        custom.mkdir(parents=True)
        (custom / "auth.json").write_text("custom pi login\n")
        probe = self.session / "tmp" / "custom_probe.py"
        probe.write_text(f"open({str(custom / 'auth.json')!r}).read()\n")
        profile = self.session / "custom.sb"
        profile.write_text(
            isolation.bash_profile(
                self.work, [self.source], self.session, secrets=[custom]
            )
        )
        denied = subprocess.run(
            [isolation.SANDBOX, "-p", profile.read_text(), sys.executable, str(probe)],
            env=isolation.bash_env(self.session),
            cwd=self.work,
            capture_output=True,
            timeout=60,
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(str(custom.resolve()), profile.read_text())

    def test_untrusted_cache_and_git_overlaps_refuse_execution(self):
        with patch.dict(os.environ, BUGPILOT_CACHE=str(self.source / "cache")):
            with self.assertRaises(isolation.IsolationError):
                isolation.bash_profile(self.work, [self.source], self.session)
        for directory in (self.home / ".bugpilot/cache", self.source / ".git"):
            with self.subTest(directory=directory):
                with self.assertRaises(isolation.IsolationError):
                    isolation.bash_profile(
                        self.work,
                        [self.source],
                        self.session,
                        secrets=[directory / "private"],
                    )

    def test_profile_refuses_to_run_without_sandbox_exec(self):
        with patch.object(isolation, "SANDBOX", "/nonexistent/sandbox-exec"):
            with self.assertRaises(isolation.IsolationError):
                isolation.bash_profile(self.work, [self.source], self.session)

    def test_agent_env_includes_home_node_manager_bins_and_node_modules(self):
        nvm_bin = self.home / ".nvm/versions/node/v24.21.0/bin"
        nvm_modules = self.home / ".nvm/versions/node/v24.21.0/lib/node_modules"
        volta_bin = self.home / ".volta/bin"
        for directory in (nvm_bin, nvm_modules, volta_bin):
            directory.mkdir(parents=True)
        node = nvm_bin / "node"
        node.write_text("#!/bin/sh\necho v24.21.0\n")
        node.chmod(0o700)
        with patch.dict(os.environ, PATH=f"{nvm_bin}:/usr/bin:/bin"):
            env = isolation.bash_env(self.session)
        self.assertIn(str(nvm_bin), env["PATH"].split(os.pathsep))
        self.assertIn(str(volta_bin), env["PATH"].split(os.pathsep))
        self.assertTrue(env["PATH"].endswith("/usr/bin:/bin:/usr/sbin:/sbin"))
        self.assertIn(str(nvm_modules), env["NODE_PATH"].split(os.pathsep))

    def test_agent_env_includes_gvm_sdkman_gradle_and_fvm_default_bins(self):
        gvm_bin = self.home / ".gvm/gos/go1.24.2/bin"
        gradle_bin = self.home / ".sdkman/candidates/gradle/current/bin"
        fvm_bin = self.home / "fvm/default/bin"
        for directory in (gvm_bin, gradle_bin, fvm_bin):
            directory.mkdir(parents=True)
        env = isolation.bash_env(self.session)
        entries = env["PATH"].split(os.pathsep)
        for directory in (gvm_bin, gradle_bin, fvm_bin):
            self.assertIn(str(directory), entries)

    def test_sdkman_and_fvm_launchers_can_only_read_their_runtime(self):
        runtime_files = {
            ".sdkman/bin/sdkman-init.sh": 'source "$SDKMAN_DIR/src/sdkman-main.sh"\n',
            ".sdkman/src/sdkman-main.sh": 'cat "$SDKMAN_DIR/var/platform"\n',
            ".sdkman/var/platform": '["sdkman",',
            ".pub-cache/bin/fvm": '#!/bin/bash\ncat "$(dirname "$0")/../global_packages/fvm/bin/start"\n',
            ".pub-cache/global_packages/fvm/bin/start": '"fvm"]',
        }
        private = [
            ".sdkman/etc/config",
            ".sdkman/bin/private",
            ".pub-cache/global_packages/private/bin/start",
        ]
        for name in [*runtime_files, *private]:
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(runtime_files.get(name, "private"))
        (self.home / ".pub-cache/bin/fvm").chmod(0o700)
        command = 'source "$SDKMAN_DIR/bin/sdkman-init.sh" && fvm'
        self.assertEqual(
            self.sandbox(["/bin/bash", "-ec", command], self.work), ["sdkman", "fvm"]
        )
        probe = "import os,sys,json; print(json.dumps([os.access(p, os.R_OK) for p in sys.argv[1:]]))"
        args = [sys.executable, "-c", probe, *(self.home / name for name in private)]
        self.assertEqual(self.sandbox(args, self.work), [False] * len(private))
        self.assertTrue(
            all(
                (self.home / name).read_text() == text
                for name, text in runtime_files.items()
            )
        )

    def test_flutter_fvm_cache_cocoapods_and_sdk_lock_literals_are_configured(self):
        sdk_cache = self.home / "fvm/versions/3.41.7/bin/cache"
        sdk_bin = self.home / "fvm/versions/3.41.7/bin"
        sdk_cache.mkdir(parents=True)
        flutter_exe = sdk_bin / "flutter"
        flutter_exe.write_text("#!/bin/sh\n")
        flutter_exe.chmod(0o755)

        with (
            patch("bugpilot.host._pub_official_reachable", return_value=True),
            patch(
                "bugpilot.inspect_env.agent_tool_env",
                return_value={
                    "PATH": str(sdk_bin),
                    "FLUTTER_ROOT": str(sdk_bin.parent),
                    "FLUTTER_SUPPRESS_ANALYTICS": "true",
                },
            ),
        ):
            env = isolation.bash_env(self.session, repositories=[self.source])
        self.assertEqual(env["FVM_CACHE_PATH"], str((self.home / "fvm").resolve()))
        self.assertEqual(
            env["CP_HOME_DIR"],
            str((self.home / ".bugpilot/cache/cocoapods").resolve()),
        )
        self.assertEqual(env["COCOAPODS_DISABLE_STATS"], "true")
        self.assertIn(
            env["PUB_HOSTED_URL"],
            ("https://pub.dev", "https://pub.flutter-io.cn"),
        )
        self.assertIn(
            env["FLUTTER_STORAGE_BASE_URL"],
            ("https://storage.googleapis.com", "https://storage.flutter-io.cn"),
        )

        literals = isolation.flutter_sdk_writable_literals(self.home)
        expected_literals = {
            (sdk_cache / "engine.stamp").resolve(),
            (sdk_cache / "engine.realm").resolve(),
            (sdk_cache / "lockfile").resolve(),
        }
        self.assertTrue(expected_literals.issubset(set(literals)))
        profile = isolation.bash_profile(self.work, [self.source], self.session)
        for item in expected_literals:
            self.assertIn(f'(literal "{item}")', profile)

    def test_flutter_lock_exceptions_never_cover_protected_or_shared_files(self):
        sdk = self.home / "fvm/versions/3.41.7"
        cache = sdk / "bin/cache"
        cache.mkdir(parents=True)
        lock = cache / "lockfile"
        os.link(self.pi / "auth.json", lock)
        self.assertNotIn(lock, isolation.flutter_sdk_writable_literals(self.home))
        profile = isolation.bash_profile(
            self.work, [self.source], self.session, secrets=[sdk]
        )
        for name in ("engine.realm", "engine.stamp"):
            self.assertNotIn(f'(literal "{cache / name}")', profile)


if __name__ == "__main__":
    unittest.main()
