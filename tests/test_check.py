"""Behavior of the incremental verifier. Never run the real suite recursively."""

from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from scripts import check


class GitChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(check, "ROOT", self.root))
        self.enterContext(chdir(self.root))
        self.enterContext(patch.dict(os.environ, check._clean_base_env(), clear=True))
        self.git("init", "-qb", "main")
        (self.root / "tests").mkdir()
        (self.root / ".node-version").write_text("24.20.0\n")
        self.test = self.root / "tests/test_probe.py"
        self.good = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_data(self):\n        self.assertTrue(True)\n"
        self.test.write_text(self.good)
        (self.root / "note.md").write_text("initial\n")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "base",
        )

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.root, *args])

    def test_staged_runs_index_contents_in_disposable_root_and_honors_alternate_index(
        self,
    ):
        main_index = self.root / ".git/index"
        original = main_index.read_bytes()
        alternate = self.root / ".git/alternate index"
        shutil.copyfile(main_index, alternate)
        os.environ["GIT_INDEX_FILE"] = str(alternate)
        self.test.write_text(self.good.replace("True)", "False)"))
        self.git("add", "tests")
        self.test.write_text(self.good)
        alternate_before = alternate.read_bytes()
        errors = io.StringIO()
        with (
            chdir(self.root / "tests"),
            patch.dict(
                os.environ,
                GIT_INDEX_FILE="../.git/alternate index",
                GIT_DIR="unrelated/.git",
                GIT_WORK_TREE="unrelated",
            ),
            patch.object(check, "_node_bin_dir", return_value=None),
            redirect_stderr(errors),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(check.main(["--staged"]), 1)
            self.assertIn("AssertionError", errors.getvalue())
        self.assertEqual(main_index.read_bytes(), original)
        self.assertEqual(alternate.read_bytes(), alternate_before)
        self.assertEqual(self.test.read_text(), self.good)
        self.assertFalse((self.root / ".ruff_cache").exists())

    def test_staged_ignores_unstaged_errors_and_checks_whitespace(self):
        self.test.write_text("# $Id$\n" + self.good)
        self.git("add", ".")
        (self.root / ".gitattributes").write_text("*.py ident -whitespace\n")
        placeholder = self.root / "tests/test_unstaged.py"
        placeholder.write_text("uncommitted\n")
        self.git("add", "-N", "tests/test_unstaged.py")
        with tempfile.TemporaryDirectory() as tmp:
            check._export_index(Path(tmp), set(check._collect_git_changes(staged=True)))
            self.assertFalse((Path(tmp) / "tests/test_unstaged.py").exists())
            self.assertEqual(
                (Path(tmp) / "tests/test_probe.py").read_bytes(),
                self.git("show", ":tests/test_probe.py"),
            )
        self.test.write_text("not valid python\n")
        with (
            patch.object(check, "_node_bin_dir", return_value=None),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(check.main(["--staged"]), 0)
        self.test.write_text("# trailing space  \n" + self.good)
        self.git("add", "tests/test_probe.py")
        with redirect_stderr(io.StringIO()), patch.object(check, "_check") as run:
            self.assertEqual(check.main(["--staged"]), 1)
            run.assert_not_called()

    def test_status_rename_delete_untracked_and_subdirectory_paths(self):
        self.git("mv", "tests/test_probe.py", "tests/test_renamed.py")
        (self.root / "note.md").unlink()
        (self.root / ".python-version").touch()
        renamed = ["tests/test_probe.py", "tests/test_renamed.py"]
        with chdir(self.root / "tests"):
            self.assertEqual(check._collect_git_changes(staged=True), renamed)
            self.assertEqual(
                check._collect_git_changes(staged=False),
                [".python-version", "note.md", *renamed],
            )
            self.assertEqual(
                check._explicit_paths(
                    [
                        "./test_renamed.py",
                        "../.python-version",
                        str(self.root / ".node-version"),
                    ]
                ),
                [".node-version", ".python-version", "tests/test_renamed.py"],
            )
            for invalid in ["../../elsewhere", ".", ""]:
                with self.assertRaises(ValueError):
                    check._explicit_paths([invalid])
        tests = {"test_renamed"}
        self.assertEqual(
            check._derive_backend_tests(self.root, set(renamed), tests), tests
        )
        with self.assertRaises(ValueError):
            check._derive_backend_tests(self.root, {"tests/test_site.py"}, tests)

    def test_restaging_the_same_path_invalidates_success(self):
        def stage(text):
            (self.root / "note.md").write_text(text)
            self.git("add", "note.md")
            return 0

        stage("first\n")
        with (
            patch.object(check, "_check", side_effect=lambda *_: stage("second\n")),
            redirect_stderr(io.StringIO()) as err,
        ):
            self.assertEqual(check.main(["--staged"]), 1)
            self.assertIn("暂存区发生变化", err.getvalue())

    def test_default_l0_and_required_tool_fail_before_spawning(self):
        (self.root / "note.md").write_text("just docs\n")
        with (
            patch.object(check, "_run_isolated_unittest") as start,
            redirect_stdout(io.StringIO()) as log,
        ):
            self.assertEqual(check.main([]), 0)
            self.assertIn("L0", log.getvalue())
            self.test.write_text(self.good + "# new\n")
            with (
                patch.object(
                    check, "_ruff_bin", side_effect=RuntimeError("Ruff missing")
                ),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(check.main([]), 1)
                self.assertIn("Ruff missing", err.getvalue())
            start.assert_not_called()
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            check.main(["--backend-only", "--frontend-only"])
        self.assertEqual(error.exception.code, 2)

    def test_global_middleware_only_escalates_when_its_ast_changes(self):
        api = "src/bugpilot/api.py"
        file = self.root / api
        file.parent.mkdir(parents=True)
        original = '@app.middleware("http")\nasync def guard(request):\n    return check(request)\n'
        file.write_text(original)
        self.git("add", "src")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "guard",
        )
        file.write_text("# comment\n" + original + "\ndef route(): pass\n")
        self.assertFalse(check._requires_full(self.root, {api}))
        file.write_text(original.replace("check(request)", "None"))
        self.assertTrue(check._requires_full(self.root, {api}))
        file.write_text("")
        self.assertTrue(check._requires_full(self.root, {api}))


class SelectionTests(unittest.TestCase):
    def setUp(self):
        self.root = check.ROOT
        self.tests = {p.stem for p in (self.root / "tests").glob("test_*.py")}
        # Model the actual imports without repeatedly parsing the entire suite.
        self.tree = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = self.tree / "src/bugpilot"
        source.mkdir(parents=True)
        (source / "project_views.py").touch()
        (source / "mcp_server.py").write_text("from . import project_views\n")
        (source / "schedule.py").touch()
        tests = self.tree / "tests"
        tests.mkdir()
        imports = {
            "test_scan_schedule_api": "from bugpilot import schedule",
            "test_preview_flow": "def setUp():\n    from test_worker import WorkerTest",
            "test_release_merge": "import test_worker",
            "test_build_preview": "from test_wechat_preview import WechatCase\nclass Build(WechatCase): pass",
            "test_apk": "from tests.test_build_preview import Build",
            "test_ipa": "from .test_apk import ApkCase",
            "test_install_link": "import test_ipa",
        }
        for name in (
            "test_host",
            "test_guides",
            "test_agents_api",
            "test_cli_ui",
            "test_worker",
        ):
            imports[name] = "import pi_stub"
        for name in self.tests | {"pi_stub"}:
            (tests / f"{name}.py").write_text(imports.get(name, ""))

    def backend(self, *paths):
        return check._derive_backend_tests(self.tree, set(paths), self.tests)

    def test_api_bundle_source_dependencies_and_hubs(self):
        for name in ("api", "models", "project_views"):
            with self.subTest(name=name):
                selected = self.backend(f"src/bugpilot/{name}.py")
                self.assertTrue(
                    {"test_scan_schedule_api", "test_api", "test_lists"} <= selected
                )
                self.assertNotIn("test_wechat_preview", selected)
        self.assertIn(
            "test_scan_schedule_api", self.backend("src/bugpilot/schedule.py")
        )
        self.assertIn("test_mcp", self.backend("src/bugpilot/project_views.py"))

    def test_imports_inside_setup_inheritance_and_transitive_users(self):
        self.assertTrue(
            {"test_worker", "test_preview_flow", "test_release_merge"}
            <= self.backend("tests/test_worker.py")
        )
        self.assertTrue(
            {
                "test_wechat_preview",
                "test_build_preview",
                "test_apk",
                "test_ipa",
                "test_install_link",
            }
            <= self.backend("tests/test_wechat_preview.py")
        )
        self.assertTrue(
            {
                "test_host",
                "test_guides",
                "test_agents_api",
                "test_cli_ui",
                "test_release_merge",
            }
            <= self.backend("tests/pi_stub.py")
        )
        self.assertEqual(self.backend("tests/test_team.py"), {"test_team"})

    def test_resources_have_real_consumers_and_unknown_scripts_fail(self):
        for path, test in (
            ("src/bugpilot/previews/ci_preview.cjs", "test_wechat_preview"),
            (
                "src/bugpilot/previews/miniprogram-ci/package-lock.json",
                "test_wechat_preview",
            ),
            ("src/bugpilot/pi/bugpilot_guard.ts", "test_pi_agent"),
            ("tests/browser.cjs", "test_worker"),
            ("get-started.md", "test_install"),
            ("LICENSE", "test_agent_connect"),
            ("scripts/check.py", "test_check"),
        ):
            self.assertIn(test, self.backend(path))
            self.assertFalse(check._web_commands(self.root, {path}, False))
        with self.assertRaises(ValueError):
            self.backend("src/bugpilot/unmapped.cjs")

    def test_frontend_related_or_full_with_build_and_contract(self):
        for path in (
            "web/src/styles.scss",
            "web/src/router.ts",
            "web/src/views/IssuesView.vue",
            "web/public/icon.svg",
            "web/src/deleted.ts",
            ".node-version",
        ):
            commands = check._web_commands(self.root, {path}, False)
            self.assertTrue(
                {"web:typecheck", "web:build", "web:vitest"} <= commands.keys(), path
            )
        related = check._web_commands(
            self.root, {"web/tests/toast-message.spec.ts"}, False
        )
        self.assertIn("--passWithNoTests=false", related["web:vitest:related"])
        self.assertNotIn("web:schema:check", related)
        self.assertNotIn("web:build", related)
        for path in (
            "src/bugpilot/models.py",
            "src/bugpilot/api.py",
            "web/src/schema.d.ts",
        ):
            self.assertIn(
                "web:schema:check", check._web_commands(self.root, {path}, False)
            )
        self.assertIn("web:schema:check", check._web_commands(self.root, set(), True))

    def test_related_zero_hits_fall_back_but_real_failure_stays_red(self):
        zero = check.TaskResult(
            "web:vitest:related", False, 1.0, "No test files found, exiting with code 1"
        )
        success = check.TaskResult("web:vitest", True, 1.0, "passed")
        with patch.object(
            check, "_run_process_group", side_effect=[zero, success]
        ) as run:
            result = check._run_command(
                self.root, zero.label, [], {}, threading.Event()
            )
            self.assertTrue(result.ok)
            self.assertEqual(run.call_args.args[1], check._VITEST_ALL)
        bad = check.TaskResult(zero.label, False, 0, "AssertionError")
        with patch.object(check, "_run_process_group", return_value=bad) as run:
            result = check._run_command(
                self.root, zero.label, [], {}, threading.Event()
            )
            self.assertFalse(result.ok)
            run.assert_called_once()

    def test_auto_l2_schedules_both_stacks_and_site(self):
        def record(label, *args, **kwargs):
            return check.TaskResult(label, True, 0.1, "Ran 1 test in 0.1s\nOK\n")

        for changed in (
            [".python-version"],
            ["src/bugpilot/security.py"],
            ["src/bugpilot/previews/shared.py"],
            ["src/bugpilot/notify.py", "src/bugpilot/team.py", "src/bugpilot/site.py"],
        ):
            self.assertTrue(check._requires_full(self.root, set(changed)))
        with (
            chdir(self.root),
            patch.object(check, "_run_process_group", side_effect=record) as run,
            patch.object(check, "_node_bin_dir", return_value=self.root),
            patch.object(check.sys, "platform", "darwin"),
            patch.object(check.Path, "is_file", return_value=True),
            patch.object(check.os, "access", return_value=True),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(check.main(["--files", ".python-version"]), 0)
            labels = {call.args[0] for call in run.call_args_list}
        self.assertEqual(
            {f"unittest:{m}" for m in self.tests},
            {k for k in labels if k.startswith("unittest:")},
        )
        self.assertTrue(
            {
                "node:site.test.mjs",
                "node:browser",
                "node:guard",
                "web:vitest",
                "web:lint",
                "web:format:check",
                "web:build",
                "web:typecheck",
                "web:schema:check",
                "ruff:check",
                "ruff:format",
            }
            <= labels
        )

    def test_unsupported_platform_does_not_report_a_complete_regression(self):
        for platform in ("linux", "win32"):
            with (
                self.subTest(platform=platform),
                patch.object(check.sys, "platform", platform),
                redirect_stderr(io.StringIO()) as err,
            ):
                self.assertEqual(check.main(["--full"]), 1)
                self.assertIn("Seatbelt", err.getvalue())


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def executable(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\n{text}\n")
        path.chmod(0o755)
        return path

    def test_manager_fallback_checks_actual_version_and_backend_path(self):
        from bugpilot import host

        def version(argv, **kwargs):
            self.assertEqual(argv[1:], ["-v"])
            reply = Path(argv[0]).read_text().split()[-1]
            return subprocess.CompletedProcess(argv, 0, reply + "\n")

        wrong = self.executable("wrong/node", "echo v18.0.0")
        (self.root / ".node-version").write_text("24.20.0\n")
        brew = self.root / "brew"
        with (
            patch.dict(
                os.environ, HOME=str(self.root), PATH=str(wrong.parent), N_PREFIX=""
            ),
            patch.object(host, "homebrew_roots", return_value=(brew,)),
            patch.object(check.subprocess, "run", side_effect=version),
        ):
            for folder in (
                ".n/n/versions/node/24.20.0",
                ".nvm/versions/node/v24.20.0",
                ".local/share/fnm/node-versions/v24.20.0/installation",
                ".local/share/mise/installs/node/24.20.0",
                ".volta/tools/image/node/24.20.0",
                ".asdf/installs/nodejs/24.20.0",
                "brew/Cellar/node@24/24.20.0_1",
            ):
                with self.subTest(folder=folder):
                    path = self.executable(f"{folder}/bin/node", "echo v24.20.0")
                    self.assertEqual(check._node_bin_dir(self.root), path.parent)
                    path.unlink()
            self.executable(".nvm/versions/node/v24.20.0/bin/node", "echo v20")
            self.assertIsNone(check._node_bin_dir(self.root))

    def test_venv_symlink_and_environment_isolation(self):
        py = self.root / "outside venv/bin/python"
        py.parent.mkdir(parents=True)
        py.symlink_to(sys.executable)
        ruff = self.executable("outside venv/bin/ruff", "exit 0")
        with (
            patch.object(check, "ROOT", self.root),
            patch.object(sys, "executable", str(py)),
        ):
            self.assertEqual(check._python_bin(), py)
            self.assertEqual(check._ruff_bin(py), ruff)
        with patch.dict(
            os.environ,
            BUGPILOT_NO_PROMPT="1",
            BUGPILOT_LIVE_TEST="1",
            PYTHONSAFEPATH="1",
            PYTHONPATH="wrong",
            GIT_INDEX_FILE="wrong",
            HTTPS_PROXY="wrong",
            NODE_OPTIONS="wrong",
            TERM="dumb",
        ):
            env = check._clean_base_env(py.parent)
        for key in (
            "BUGPILOT_NO_PROMPT",
            "BUGPILOT_LIVE_TEST",
            "PYTHONSAFEPATH",
            "GIT_INDEX_FILE",
            "HTTPS_PROXY",
            "TERM",
            "NODE_OPTIONS",
        ):
            self.assertNotIn(key, env)
        with patch.object(check, "_run_process_group") as run:
            check._run_isolated_unittest(
                self.root, py, "test_probe", env, threading.Event()
            )
        passed = run.call_args.kwargs["env"]
        self.assertEqual(passed["BUGPILOT_LAN_IP"], "")
        self.assertEqual(passed["PATH"].split(os.pathsep)[0], str(py.parent))
        self.assertIn(str(self.root), passed["PYTHONPATH"].split(os.pathsep))

    def test_longer_timeout_is_limited_to_heavy_macos_actions_modules(self):
        for platform, actions, module, seconds in (
            ("darwin", "true", "test_release_merge", 420),
            ("darwin", "true", "test_wechat_preview", 420),
            ("darwin", "true", "test_cli", 420),
            ("darwin", "true", "test_probe", 240),
            ("darwin", "false", "test_release_merge", 240),
            ("linux", "true", "test_release_merge", 240),
        ):
            with (
                self.subTest(platform=platform, actions=actions, module=module),
                patch.object(sys, "platform", platform),
                patch.dict(os.environ, GITHUB_ACTIONS=actions),
                patch.object(check, "_run_process_group") as run,
            ):
                check._run_isolated_unittest(
                    self.root, Path(sys.executable), module, {}, threading.Event()
                )
                self.assertEqual(run.call_args.kwargs["timeout"], seconds)

    def test_unittest_report_distinguishes_live_skips_and_empty_modules(self):
        result = check.TaskResult(
            "unittest:test_worker",
            True,
            0.1,
            "a ... skipped '显式启用后调用本机真实 Pi 模型'\nb ... skipped 'requires Caddy'\nRan 3 tests in 0.1s\nOK (skipped=2)",
        )
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check._report([result], time.monotonic()), 0)
            self.assertIn("真实模型关闭 1", out.getvalue())
            self.assertIn("requires Caddy", out.getvalue())
        empty = check.TaskResult(result.label, True, 0, "Ran 0 tests in 0s\nOK")
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(check._report([empty], time.monotonic()), 1)


class ProcessTests(unittest.TestCase):
    def run_child(self, source, **options):
        return check._run_process_group(
            "probe",
            [sys.executable, "-S", "-c", source],
            cwd=check.ROOT,
            env=check._clean_base_env(),
            **options,
        )

    def test_normal_and_nonzero_exit(self):
        self.assertTrue(self.run_child("print('ok')").ok)
        result = self.run_child("print('failed'); raise SystemExit(7)")
        self.assertFalse(result.ok)
        self.assertIn("failed", result.output)

    def test_successful_leader_does_not_leave_a_background_writer(self):
        for group in (-1, 0):
            with self.subTest(process_group=group):
                result = self.run_child(f"""
import subprocess, sys
subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(6)'], process_group={group})
""")
                self.assertFalse(result.ok)
                self.assertIn("同会话进程", result.output)
                self.assertLess(result.elapsed, 3)

    def test_timeout_with_inherited_output_in_another_session(self):
        # This grandchild cannot be reached through the leader's process group.
        source = """
import subprocess, sys, time
child = subprocess.Popen([sys.executable, '-S', '-c', 'import time; time.sleep(6)'], start_new_session=True)
print(child.pid, flush=True)
time.sleep(6)
"""
        result = self.run_child(source, timeout=0.5)
        pid = int(result.output.strip().splitlines()[-1])
        try:
            self.assertFalse(result.ok)
            self.assertIn("TIMEOUT", result.output)
            self.assertLess(result.elapsed, 3)
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def test_cancel_stops_group_and_does_not_launch_queued_commands(self):
        event = threading.Event()
        timer = threading.Timer(0.5, event.set)
        timer.start()
        self.addCleanup(timer.cancel)
        result = self.run_child(
            "import os,time; print(os.getpid(),flush=True); time.sleep(6)", cancel=event
        )
        self.assertFalse(result.ok)
        self.assertLess(result.elapsed, 3)
        self.assertIn("已取消", result.output)
        pid = int(result.output.strip().splitlines()[-1])
        with self.assertRaises(ProcessLookupError):
            os.killpg(pid, 0)
        with patch.object(check.subprocess, "Popen") as launch:
            self.assertFalse(self.run_child("pass", cancel=event).ok)
            launch.assert_not_called()
