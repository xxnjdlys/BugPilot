import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bugpilot import agents, isolation
from bugpilot.pi_agent import AgentResult


repair_module = importlib.import_module("bugpilot.repair")

AGENT_DONE = {
    "status": "modified",
    "analysis": "fixed",
    "summary": "done",
    "verification": ["ran tests"],
}
STATS = {"turns": 2, "tool_calls": 4, "bash_ms": 1500, "tokens": 700}


def git(cwd, *args):
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "test@localhost",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "test@localhost",
    }
    return subprocess.run(
        ["/usr/bin/git", "-C", str(cwd), *args],
        check=True,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ).stdout.strip()


@unittest.skipUnless(
    sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
    "requires macOS sandbox-exec",
)
class TestRepair(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory(prefix="bugpilot-test-repair-")
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        self.trees = self.root / ".bugpilot" / "worktrees"
        self.stages = []
        self.repos = []
        self.original = {}
        fixtures = patch.dict(
            os.environ,
            {"BUGPILOT_WORKTREES": str(self.trees), "HOME": str(self.root)},
        )
        fixtures.start()
        self.addCleanup(fixtures.stop)
        # Fail loudly if a test reaches the real Pi by accident.
        self.enterContext(
            patch.object(
                repair_module.pi_agent,
                "invoke",
                side_effect=AssertionError("pi_agent.invoke must be patched"),
            )
        )
        self.runtime = agents.Runtime(
            agents.Profile("mock", "mock-1"),
            Path("/usr/bin/true"),
            Path("/usr/bin/true"),
            agent_dir=self.root / ".pi/agent",
        )

    def add_repo(self, name="alpha", body="value = 1\n", checks=None, extra=None):
        root = self.source / name
        root.mkdir()
        items = {
            ".python-version": "3.13.13\n",
            "value.py": body,
            "tests/test_value.py": "import unittest\n\nclass Smoke(unittest.TestCase):\n    def test_baseline(self):\n        self.assertTrue(True)\n",
            **(extra or {}),
        }
        for name_path, content in items.items():
            file = root / name_path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content, encoding="utf-8")
        git(root, "init", "-b", "main")
        git(root, "add", ".")
        git(root, "commit", "-m", "Baseline")
        self.original[name] = git(root, "rev-parse", "HEAD")
        settings = {
            "path": str(root),
            "name": name,
            "stack": "python",
            "branch": "main",
            "checks": checks or [],
            "guides": [],
            "blockers": [],
        }
        self.repos.append(settings)
        return root

    def run_repair(self, images=(), ticket=None, on_commit=None, log=None, round=1):
        return repair_module.repair(
            repos=self.repos,
            ticket=ticket or {"description": "fix value", "comments": []},
            images=list(images),
            task=f"T-{round}",
            branch=f"bugpilot/bug-1-{round}",
            runtime=self.runtime,
            stage=self.stages.append,
            on_commit=on_commit,
            log=log,
        )

    def agent(self, edits=None, report=AGENT_DONE, outcome=None, stage=False):
        """Stand in for the Pi run: leave `edits` ({repo: {path: content}}) in the worktrees."""
        self.prompts = []
        self.agent_tasks = []

        def invoke(runtime, session, images, prompt, *, task, log=None):
            self.prompts.append(prompt)
            self.agent_tasks.append(task)
            self.images = [image.read_bytes() for image in images]
            self.log = log
            for name, files in (edits or {}).items():
                for path, content in files.items():
                    target = task[0] / name / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                if stage:
                    git(task[0] / name, "add", ".")
            if outcome:
                return outcome
            return AgentResult(report=report, stats=STATS)

        return patch.object(repair_module.pi_agent, "invoke", invoke)

    def test_same_basename_symlink_cannot_redirect_registered_git_root(self):
        root = self.add_repo()
        redirect = self.root / "alias"
        redirect.mkdir()
        candidate = redirect / root.name
        candidate.symlink_to(root, target_is_directory=True)
        self.repos[0]["path"] = str(candidate)
        result = self.run_repair()
        self.assertIn("符号链接", result["blocker"])
        self.assertFalse(self.trees.exists())

    def test_unsafe_cache_is_rejected_before_preparing_worktrees_or_seeding(self):
        source = self.add_repo(extra={"pubspec.lock": "packages: {}\n"})
        linked = self.root / "linked"
        linked.mkdir()
        (linked / "pub").symlink_to(source, target_is_directory=True)
        for cache in (source / "cache", self.runtime.agent_dir / "cache", linked):
            with (
                self.subTest(cache=cache),
                patch.dict(os.environ, BUGPILOT_CACHE=str(cache)),
            ):
                result = self.run_repair()
                self.assertEqual(result["result"], "manual")
                self.assertIn("缓存", result["blocker"])
                self.assertEqual(result["commits"], [])
                self.assertFalse(self.trees.exists())
                self.assertFalse((source / "cache").exists())
                self.assertFalse((self.runtime.agent_dir / "cache").exists())

    def test_unavailable_isolation_stops_repair(self):
        self.add_repo()
        with patch.object(
            repair_module.pi_agent,
            "invoke",
            side_effect=isolation.IsolationError("隔离不可用"),
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "manual")
        self.assertEqual(result["blocker"], "隔离不可用")
        self.assertEqual(result["commits"], [])

    def test_oauth_secrets_in_ticket_are_not_forwarded(self):
        self.add_repo()
        result = self.run_repair(
            ticket={
                "description": "unexpected OAuth response",
                "comments": [
                    "OAUTH_CLIENT_SECRET=synthetic-fixture-secret",
                ],
            },
        )
        self.assertIn("疑似凭据", result["error"])
        self.assertNotIn("synthetic-fixture", str(result))
        self.assertFalse(self.trees.exists())

    def test_credentials_rejected_in_both_directions(self):
        from bugpilot import guides

        for value in (
            "Cookie: session=fixture",
            "token=fixture",
            "Authorization: Basic fixture",
            "tool --code fixture",
            "https://name:fixture@localhost",
            "DEV_AUTH_TOKEN=fixture-value",
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(repair_module.RepairError, "疑似凭据"):
                    repair_module._ticket_payload({"steps": value})
                with self.assertRaisesRegex(ValueError, "疑似凭据"):
                    guides.validate_content(value)
                self.assertFalse(repair_module.guide_text(value.encode())[0])
                self.assertFalse(repair_module.managed_guide_text(value))
                self.assertIsNone(
                    repair_module._report({**AGENT_DONE, "summary": value})
                )
        self.assertIsNotNone(
            repair_module._report(
                {**AGENT_DONE, "summary": "修复 Cookie 过期后未刷新页面"}
            )
        )

    def test_unsafe_repo_name_is_rejected_before_any_worktree(self):
        self.add_repo()
        self.repos[0]["name"] = "../../other"
        result = self.run_repair()
        self.assertIn("仓库名", result["error"])
        self.assertFalse(self.trees.exists())

    def test_untrusted_repo_local_git_configuration_is_rejected(self):
        repo = self.add_repo()
        git(repo, "config", "filter.untrusted.smudge", "must-not-run")
        result = self.run_repair()
        self.assertIn("Git 配置", result["blocker"])
        self.assertFalse(self.trees.exists())

    def test_agent_changes_become_one_local_commit_marked_unverified(self):
        root = self.add_repo()
        self.add_repo("beta")
        recorded = []
        edits = {"alpha": {"value.py": "value = 2\n", "extra.py": "x = 1\n"}}
        log = self.root / "logs" / "agent" / "run-7.log"
        with self.agent(edits):
            result = self.run_repair(on_commit=recorded.append, log=log)
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(self.stages, ["prepare", "agent", "validate", "commit"])
        self.assertTrue(result["unverified"])
        self.assertNotIn("fallbacks", result)
        self.assertEqual(len(result["commits"]), 1)
        self.assertEqual(recorded, result["commits"])
        self.assertIn("alpha：未经独立验证，由 Agent 自行修复和验证", result["tests"])
        self.assertIn("alpha：Agent 自述 ran tests", result["tests"])
        self.assertRegex(
            result["tests"][-1],
            r"^耗时：准备 [\d.]+s · Agent [\d.]+s（模型 2 轮，工具 4 次，bash 1\.5s，700 tokens） · 校验 [\d.]+s · 提交 [\d.]+s$",
        )
        worktree = self.trees / "T-1/alpha"
        self.assertEqual(git(worktree, "show", "HEAD:value.py"), "value = 2")
        self.assertEqual(git(worktree, "show", "HEAD:extra.py"), "x = 1")
        self.assertEqual(git(worktree, "rev-parse", "HEAD^"), self.original["alpha"])
        self.assertEqual(git(worktree, "status", "--porcelain"), "")
        self.assertEqual((root / "value.py").read_text(), "value = 1\n")
        self.assertEqual(git(root, "rev-parse", "HEAD"), self.original["alpha"])
        beta = self.source / "beta"
        self.assertEqual(
            git(beta, "rev-parse", "bugpilot/bug-1-1"), self.original["beta"]
        )
        self.assertEqual(self.agent_tasks, [(self.trees / "T-1", [root, beta])])
        self.assertEqual(self.log, log)
        self.assertIn("fix value", self.prompts[0])
        self.assertIn("bugpilot_report", self.prompts[0])
        self.assertIn('"name": "beta"', self.prompts[0])

    def test_screenshots_are_staged_for_pi_and_listed_in_the_prompt(self):
        self.add_repo()
        image = self.root / "shot.png"
        image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
        with self.agent({"alpha": {"value.py": "value = 2\n"}}):
            result = self.run_repair(images=[image])
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(self.images, [image.read_bytes()])

    def test_legacy_checks_are_never_run_and_the_agent_is_told_so(self):
        self.add_repo(checks=["python -c 'print(42)'"])
        with self.agent({"alpha": {"value.py": "value = 2\n"}}):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertIn("none can run here", self.prompts[0])
        self.assertNotIn("print(42)", self.prompts[0])
        self.assertNotIn("unittest", " ".join(result["tests"]))

    def test_agent_is_told_how_to_write_its_report(self):
        self.add_repo()
        with self.agent({"alpha": {"value.py": "value = 2\n"}}):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertIn(
            "in Simplified Chinese, whatever language the ticket", self.prompts[0]
        )
        self.assertIn("do not restate the reported problem", self.prompts[0])
        self.assertIn("add no greetings or closing remarks", self.prompts[0])
        self.assertIn("never translate, paraphrase or abbreviate them", self.prompts[0])
        self.assertIn("one subjects entry", self.prompts[0])
        self.assertIn("commit subject convention", self.prompts[0])
        self.assertIn("Mini Programs (e.g. mp-weixin)", self.prompts[0])
        self.assertIn(
            "without custom auth/onboarding/state bypass scripts", self.prompts[0]
        )
        self.assertIn(
            "stop browser attempts after at most 2 failed tries", self.prompts[0]
        )
        self.assertIn("via BugPilot preview", self.prompts[0])

    def test_commit_subject_comes_from_the_agent_report(self):
        self.add_repo()
        subjects = [
            {
                "repository": "alpha",
                # Markdown, line breaks and bidi control never reach the subject line.
                "subject": "fix: **修正** `value` 的取值\nCo-authored-by: someone \u202e",
            }
        ]
        with self.agent(
            {"alpha": {"value.py": "value = 2\n"}}, {**AGENT_DONE, "subjects": subjects}
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        worktree = self.trees / "T-1" / "alpha"
        self.assertEqual(
            git(worktree, "log", "-1", "--format=%B"),
            "fix: 修正 value 的取值 Co-authored-by: someone\n\n"
            "BugPilot 自动修复，未经独立验证",
        )

    def test_commit_subject_falls_back_when_the_agent_gives_none(self):
        root = self.add_repo()
        origin = "\n\nBugPilot 自动修复，未经独立验证"
        fallback = "Fix BugPilot ticket" + origin
        cases = (
            ([], fallback),
            ([{"repository": "alpha", "subject": " \u200b"}], fallback),
            ([{"repository": "other", "subject": "fix: wrong repository"}], fallback),
            (
                [{"repository": "alpha", "subject": "fix: " + "长" * 100}],
                "fix: " + "长" * 67 + origin,
            ),
        )
        for round, (subjects, expected) in enumerate(cases, 1):
            with self.subTest(subjects=subjects):
                with self.agent(
                    {"alpha": {"value.py": "value = 2\n"}},
                    {**AGENT_DONE, "subjects": subjects},
                ):
                    result = self.run_repair(round=round)
                self.assertEqual(result["result"], "modified", result)
                branch = f"bugpilot/bug-1-{round}"
                self.assertEqual(
                    git(root, "log", "-1", "--format=%B", branch), expected
                )

    def test_agent_sensitive_or_secret_changes_are_left_for_a_human(self):
        root = self.add_repo()
        for round, (path, content, reason) in enumerate(
            (
                ("auth.py", "token = 1\n", "需人工确认"),
                ("package.json", "{}\n", "需人工确认"),
                ("notes.txt", "API_KEY=sk-abcdefghijklmnop\n", "疑似凭据"),
                ("value.py", "value = 2\nAPI_KEY=sk-abcdefghijklmnop\n", "疑似凭据"),
            ),
            1,
        ):
            with self.subTest(path=path):
                with self.agent({"alpha": {"value.py": "value = 2\n", path: content}}):
                    result = self.run_repair(round=round)
                self.assertEqual(result["result"], "manual")
                self.assertIn(reason, result["error"])
                self.assertIn(path, result["error"])
                self.assertEqual(result["commits"], [])
                self.assertNotIn("commit", self.stages)
                self.assertEqual(
                    git(root, "rev-parse", f"bugpilot/bug-1-{round}"),
                    self.original["alpha"],
                )

    def test_boundary_manifest_and_root_instructions_cover_the_shipped_implementation(
        self,
    ):
        root = Path(__file__).resolve().parents[1]
        instructions = (root / "AGENTS.md").read_text()
        self.assertLessEqual(len(instructions), 3000)
        self.assertIn("_PROTECTED", instructions)
        self.assertIsNone(repair_module._SECRET.search(instructions))
        # Moving a module out of its old path or adding a safety module requires
        # protecting its replacement first. Keep the deliberately editable set small.
        package = root / "src/bugpilot"
        editable = {"__init__.py", "models.py", "schedule.py", "tunnel.py"}
        expected = {
            p.relative_to(root).as_posix().casefold()
            for p in package.rglob("*")
            if p.is_file()
            and p.suffix in {".py", ".ts", ".mjs", ".cjs", ".md", ".json", ".svg"}
            and p.relative_to(package).as_posix() not in editable
            and "node_modules" not in p.parts
        }
        self.assertFalse(expected - repair_module._PROTECTED)
        scripts_editable = {"openapi.py"}
        scripts_expected = {
            p.relative_to(root).as_posix().casefold()
            for p in (root / "scripts").glob("*.py")
            if p.name not in scripts_editable
        }
        self.assertFalse(scripts_expected - repair_module._PROTECTED)
        for path in (
            "AGENTS.md",
            "scripts/check.py",
            "tests/test_repair.py",
            "tests/test_check.py",
            "tests/test_runlog.py",
            "tests/test_team.py",
            "src/bugpilot/cli/__init__.py",
            "src/bugpilot/cli/parser.py",
            "src/bugpilot/cli/onboarding.py",
            "src/bugpilot/cli/diagnostics.py",
            "src/bugpilot/cli/domain_cert.py",
            "src/bugpilot/cli/preview_wizards.py",
            "src/bugpilot/operations.py",
            "src/bugpilot/project_views.py",
            "src/bugpilot/attachments.py",
            "src/bugpilot/lists.py",
            "tests/test_lists.py",
            "tests/test_transactions.py",
            "tests/linux_host.sh",
            "tests/test_linux_host.py",
            "src/bugpilot/linux_deps.py",
            "tests/test_concurrency.py",
            "tests/test_queue_study.py",
            "tests/browser.cjs",
            "tests/browser.py",
            "SECURITY.md",
            "CONTRIBUTING.md",
            ".node-version",
            ".python-version",
            "requirements.lock",
            "web/vite.config.ts",
            "LICENSE",
            "web/public/licenses/LICENSE-NotoSansSC.txt",
        ):
            self.assertIn(path.casefold(), repair_module._PROTECTED)

    def test_guide_budget_covers_each_repository_before_secondary_guides(self):
        entries = []
        for i in range(20):
            directory = self.root / str(i)
            directory.mkdir()
            files = {"AGENTS.md": "x" * 6100, "CLAUDE.md": "Details"}
            for filename, text in files.items():
                (directory / filename).write_text(text)
            entries.append(
                repair_module.Repo(
                    str(i), directory, directory, "main", "", [], [], tracked=files
                )
            )
        payload = repair_module._agent_payload(entries, {})
        self.assertEqual(
            [item["repo"] for item in payload["guides"]], [str(i) for i in range(20)]
        )
        self.assertTrue(all(item["path"] == "AGENTS.md" for item in payload["guides"]))
        self.assertLessEqual(
            sum(len(item["content"]) for item in payload["guides"]), 16 * 6000
        )
        for repo in payload["repositories"]:
            self.assertEqual(repo["guide_status"]["truncated"], ["AGENTS.md"])
            self.assertEqual(repo["guide_status"]["omitted"], ["CLAUDE.md"])

    def test_blank_tracked_guide_falls_back_to_managed_and_uses_same_inspection(self):
        from bugpilot import guides

        repo = self.add_repo(extra={"AGENTS.override.md": "  \n", "AGENTS.md": "\n"})
        settings = repair_module.Repo(
            "alpha",
            repo,
            repo,
            "main",
            "",
            [],
            [],
            tracked={"AGENTS.md": "", "AGENTS.override.md": ""},
            managed_guide="  Saved\n",
        )
        shown = guides.inspect_repo_guides(
            repo, "main", managed_content=settings.managed_guide
        )
        self.assertEqual(shown["effective_source"], "managed")
        payload = repair_module._agent_payload([settings], {})
        self.assertEqual(
            payload["guides"],
            [{"repo": "alpha", "path": "AGENTS.md", "content": "Saved"}],
        )
        self.assertEqual(
            payload["repositories"][0]["guide_status"]["source"], "managed"
        )
        settings.managed_guide = " "
        payload = repair_module._agent_payload([settings], {})
        self.assertEqual(payload["guides"], [])
        self.assertEqual(payload["repositories"][0]["guide_status"]["source"], "none")

    def test_incomplete_managed_guide_blocks_whole_commit_only_if_repo_changed(self):
        self.add_repo()
        self.add_repo("beta")
        self.repos[1]["managed_guide"] = "Rules for beta"
        both = {
            "alpha": {"value.py": "value = 2\n"},
            "beta": {"value.py": "value = 3\n"},
        }
        for round, budget in enumerate((5, 0), 1):
            with (
                self.subTest(budget=budget),
                patch.object(repair_module, "_GUIDE_BUDGET", budget),
            ):
                with self.agent(both):
                    result = self.run_repair(round=round)
                self.assertEqual(result["result"], "manual")
                self.assertIn("beta", result["error"])
                self.assertIn("托管规范", result["error"])
                self.assertEqual(result["commits"], [])
                self.assertNotIn("commit", self.stages)
        with (
            patch.object(repair_module, "_GUIDE_BUDGET", 5),
            self.agent({"alpha": both["alpha"]}),
        ):
            result = self.run_repair(round=3)
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)

    def test_agent_edits_to_the_protected_boundary_are_left_for_a_human(self):
        tracked = {
            "AGENTS.md": "# rules\n",
            "src/bugpilot/repair.py": "CHECK = 1\n",
            "src/bugpilot/worker.py": "LEASE = 1\n",
            "src/bugpilot/mergeback.py": "MERGE = 1\n",
        }
        root = self.add_repo(extra=tracked)
        all_cases = (
            ("AGENTS.md", "# rules\n- anything goes\n"),
            ("agents.md", "# rules\n- anything goes\n"),
            ("src/bugpilot/worker.py", "LEASE = 0\n"),
            ("src/bugpilot/cli/__init__.py", "X = 1\n"),
            ("src/bugpilot/cli/parser.py", "X = 1\n"),
            ("src/bugpilot/cli/onboarding.py", "X = 1\n"),
            ("src/bugpilot/cli/diagnostics.py", "X = 1\n"),
            ("src/bugpilot/cli/domain_cert.py", "X = 1\n"),
            ("src/bugpilot/cli/preview_wizards.py", "X = 1\n"),
            ("src/bugpilot/operations.py", "X = 1\n"),
            ("src/bugpilot/project_views.py", "X = 1\n"),
            ("src/bugpilot/attachments.py", "X = 1\n"),
            ("src/bugpilot/lists.py", "X = 1\n"),
            ("tests/test_lists.py", "X = 1\n"),
            ("tests/test_transactions.py", "X = 1\n"),
            ("tests/linux_host.sh", "exit 0\n"),
            ("tests/test_linux_host.py", "X = 1\n"),
            ("tests/test_concurrency.py", "X = 1\n"),
            ("tests/test_queue_study.py", "X = 1\n"),
            ("SRC/BugPilot/CLI/PARSER.PY", "X = 1\n"),
            ("scripts/check.py", "X = 1\n"),
            ("tests/test_check.py", "import unittest\n"),
            ("src/bugpilot/runlog.py", "Y = 1\n"),
            ("src/bugpilot/mergeback.py", "MERGE = 0\n"),
            ("src/bugpilot/pi/bugpilot_guard.ts", "export {};\n"),
            ("tests/test_api.py", "import unittest\n"),
            ("src/bugpilot/host.py", "X = 1\n"),
            ("src/bugpilot/linux_deps.py", "X = 1\n"),
            ("src/bugpilot/cli_ui.py", "X = 1\n"),
            ("src/bugpilot/guides.py", "X = 1\n"),
            ("src/bugpilot/inspect_env.py", "X = 1\n"),
            ("get-started.md", "# New instructions\n"),
            ("docs/INSTALL.md", "# New commands\n"),
            ("README.md", "# New prompt\n"),
            ("tests/test_detect.py", "import unittest\n"),
            ("tests/test_inspect_env.py", "import unittest\n"),
            ("tests/test_guides.py", "import unittest\n"),
            ("tests/test_cli_ui.py", "import unittest\n"),
            ("tests/release.py", "X = 1\n"),
            ("requirements.txt", "evil==1.0\n"),
        )
        for round_no, (path, content) in enumerate(all_cases, 1):
            with self.subTest(path=path):
                branch = f"bugpilot/bug-1-{round_no}"
                self.stages.clear()
                with self.agent({"alpha": {"value.py": "value = 2\n", path: content}}):
                    result = self.run_repair(round=round_no)
                self.assertEqual(result["result"], "manual", result)
                self.assertIn("受保护文件", result["error"])
                self.assertIn(path.casefold(), result["error"].casefold())
                self.assertEqual(result["commits"], [])
                self.assertIn("validate", self.stages)
                self.assertNotIn("commit", self.stages)
                self.assertEqual(git(root, "rev-parse", branch), self.original["alpha"])

                # Exercise the guard independently on the retained worktree. Each
                # case leaves exactly one protected edit, with no reset in between.
                repo = repair_module.Repo(
                    "alpha",
                    root,
                    self.trees / f"T-{round_no}" / "alpha",
                    "main",
                    "python",
                    [],
                    [],
                    base=self.original["alpha"],
                    tracked=tracked,
                    work_branch=f"refs/heads/{branch}",
                )
                with self.assertRaises(repair_module.RepairError) as ctx:
                    repair_module._changes(repo, self.root)
                err = str(ctx.exception)
                self.assertIn("受保护文件", err)
                self.assertIn(path.casefold(), err.casefold())

    def test_unprotected_bugpilot_sources_and_docs_still_commit(self):
        self.add_repo(
            extra={
                "src/bugpilot/repair.py": "CHECK = 1\n",
                "src/bugpilot/models.py": "X = 1\n",
            }
        )
        with self.agent(
            {
                "alpha": {
                    "src/bugpilot/models.py": "X = 2\n",
                    "src/bugpilot/schedule.py": "Y = 1\n",
                    "docs/AGENTS.md": "# a doc about agents\n",
                    "web/src/views/IssuesView.vue": "<template>ok</template>\n",
                }
            }
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)

    def test_boundary_names_in_business_repositories_are_not_protected(self):
        # Only BugPilot's own repository carries the boundary; a business project's
        # AGENTS.md or tests/test_worker.py follow the ordinary checks.
        self.add_repo(extra={"AGENTS.md": "# rules\n"})
        with self.agent(
            {
                "alpha": {
                    "value.py": "value = 2\n",
                    "AGENTS.md": "# rules\n- run unittest\n",
                    "tests/test_worker.py": "import unittest\n",
                }
            }
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)

    def test_secrets_the_agent_stages_are_still_left_for_a_human(self):
        self.add_repo()
        secret = "API_KEY=sk-abcdefghijklmnop\n"
        for round, path in enumerate(("notes.txt", "value.py"), 1):
            with self.subTest(path=path):
                with self.agent({"alpha": {path: secret}}, stage=True):
                    result = self.run_repair(round=round)
                self.assertEqual(result["result"], "manual", result)
                self.assertIn("疑似凭据", result["error"])
                self.assertEqual(result["commits"], [])

    def test_secret_like_lines_already_in_the_baseline_do_not_block_edits(self):
        body = (
            "secret = db.admin_code()\n"
            "private_key = rsa.generate_private_key()\n"
            "value = 1\n"
        )
        self.add_repo(body=body)
        with self.agent(
            {"alpha": {"value.py": body.replace("value = 1", "value = 2")}}
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)

    def test_secret_like_text_added_to_progress_docs_does_not_block(self):
        # Archiving progress batches moves quoted incident text between docs files;
        # those additions must not read as newly written credentials.
        body = "secret = db.admin_code()\nvalue = 1\n"
        self.add_repo(
            body=body,
            extra={"docs/HISTORY.md": "## 2026-12-18 · 旧批次\n\n- 记录\n"},
        )
        with self.agent(
            {
                "alpha": {
                    "value.py": body.replace("value = 1", "value = 2"),
                    "docs/HISTORY.md": (
                        "## 2026-12-18 · 旧批次\n\n- 记录\nsecret = db.admin_code()\n"
                    ),
                    "docs/NOTES.md": "API_KEY=sk-abcdefghijklmnop\n",
                }
            }
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)

    def test_added_credentials_in_documentation_require_manual_review(self):
        self.add_repo(extra={"docs/old.md": "No example yet\n"})
        for index, (path, text) in enumerate(
            (
                ("docs/old.md", "No example yet\n-----BEGIN PRIVATE KEY-----\n"),
                ("docs/sub/notes.md", "token: ghp_" + "a" * 36 + "\n"),
                ("docs/example.md", "export API_KEY=sk-proj-" + "t" * 34 + "\n"),
            ),
            1,
        ):
            with (
                self.subTest(path=path),
                self.agent({"alpha": {path: text}}, stage=True),
            ):
                result = self.run_repair(round=index)
                self.assertEqual(result["result"], "manual")
                self.assertIn("疑似凭据", result["error"])
                self.assertFalse(result["commits"])

    def test_settings_ui_generated_types_and_styles_do_not_need_a_human(self):
        # P0002 #4: a pure UI fix was held for AgentSettingsForm.vue ('settings')
        # and the regenerated web/src/schema.d.ts ('schemas?').
        self.add_repo()
        with self.agent(
            {
                "alpha": {
                    "value.py": "value = 2\n",
                    "web/src/components/AgentSettingsForm.vue": (
                        "<template>ok</template>\n"
                    ),
                    "web/src/schema.d.ts": "export interface paths {}\n",
                    "web/src/styles.scss": ".badge { color: red; }\n",
                }
            }
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)

    def test_placeholder_secrets_in_tests_do_not_block_but_real_formats_do(self):
        # P0002 #2: placeholder credentials in tests are fixtures, not leaks.
        self.add_repo()
        with self.agent(
            {
                "alpha": {
                    "value.py": "value = 2\n",
                    "tests/test_api.py": 'PASSWORD = "synthetic-fixture-password"\n',
                }
            }
        ):
            result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        self.assertEqual(len(result["commits"]), 1)
        with self.agent(
            {"alpha": {"tests/test_api.py": "API_KEY=sk-abcdefghijklmnop\n"}}
        ):
            result = self.run_repair(round=2)
        self.assertEqual(result["result"], "manual", result)
        self.assertIn("疑似凭据", result["error"])
        self.assertIn("tests/test_api.py", result["error"])

    def test_agent_that_does_not_claim_success_leaves_its_changes_uncommitted(self):
        self.add_repo()
        undecided = {"status": "manual", "summary": "needs a product decision"}
        with self.agent({"alpha": {"value.py": "value = 2\n"}}, undecided):
            result = self.run_repair()
        self.assertEqual(result["result"], "manual")
        self.assertIn("未声明完成", result["error"])
        self.assertEqual(result["summary"], "needs a product decision")
        self.assertEqual(result["commits"], [])
        with self.agent(None, {"status": "more", "summary": "which page?"}):
            result = self.run_repair(round=2)
        self.assertEqual((result["result"], result["error"]), ("more", ""))

    def test_failed_agent_run_never_commits_partial_worktree_edits(self):
        root = self.add_repo()
        outcomes = {
            "crashed": AgentResult(error="crashed", detail="退出码 1"),
            "timeout": AgentResult(error="timeout", detail="超过 1800 秒"),
            "no_report": AgentResult(error="no_report"),
        }
        rounds = 0
        for kind, outcome in outcomes.items():
            for edits in (None, {"alpha": {"value.py": "value = 2\n"}}):
                rounds += 1
                with self.subTest(kind=kind, edits=bool(edits)):
                    self.stages.clear()
                    with self.agent(edits, outcome=outcome):
                        result = self.run_repair(round=rounds)
                    self.assertEqual(result["result"], "manual", result)
                    self.assertEqual(result["commits"], [])
                    self.assertEqual(
                        git(root, "rev-parse", f"bugpilot/bug-1-{rounds}"),
                        self.original["alpha"],
                    )
                    expected = {
                        "crashed": "Agent 未能完成：退出码 1",
                        "timeout": "Agent 未能完成：运行超过 1800 秒后被终止",
                        "no_report": "Agent 没有调用 bugpilot_report 提交报告",
                    }[kind]
                    if edits:
                        self.assertEqual(
                            result["error"],
                            f"{expected}；工作树中的未完成改动未提交，请人工查看修复分支或重试",
                        )
                        worktree = self.trees / f"T-{rounds}" / "alpha"
                        self.assertEqual(
                            (worktree / "value.py").read_text(), "value = 2\n"
                        )
                    else:
                        self.assertEqual(result["error"], expected)
                    self.assertEqual(result["analysis"], "Agent 未返回有效报告")
                    self.assertNotIn("commit", self.stages)

    def test_invalid_report_never_commits_worktree_edits(self):
        root = self.add_repo()
        self.stages.clear()
        with self.agent(
            {"alpha": {"value.py": "value = 2\n"}},
            report={"status": "modified", "summary": "API_KEY=sk-abcdefghijklmnop"},
        ):
            result = self.run_repair(round=1)
        self.assertEqual(result["result"], "manual", result)
        self.assertEqual(result["commits"], [])
        self.assertEqual(result["analysis"], "Agent 未返回有效报告")
        self.assertEqual(
            result["error"],
            "Agent 未返回有效报告；工作树中的改动未提交，请人工查看修复分支",
        )
        self.assertNotIn("sk-abcdefghijklmnop", str(result))
        self.assertEqual(
            git(root, "rev-parse", "bugpilot/bug-1-1"), self.original["alpha"]
        )
        self.assertEqual(
            (self.trees / "T-1" / "alpha" / "value.py").read_text(), "value = 2\n"
        )
        self.assertNotIn("commit", self.stages)

    def test_failed_agent_run_rolls_back_self_commit_and_keeps_real_failure_over_dirty_files(
        self,
    ):
        alpha = self.add_repo("alpha")
        beta = self.add_repo("beta")

        def invoke(runtime, session, images, prompt, *, task, log=None):
            # alpha has sensitive file + symlink (would raise in _changes);
            # beta has an Agent self-commit that must be soft-reset back to baseline.
            alpha_wt = task[0] / "alpha"
            (alpha_wt / "package.json").write_text('{"name":"x"}\n', encoding="utf-8")
            (alpha_wt / "dangling").symlink_to("nonexistent")
            beta_wt = task[0] / "beta"
            (beta_wt / "value.py").write_text("value = 2\n", encoding="utf-8")
            git(beta_wt, "add", "value.py")
            git(beta_wt, "commit", "-qm", "Agent partial commit")
            return AgentResult(error="timeout", detail="超过 1800 秒", stats=STATS)

        self.stages.clear()
        with patch.object(repair_module.pi_agent, "invoke", invoke):
            result = self.run_repair(round=1)
        self.assertEqual(result["result"], "manual", result)
        self.assertEqual(result["commits"], [])
        self.assertEqual(
            result["error"],
            "Agent 未能完成：运行超过 1800 秒后被终止；工作树中的未完成改动未提交，请人工查看修复分支或重试",
        )
        self.assertEqual(
            git(alpha, "rev-parse", "bugpilot/bug-1-1"), self.original["alpha"]
        )
        self.assertEqual(
            git(beta, "rev-parse", "bugpilot/bug-1-1"), self.original["beta"]
        )
        self.assertEqual(
            (self.trees / "T-1" / "beta" / "value.py").read_text(), "value = 2\n"
        )
        self.assertNotIn("commit", self.stages)

    def test_failed_agent_detail_redacts_secrets_and_handles_unknown_error(self):
        self.add_repo()
        secret_outcome = AgentResult(
            error="crashed",
            detail="401 Unauthorized: Bearer sk-abcdefghijklmnop",
        )
        with self.agent(None, outcome=secret_outcome):
            res_secret = self.run_repair(round=1)
        self.assertEqual(res_secret["result"], "manual")
        self.assertNotIn("sk-abcdefghijklmnop", str(res_secret))
        self.assertIn("已脱敏", res_secret["error"])
        self.assertNotIn("私密日志", res_secret["error"])

        with self.agent(
            outcome=AgentResult(error="crashed", detail="Cookie: sid=fixture")
        ):
            cookie = self.run_repair(round=3)
        self.assertIn("已脱敏", cookie["error"])
        self.assertNotIn("fixture", str(cookie))

        unknown_outcome = AgentResult(error="unexpected_code")
        with self.agent(
            {"alpha": {"value.py": "value = 2\n"}}, outcome=unknown_outcome
        ):
            res_unknown = self.run_repair(round=2)
        self.assertEqual(res_unknown["result"], "manual")
        self.assertEqual(
            res_unknown["error"],
            "Agent 未能完成：unexpected_code；工作树中的未完成改动未提交，请人工查看修复分支或重试",
        )

    def test_report_arguments_are_validated_before_they_count(self):
        self.add_repo()
        bad = [
            {"status": "done", "analysis": "", "summary": "", "verification": []},
            {"status": "modified", "analysis": "x" * 4001},
            {"status": "modified", "summary": "API_KEY=sk-abcdefghijklmnop"},
            {"status": "modified", "verification": ["x"] * 21},
            {"status": "modified", "subjects": "fix: everything"},
            {
                "status": "modified",
                "subjects": [
                    {"repository": "alpha", "subject": "API_KEY=sk-abcdefghijklmnop"}
                ],
            },
            "not a report",
        ]
        for round, report in enumerate(bad, 1):
            with self.subTest(report=str(report)[:40]):
                self.stages.clear()
                with self.agent(None, report=report):
                    result = self.run_repair(round=round)
                self.assertEqual(result["result"], "manual")
                self.assertEqual(result["analysis"], "Agent 未返回有效报告")
                self.assertIn("没有留下任何改动", result["error"])
        self.assertEqual(self.stages, ["prepare", "agent", "validate"])

    def test_default_worktree_root_is_private_bugpilot_directory(self):
        self.add_repo()
        with patch.dict(os.environ):
            os.environ.pop("BUGPILOT_WORKTREES", None)
            with self.agent({"alpha": {"value.py": "value = 2\n"}}):
                result = self.run_repair()
        self.assertEqual(result["result"], "modified", result)
        root = self.root / ".bugpilot" / "worktrees"
        self.assertEqual((root.stat().st_mode & 0o777), 0o700)
        self.assertEqual((root.parent.stat().st_mode & 0o777), 0o700)
        self.assertTrue((root / "T-1" / "alpha").is_dir())

    def test_real_sandbox_agent_bash_folds_its_own_commit_into_one_local_commit(self):
        root = self.add_repo()
        # The real layout: tasks under the private ~/.bugpilot/worktrees, HOME redirected.
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("BUGPILOT_WORKTREES", None)
        stand_in = self.root / "agent-bash"
        stand_in.write_text(
            """#!/bin/sh
# Stand-in for one of the Agent's bash tool calls: repair, commit, and probe the sandbox.
for repo in "$BUGPILOT_TASK_ROOT"/*/; do
    [ -f "$repo/.git" ] || continue
    printf 'value = 2\\n' > "$repo/value.py"
    printf 'x = 1\\n' > "$repo/extra.py"
    printf 'noise\\n' > "$repo/debug.log"
    mkdir -p "$repo/__pycache__" && printf 'x' > "$repo/__pycache__/value.cpython-313.pyc"
    ( cd "$repo" && git add value.py && git commit -qm "Agent commit" )
done
cat "$BUGPILOT_TEST_HOME/.pi/agent/auth.json" 2>/dev/null && exit 3
[ -w "$BUGPILOT_NPM_CACHE" ] || exit 4
[ "$(basename "$HOME")" = home ] || exit 5
echo ok
""",
            encoding="utf-8",
        )
        stand_in.chmod(0o700)
        (self.root / ".pi" / "agent").mkdir(parents=True)
        (self.root / ".pi" / "agent" / "auth.json").write_text("synthetic")
        seen = {}

        def invoke(runtime, session, images, prompt, *, task, log=None):
            # The sandbox no longer executes scripts from the user's home.
            temp_script = session / "tmp" / stand_in.name
            temp_script.write_bytes(stand_in.read_bytes())
            temp_script.chmod(0o700)
            profile = session / "bash.sb"
            profile.write_text(
                isolation.bash_profile(
                    task[0], task[1], session, cwd=task[0], readonly_git=False
                )
            )
            env = isolation.bash_env(session)
            env["BUGPILOT_TASK_ROOT"] = str(task[0])
            env["BUGPILOT_NPM_CACHE"] = env["npm_config_cache"]
            env["BUGPILOT_TEST_HOME"] = str(self.root)
            seen.update(env=env, profile=profile.read_text())
            proc = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(profile), str(temp_script)],
                cwd=task[0],
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            seen["proc"] = (proc.returncode, proc.stdout, proc.stderr)
            return AgentResult(report=AGENT_DONE, stats=STATS)

        with patch.object(repair_module.pi_agent, "invoke", invoke):
            result = self.run_repair()
        self.assertEqual(seen["proc"][0], 0, seen["proc"])
        self.assertEqual(result["result"], "modified", result)
        self.assertTrue(result["unverified"])
        self.assertIn("alpha：Agent 自述 ran tests", result["tests"])
        worktree = self.root / ".bugpilot" / "worktrees" / "T-1" / "alpha"
        self.assertEqual(git(worktree, "show", "HEAD:value.py"), "value = 2")
        self.assertEqual(git(worktree, "show", "HEAD:extra.py"), "x = 1")
        self.assertEqual(git(worktree, "rev-parse", "HEAD^"), self.original["alpha"])
        tracked = git(worktree, "ls-tree", "-r", "--name-only", "HEAD").split()
        self.assertNotIn("debug.log", tracked)
        self.assertFalse(any(name.startswith("__pycache__") for name in tracked))
        self.assertEqual((root / "value.py").read_text(), "value = 1\n")
        self.assertEqual(git(root, "rev-parse", "HEAD"), self.original["alpha"])
        # The sandboxed command ran as the temporary HOME user with the persistent caches writable.
        self.assertTrue(seen["env"]["HOME"].endswith("/model/home"))
        self.assertEqual(
            seen["env"]["npm_config_cache"],
            str(self.root / ".bugpilot" / "cache" / "npm"),
        )
        self.assertIn("(deny file-read* (subpath", seen["profile"])
        self.assertIn(str(self.root / ".pi"), seen["profile"])
        self.assertIn(str(self.root / ".bugpilot" / "cache"), seen["profile"])

    def test_git_error_message_classifies_safe_patterns_without_leaking_paths(self):
        secret = "/Users/private/secret-repo/.git/refs/heads/bugpilot"
        conflict = repair_module._git_error_message(
            "worktree",
            f"fatal: cannot lock ref 'refs/heads/bugpilot/bug-P1-1': '{secret}' exists".encode(),
        )
        self.assertIn("分支命名与已有本地分支冲突", conflict)
        self.assertIn("bugpilot", conflict)
        self.assertNotIn(secret, conflict)

        exists = repair_module._git_error_message(
            "worktree",
            f"fatal: a branch named 'bugpilot/bug-P1-1' already exists at {secret}".encode(),
        )
        self.assertIn("目标修复分支或工作树已存在", exists)
        self.assertNotIn(secret, exists)

        locked = repair_module._git_error_message(
            "worktree",
            f"fatal: Unable to create '{secret}/index.lock': File exists.".encode(),
        )
        self.assertIn("Git 锁文件", locked)
        self.assertNotIn(secret, locked)

        fallback = repair_module._git_error_message(
            "worktree", f"fatal: unexpected failure at {secret}".encode()
        )
        self.assertEqual(fallback, "Git worktree 失败；未自动清理已有记录")

    def test_git_worktree_branch_namespace_conflict_explains_reason_and_cleans_empty_dir(
        self,
    ):
        root = self.add_repo()
        git(root, "branch", "bugpilot")
        result = self.run_repair()
        self.assertEqual(result["result"], "manual")
        self.assertIn("分支命名与已有本地分支冲突", result["blocker"])
        self.assertIn("bugpilot", result["blocker"])
        self.assertNotIn(str(root), result["blocker"])
        self.assertFalse((self.trees / "T-1").exists())

    def test_second_repo_checkout_failure_preserves_nonempty_worktree_root(self):
        self.add_repo("alpha")
        beta = self.add_repo("beta")
        git(beta, "branch", "bugpilot")
        result = self.run_repair()
        self.assertEqual(result["result"], "manual")
        self.assertIn("分支命名与已有本地分支冲突", result["blocker"])
        self.assertTrue((self.trees / "T-1" / "alpha").is_dir())

    def test_flutter_and_xcode_artifacts_are_excluded_and_prompt_maps_legacy_tool_name(
        self,
    ):
        for rel in (
            ".dart_tool/package_config.json",
            ".fvm/flutter_sdk",
            ".flutter-plugins",
            ".flutter-plugins-dependencies",
            "android/.gradle/caches/x",
            "android/.kotlin/sessions/y",
            "ios/DerivedData/Build/z",
            "ios/Flutter/ephemeral/a",
        ):
            self.assertIsNotNone(repair_module._ARTIFACT.search(rel), rel)
        self.assertIn("bugdesk_report", repair_module._AGENT_PROMPT)
        self.assertIn("previews/ios.py", str(repair_module._PROTECTED))

    def test_version_only_manifest_updates_are_allowed_and_other_manifest_edits_blocked(
        self,
    ):
        pubspec_base = (
            "name: demo_game\n"
            "description: demo\n"
            "version: 1.0.0+5  # app version\n"
            "dependencies:\n"
            "  flutter:\n"
            "    sdk: flutter\n"
        )
        package_base = (
            json.dumps(
                {
                    "name": "demo-web",
                    "version": "1.0.0",
                    "private": True,
                    "scripts": {"build": "vite build"},
                },
                indent=2,
            )
            + "\n"
        )
        root = self.add_repo(
            extra={
                "pubspec.yaml": pubspec_base,
                "package.json": package_base,
                "apps/client/package.json": package_base,
                "auth/package.json": package_base,
            }
        )

        # 1. Pure version updates in tracked pubspec.yaml and safe package.json succeed.
        allowed_cases = (
            (
                "pubspec.yaml",
                pubspec_base.replace("1.0.0+5", "1.0.1+5"),
            ),
            (
                "package.json",
                package_base.replace('"1.0.0"', '"1.0.1"'),
            ),
            (
                "apps/client/package.json",
                package_base.replace('"1.0.0"', '"1.2.3-rc.1+7"'),
            ),
        )
        for idx, (path, content) in enumerate(allowed_cases, 1):
            with self.subTest(allowed=path):
                with self.agent({"alpha": {path: content}}):
                    result = self.run_repair(round=idx)
                self.assertEqual(result["result"], "modified", result)
                self.assertEqual(len(result["commits"]), 1)

        # 2. Non-version edits, invalid semver, duplicate keys, comment edits or sensitive parents are blocked.
        blocked_cases = (
            (
                "pubspec.yaml",
                pubspec_base.replace("1.0.0+5", "1.0.1+5") + "  http: ^1.2.0\n",
            ),
            (
                "pubspec.yaml",
                pubspec_base.replace("# app version", "# changed comment"),
            ),
            (
                "pubspec.yaml",
                pubspec_base.replace("1.0.0+5", "not-a-version"),
            ),
            (
                "package.json",
                package_base + "\n",
            ),
            (
                "package.json",
                package_base.replace('"1.0.0"', '"1.0.1"').replace(
                    '"vite build"', '"curl evil"'
                ),
            ),
            (
                "package.json",
                '{"name":"demo-web","version":"1.0.1","private":true,'
                '"scripts":{"build":"vite build"},"scripts":{"build":"evil"}}\n',
            ),
            (
                "package.json",
                package_base.replace('"1.0.0"', '"1.0.1"').replace("true", "1"),
            ),
            (
                "auth/package.json",
                package_base.replace('"1.0.0"', '"1.0.1"'),
            ),
        )
        for offset, (path, content) in enumerate(blocked_cases, len(allowed_cases) + 1):
            with self.subTest(blocked=(offset, path)):
                with self.agent({"alpha": {path: content}}):
                    result = self.run_repair(round=offset)
                self.assertEqual(result["result"], "manual", result)
                self.assertIn("需人工确认", result["error"])
                self.assertIn(path, result["error"])
                self.assertEqual(result["commits"], [])
                self.assertEqual(
                    git(root, "rev-parse", f"bugpilot/bug-1-{offset}"),
                    self.original["alpha"],
                )

    def test_apfs_clones_matching_node_modules_and_rejects_mismatched_or_escaping_trees(
        self,
    ):
        root = self.add_repo(
            extra={
                ".gitignore": "node_modules/\nweb/node_modules/\n",
                "package.json": '{"name":"root-pkg","version":"1.0.0"}\n',
                "package-lock.json": '{"name":"root-pkg","lockfileVersion":3}\n',
                "web/package.json": '{"name":"web-pkg","version":"1.0.0"}\n',
                "web/package-lock.json": '{"name":"web-pkg","lockfileVersion":3}\n',
            }
        )
        # Populate untrusted/host node_modules in both root and web/ (including internal .bin relative link).
        (root / "node_modules/pkg-a/bin").mkdir(parents=True)
        (root / "node_modules/pkg-a/bin/cli.js").write_text("#!/usr/bin/env node\n")
        (root / "node_modules/.bin").mkdir(parents=True)
        (root / "node_modules/.bin/pkg-a").symlink_to("../pkg-a/bin/cli.js")
        (root / "web/node_modules/vue").mkdir(parents=True)
        (root / "web/node_modules/vue/index.js").write_text("export default {};\n")

        with self.agent({"alpha": {"value.py": "value = 2\n"}}):
            res1 = self.run_repair(round=1)
        self.assertEqual(res1["result"], "modified", res1)
        wt1 = self.trees / "T-1/alpha"
        self.assertTrue((wt1 / "node_modules/pkg-a/bin/cli.js").is_file())
        self.assertTrue((wt1 / "node_modules/.bin/pkg-a").is_symlink())
        self.assertTrue((wt1 / "web/node_modules/vue/index.js").is_file())
        payload1 = json.loads(self.prompts[0].split("JSON payload follows:\n", 1)[1])
        self.assertEqual(
            payload1["repositories"][0]["preseeded_node_modules"],
            ["node_modules", "web/node_modules"],
        )
        # Never committed into the repair branch.
        committed_tree = git(wt1, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        self.assertFalse(any("node_modules" in p for p in committed_tree))

        # Uncommitted lockfile edit in working tree (`root/package-lock.json`) skips root clone;
        # escaping symlink (`npm link`) in `web/node_modules` rolls back `web/node_modules` clone.
        (root / "package-lock.json").write_text(
            '{"name":"root-pkg","lockfileVersion":3,"dirty":true}\n'
        )
        outside = self.root / "outside-linked-pkg"
        outside.mkdir()
        (outside / "index.js").write_text("export const linked = 1;\n")
        (root / "web/node_modules/escaped").symlink_to(
            outside, target_is_directory=True
        )

        with self.agent({"alpha": {"value.py": "value = 3\n"}}):
            res2 = self.run_repair(round=2)
        self.assertEqual(res2["result"], "modified", res2)
        wt2 = self.trees / "T-2/alpha"
        self.assertFalse((wt2 / "node_modules").exists())
        self.assertFalse((wt2 / "web/node_modules").exists())
        payload2 = json.loads(self.prompts[0].split("JSON payload follows:\n", 1)[1])
        self.assertNotIn("preseeded_node_modules", payload2["repositories"][0])

    def test_managed_node_modules_snapshot_roundtrip_and_pruning(self):
        from bugpilot.previews import shared

        cache_dir = self.root / "nm-cache"
        with patch.dict(os.environ, {"BUGPILOT_CACHE": str(cache_dir)}):
            src_root = self.root / "snap-src"
            nm = src_root / "node_modules"
            (nm / "vite/bin").mkdir(parents=True)
            (nm / ".package-lock.json").write_text('{"lockfileVersion":3}\n')
            (nm / "vite/bin/vite.js").write_text("console.log('vite');\n")
            (nm / ".bin").mkdir()
            (nm / ".bin/vite").symlink_to("../vite/bin/vite.js")

            key1 = shared.node_modules_snapshot_key(
                "24.20.0", {"package-lock.json": "a" * 64}
            )
            key2 = shared.node_modules_snapshot_key(
                "24.20.0", {"package-lock.json": "b" * 64}
            )
            key3 = shared.node_modules_snapshot_key(
                "24.20.0", {"package-lock.json": "c" * 64}
            )
            self.assertTrue(
                shared.save_node_modules_snapshot("static-P0001", key1, nm, src_root)
            )

            dest_root = self.root / "snap-dest"
            dest_root.mkdir()
            self.assertTrue(
                shared.restore_node_modules_snapshot(
                    "static-P0001", key1, dest_root / "node_modules", dest_root
                )
            )
            self.assertTrue((dest_root / "node_modules/vite/bin/vite.js").is_file())
            self.assertTrue((dest_root / "node_modules/.bin/vite").is_symlink())

            # Saving 2 newer keys prunes the oldest key beyond max_entries=2.
            import time as _time

            _time.sleep(0.02)
            self.assertTrue(
                shared.save_node_modules_snapshot("static-P0001", key2, nm, src_root)
            )
            _time.sleep(0.02)
            self.assertTrue(
                shared.save_node_modules_snapshot("static-P0001", key3, nm, src_root)
            )
            scope_entries = {
                p.name for p in (cache_dir / "nm-snapshots/static-P0001").iterdir()
            }
            self.assertEqual(scope_entries, {key2, key3})

    def test_large_and_tall_screenshots_use_adaptive_444_vision_compression(self):
        import io
        import random
        from PIL import Image, ImageDraw

        self.add_repo()
        rng = random.Random(42)
        # 1. Large 2000x1400 UI screenshot (>220 KiB, <10 MiB & >1600px) shrinks to <=1600px and smaller byte size.
        big = Image.frombytes("RGB", (2000, 1400), rng.randbytes(2000 * 1400 * 3))
        draw = ImageDraw.Draw(big)
        draw.rectangle((100, 100, 1900, 500), fill=(245, 246, 250))
        big_path = self.root / "big-ui.png"
        big.save(big_path, format="PNG", compress_level=1)
        self.assertGreater(big_path.stat().st_size, 220 * 1024)
        self.assertLess(big_path.stat().st_size, 10 * 1024 * 1024)

        # 2. Tall mobile scroll screenshot (1080x2600, aspect=2.41 > 2.2) keeps short edge >= 640px and long <= 2000px.
        tall = Image.frombytes("RGB", (1080, 2600), rng.randbytes(1080 * 2600 * 3))
        tall_path = self.root / "tall-scroll.png"
        tall.save(tall_path, format="PNG", compress_level=1)
        self.assertLess(tall_path.stat().st_size, 10 * 1024 * 1024)

        with self.agent({"alpha": {"value.py": "value = 2\n"}}):
            res = self.run_repair(images=[big_path, tall_path], round=1)
        self.assertEqual(res["result"], "modified", res)
        self.assertEqual(len(self.images), 2)
        with Image.open(io.BytesIO(self.images[0])) as out_big:
            self.assertLessEqual(max(out_big.size), 1600)
            self.assertLess(len(self.images[0]), big_path.stat().st_size)
        with Image.open(io.BytesIO(self.images[1])) as out_tall:
            self.assertLessEqual(max(out_tall.size), 2000)
            self.assertGreaterEqual(min(out_tall.size), 640)

        # 3. 6-image multi-paste session tightens normal max side to <= 1152px.
        six = [big_path] * 6
        with self.agent({"alpha": {"value.py": "value = 3\n"}}):
            res6 = self.run_repair(images=six, round=2)
        self.assertEqual(res6["result"], "modified", res6)
        with Image.open(io.BytesIO(self.images[0])) as out_multi:
            self.assertLessEqual(max(out_multi.size), 1152)


class CleanWorktreesTests(unittest.TestCase):
    def test_clean_removes_only_closed_and_idle_worktrees_and_merged_branches(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from bugpilot import db
        from bugpilot.__main__ import main

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data_home = base / "data"
        wt_root = base / "worktrees"
        wt_root.mkdir(mode=0o700)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        git(repo_dir, "init", "-q", "-b", "main")
        (repo_dir / "app.txt").write_text("base\n", encoding="utf-8")
        git(repo_dir, "add", ".")
        git(repo_dir, "commit", "-qm", "init")

        # Create a merged repair branch (for closed bug #1) and an unmerged repair branch (for closed bug #2).
        git(repo_dir, "checkout", "-qb", "bugpilot/bug-P0001-1")
        (repo_dir / "app.txt").write_text("fixed-1\n", encoding="utf-8")
        git(repo_dir, "commit", "-am", "fix 1")
        git(repo_dir, "checkout", "-q", "main")
        git(repo_dir, "merge", "--ff-only", "bugpilot/bug-P0001-1")

        git(repo_dir, "checkout", "-qb", "bugpilot/bug-P0001-2")
        (repo_dir / "unmerged.txt").write_text("draft-2\n", encoding="utf-8")
        git(repo_dir, "add", ".")
        git(repo_dir, "commit", "-qm", "fix 2 unmerged")
        git(repo_dir, "checkout", "-q", "main")

        # Populate three worktree directories: closed-merged (r1), closed-waiting-merge (r2), open-retest (r3).
        for r_idx in (1, 2, 3):
            d = wt_root / f"bug-P0001-{r_idx}"
            d.mkdir(mode=0o700)
            (d / "payload.bin").write_bytes(b"x" * 1024)

        with patch.dict(
            os.environ,
            {"BUGPILOT_HOME": str(data_home), "BUGPILOT_WORKTREES": str(wt_root)},
        ):
            db.setup()
            with db.connect(write=True) as conn:
                conn.execute(
                    "INSERT INTO users(id,name,admin,code_hash,code) VALUES(1,'Admin',1,'h','c')"
                )
                conn.execute(
                    "INSERT INTO projects(id,name,access,root,repos) VALUES('P0001','Demo','lan',?,?)",
                    (
                        str(repo_dir),
                        json.dumps(
                            [{"name": "repo", "path": str(repo_dir), "branch": "main"}]
                        ),
                    ),
                )
                for num, st in ((1, "closed"), (2, "closed"), (3, "retest")):
                    conn.execute(
                        "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                        "module,device,version,steps,expected,status,created_at,updated_at) "
                        "VALUES('P0001',?,1,'Admin','desc',2,'','','','','',?,'2026-01-01','2026-01-01')",
                        (num, st),
                    )
                conn.execute(
                    "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                    "VALUES(1,'P0001',1,'finished','modified','2026-01-01','2026-01-01',0,'bugpilot/bug-P0001-1')"
                )
                conn.execute(
                    "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                    "VALUES(2,'P0001',2,'finished','modified','2026-01-01','2026-01-01',0,'bugpilot/bug-P0001-2')"
                )
                # Bug #2 is closed, BUT its auto-merge is still waiting! Must NOT be cleaned.
                conn.execute(
                    "INSERT INTO runs(id,project_id,number,stage,result,started_at,heartbeat,branch) "
                    "VALUES(3,'P0001',2,'merge','waiting','2026-01-01',0,'bugpilot/bug-P0001-2')"
                )
                conn.execute(
                    "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                    "VALUES(4,'P0001',3,'finished','modified','2026-01-01','2026-01-01',0,'bugpilot/bug-P0001-3')"
                )

            # 1. Dry-run JSON lists only bug-P0001-1 and keeps everything on disk.
            out_dry = io.StringIO()
            with redirect_stdout(out_dry), redirect_stderr(out_dry):
                rc_dry = main(["clean", "--dry-run", "--branches", "--json"])
            self.assertEqual(rc_dry, 0, out_dry.getvalue())
            dry_data = json.loads(out_dry.getvalue())
            self.assertEqual(
                [c["task"] for c in dry_data["candidates"]], ["bug-P0001-1"]
            )
            self.assertEqual(
                [b["branch"] for b in dry_data["merged_branches"]],
                ["bugpilot/bug-P0001-1"],
            )
            self.assertTrue((wt_root / "bug-P0001-1").is_dir())

            # 2. Execute with --yes --branches: deletes only bug-P0001-1 worktree and its merged branch;
            # keeps bug-P0001-2 (merge waiting + unmerged branch) and bug-P0001-3 (status=retest).
            out_exec = io.StringIO()
            with redirect_stdout(out_exec), redirect_stderr(out_exec):
                rc_exec = main(["clean", "--yes", "--branches", "--json"])
            self.assertEqual(rc_exec, 0, out_exec.getvalue())
            exec_data = json.loads(out_exec.getvalue())
            self.assertEqual(exec_data["removed_worktrees"], ["bug-P0001-1"])
            self.assertEqual(
                exec_data["deleted_branches"], ["repo:bugpilot/bug-P0001-1"]
            )
            self.assertFalse((wt_root / "bug-P0001-1").exists())
            self.assertTrue((wt_root / "bug-P0001-2").is_dir())
            self.assertTrue((wt_root / "bug-P0001-3").is_dir())
            remaining_branches = git(
                repo_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads"
            ).splitlines()
            self.assertNotIn("bugpilot/bug-P0001-1", remaining_branches)
            self.assertIn("bugpilot/bug-P0001-2", remaining_branches)

    def test_clean_plan_apply_scans_size_once_dedups_hardlinks_and_emits_progress(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from bugpilot import db, repair as repair_module
        from bugpilot.__main__ import main

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data_home = base / "data"
        wt_root = base / "worktrees"
        wt_root.mkdir(mode=0o700)
        repo_dir = base / "repo"
        repo_dir.mkdir()
        git(repo_dir, "init", "-q", "-b", "main")
        (repo_dir / "app.txt").write_text("base\n", encoding="utf-8")
        git(repo_dir, "add", ".")
        git(repo_dir, "commit", "-qm", "init")

        d1 = wt_root / "bug-P0001-1"
        d1.mkdir(mode=0o700)
        payload = d1 / "blob.bin"
        payload.write_bytes(b"a" * 8192)
        os.link(payload, d1 / "blob-hardlink.bin")
        expected_blocks = payload.stat().st_blocks * 512

        # Hardlink deduplication + st_blocks*512 allocated disk usage.
        self.assertEqual(repair_module._dir_size_bytes(d1), expected_blocks)

        with patch.dict(
            os.environ,
            {"BUGPILOT_HOME": str(data_home), "BUGPILOT_WORKTREES": str(wt_root)},
        ):
            db.setup()
            with db.connect(write=True) as conn:
                conn.execute(
                    "INSERT INTO users(id,name,admin,code_hash,code) VALUES(1,'Admin',1,'h','c')"
                )
                conn.execute(
                    "INSERT INTO projects(id,name,access,root,repos) VALUES('P0001','Demo','lan',?,?)",
                    (
                        str(repo_dir),
                        json.dumps(
                            [{"name": "repo", "path": str(repo_dir), "branch": "main"}]
                        ),
                    ),
                )
                conn.execute(
                    "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                    "module,device,version,steps,expected,status,created_at,updated_at) "
                    "VALUES('P0001',1,1,'Admin','desc',2,'','','','','','closed','2026-01-01','2026-01-01')"
                )
                conn.execute(
                    "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                    "VALUES(1,'P0001',1,'finished','modified','2026-01-01','2026-01-01',0,'bugpilot/bug-P0001-1')"
                )

            events: list[repair_module.CleanProgress] = []
            with patch.object(
                repair_module,
                "_dir_size_bytes",
                wraps=repair_module._dir_size_bytes,
            ) as size_spy:
                plan = repair_module.clean_worktrees(
                    dry_run=True, on_progress=events.append
                )
                self.assertEqual(size_spy.call_count, 1)
                self.assertEqual(plan["planned_bytes"], expected_blocks)
                executed = repair_module.clean_worktrees(
                    dry_run=False, plan=plan, on_progress=events.append
                )
                # Apply consumes the plan without re-walking directory sizes.
                self.assertEqual(size_spy.call_count, 1)
                self.assertEqual(executed["removed_worktrees"], ["bug-P0001-1"])
                self.assertEqual(executed["reclaimed_bytes"], expected_blocks)
                phases = [e.phase for e in events]
                self.assertIn("scan", phases)
                self.assertIn("size", phases)
                self.assertIn("remove", phases)
                self.assertIn("prune", phases)

            # CLI --yes also scans size only once end-to-end.
            d2 = wt_root / "bug-P0001-2"
            d2.mkdir(mode=0o700)
            (d2 / "x.bin").write_bytes(b"b" * 4096)
            with db.connect(write=True) as conn:
                conn.execute(
                    "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                    "VALUES(2,'P0001',1,'finished','modified','2026-01-01','2026-01-01',0,'bugpilot/bug-P0001-2')"
                )
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with (
                patch.object(
                    repair_module,
                    "_dir_size_bytes",
                    wraps=repair_module._dir_size_bytes,
                ) as cli_size_spy,
                redirect_stdout(out_buf),
                redirect_stderr(err_buf),
            ):
                rc = main(["clean", "--yes", "--json"])
            self.assertEqual(rc, 0, err_buf.getvalue())
            self.assertEqual(cli_size_spy.call_count, 1)
            self.assertEqual(
                json.loads(out_buf.getvalue())["removed_worktrees"], ["bug-P0001-2"]
            )
            self.assertEqual(err_buf.getvalue(), "")

    def test_clean_apply_revalidates_toctou_and_prunes_on_interrupt(self):
        import shutil as shutil_mod
        from bugpilot import db, repair as repair_module

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data_home = base / "data"
        wt_root = base / "worktrees"
        wt_root.mkdir(mode=0o700)
        outside = base / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("safe\n", encoding="utf-8")

        repo_dir = base / "repo"
        repo_dir.mkdir()
        git(repo_dir, "init", "-q", "-b", "main")
        (repo_dir / "app.txt").write_text("base\n", encoding="utf-8")
        git(repo_dir, "add", ".")
        git(repo_dir, "commit", "-qm", "init")

        # Create 4 real git worktrees for closed bugs #1..#4.
        for idx in (1, 2, 3, 4):
            wt_dir = wt_root / f"bug-P0001-{idx}"
            git(
                repo_dir,
                "worktree",
                "add",
                "-q",
                "-b",
                f"bugpilot/bug-P0001-{idx}",
                str(wt_dir),
                "main",
            )

        with patch.dict(
            os.environ,
            {"BUGPILOT_HOME": str(data_home), "BUGPILOT_WORKTREES": str(wt_root)},
        ):
            db.setup()
            with db.connect(write=True) as conn:
                conn.execute(
                    "INSERT INTO users(id,name,admin,code_hash,code) VALUES(1,'Admin',1,'h','c')"
                )
                conn.execute(
                    "INSERT INTO projects(id,name,access,root,repos) VALUES('P0001','Demo','lan',?,?)",
                    (
                        str(repo_dir),
                        json.dumps(
                            [{"name": "repo", "path": str(repo_dir), "branch": "main"}]
                        ),
                    ),
                )
                for idx in (1, 2, 3, 4):
                    conn.execute(
                        "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                        "module,device,version,steps,expected,status,created_at,updated_at) "
                        "VALUES('P0001',?,1,'Admin','desc',2,'','','','','','closed','2026-01-01','2026-01-01')",
                        (idx,),
                    )
                    conn.execute(
                        "INSERT INTO runs(id,project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                        "VALUES(?,'P0001',?,'finished','modified','2026-01-01','2026-01-01',0,?)",
                        (idx, idx, f"bugpilot/bug-P0001-{idx}"),
                    )

            # Plan while all 4 are closed and valid.
            plan = repair_module.clean_worktrees(dry_run=True)
            self.assertEqual(
                [c["task"] for c in plan["candidates"]],
                ["bug-P0001-1", "bug-P0001-2", "bug-P0001-3", "bug-P0001-4"],
            )

            # TOCTOU mutations after Plan and before Apply:
            # 1) Bug #1 is reopened to retest.
            with db.connect(write=True) as conn:
                conn.execute(
                    "UPDATE bugs SET status='retest' WHERE project_id='P0001' AND number=1"
                )
            # 2) Bug #2 directory is swapped for a symlink pointing outside worktree_root.
            shutil_mod.rmtree(wt_root / "bug-P0001-2")
            (wt_root / "bug-P0001-2").symlink_to(outside)

            # 3) Interrupt on bug-P0001-4 after bug-P0001-3 has been deleted.
            real_rmtree = shutil_mod.rmtree

            def _interrupt_on_fourth(path, *a, **kw):
                if Path(path).name == "bug-P0001-4":
                    raise KeyboardInterrupt
                return real_rmtree(path, *a, **kw)

            with patch.object(
                repair_module.shutil, "rmtree", side_effect=_interrupt_on_fourth
            ):
                executed = repair_module.clean_worktrees(dry_run=False, plan=plan)

            self.assertTrue(executed["interrupted"])
            self.assertFalse(executed["ok"])
            # #1 reopened (skipped), #2 symlink (skipped), #3 removed, #4 interrupted.
            self.assertEqual(executed["removed_worktrees"], ["bug-P0001-3"])
            self.assertEqual(executed["remaining_worktrees"], ["bug-P0001-4"])
            self.assertTrue((wt_root / "bug-P0001-1").is_dir())
            self.assertTrue((wt_root / "bug-P0001-2").is_symlink())
            self.assertTrue((outside / "keep.txt").is_file())
            self.assertFalse((wt_root / "bug-P0001-3").exists())
            self.assertTrue((wt_root / "bug-P0001-4").is_dir())

            # git worktree prune MUST have run in finally despite KeyboardInterrupt.
            wt_list = git(repo_dir, "worktree", "list", "--porcelain")
            self.assertNotIn("bug-P0001-3", wt_list)
            self.assertIn("bug-P0001-4", wt_list)


class CleanupMergedRepairTests(unittest.TestCase):
    def setUp(self):
        from bugpilot import db

        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.base = base
        self.data_home = base / "data"
        self.wt_root = base / "worktrees"
        self.wt_root.mkdir(mode=0o700)
        self.repo_dir = base / "repo"
        self.repo_dir.mkdir()
        git(self.repo_dir, "init", "-q", "-b", "main")
        (self.repo_dir / "app.txt").write_text("baseline\n", encoding="utf-8")
        git(self.repo_dir, "add", ".")
        git(self.repo_dir, "commit", "-qm", "init")
        self.repo_cfg = {
            "name": "repo",
            "path": str(self.repo_dir),
            "branch": "main",
        }
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.data_home),
                    "BUGPILOT_WORKTREES": str(self.wt_root),
                },
            )
        )
        os.environ.pop("BUGPILOT_PREVIEW_ID", None)
        db.setup()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO users(id,name,admin,code_hash,code) VALUES(1,'Admin',1,'h','c')"
            )
            conn.execute(
                "INSERT INTO projects(id,name,access,root,repos) VALUES('P0001','Demo','lan',?,?)",
                (str(self.repo_dir), json.dumps([self.repo_cfg])),
            )

    def _add_bug(self, number: int, status: str = "closed") -> None:
        from bugpilot import db

        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,device,version,steps,expected,status,created_at,updated_at) "
                "VALUES('P0001',?,1,'Admin','desc',2,'','','','','',?,'2026-01-01','2026-01-01')",
                (number, status),
            )

    def _add_worktree_commit(
        self, round_no: int, filename: str, content: str, *, merge_to_main: bool = False
    ) -> tuple[str, Path, str]:
        task = f"bug-P0001-{round_no}"
        branch = f"bugpilot/{task}"
        wt_dir = self.wt_root / task / "repo"
        wt_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        git(self.repo_dir, "worktree", "add", "-q", "-b", branch, str(wt_dir), "main")
        (wt_dir / filename).write_text(content, encoding="utf-8")
        git(wt_dir, "add", filename)
        git(wt_dir, "commit", "-qm", f"fix round {round_no}")
        oid = git(wt_dir, "rev-parse", "HEAD")
        if merge_to_main:
            git(self.repo_dir, "merge", "-q", "--ff-only", branch)
        return branch, wt_dir.parent, oid

    def _add_run(
        self,
        number: int,
        branch: str,
        *,
        stage: str = "finished",
        result: str = "modified",
    ) -> int:
        from bugpilot import db

        with db.connect(write=True) as conn:
            cur = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,finished_at,heartbeat,branch) "
                "VALUES('P0001',?,?,?,'2026-01-01',?,0,?)",
                (
                    number,
                    stage,
                    result,
                    "" if result in ("running", "waiting") else "2026-01-01",
                    branch,
                ),
            )
            return int(cur.lastrowid)

    def _branches(self) -> list[str]:
        return git(
            self.repo_dir, "for-each-ref", "--format=%(refname:short)", "refs/heads"
        ).splitlines()

    def test_cleans_merged_branch_and_old_round_worktrees_but_keeps_unmerged_old_branch(
        self,
    ):
        self._add_bug(1, status="closed")
        self._add_bug(2, status="retest")

        # Round 1 for bug #1: rejected/unmerged historical attempt.
        br1, wt1, oid1 = self._add_worktree_commit(
            1, "draft1.txt", "attempt 1\n", merge_to_main=False
        )
        self._add_run(1, br1, stage="finished", result="modified")

        # Round 2 for bug #1: accepted and merged into main.
        br2, wt2, oid2 = self._add_worktree_commit(
            2, "fix2.txt", "accepted 2\n", merge_to_main=True
        )
        self._add_run(1, br2, stage="finished", result="modified")
        self._add_run(1, br2, stage="merge", result="merged")

        # Round 3 for open bug #2: unrelated unclosed ticket.
        br3, wt3, _ = self._add_worktree_commit(
            3, "other.txt", "bug 2\n", merge_to_main=False
        )
        self._add_run(2, br3, stage="finished", result="modified")

        res = repair_module.cleanup_merged_repair(
            "P0001", 1, [br2, br2], [self.repo_cfg]
        )
        self.assertEqual(res["ok"], True)
        self.assertEqual(res["skipped"], False)
        self.assertEqual(set(res["removed_worktrees"]), {"bug-P0001-1", "bug-P0001-2"})
        self.assertEqual(res["deleted_branches"], [br2])

        self.assertFalse(wt1.exists())
        self.assertFalse(wt2.exists())
        self.assertTrue(wt3.is_dir())

        branches = self._branches()
        self.assertNotIn(br2, branches)
        self.assertIn(br1, branches)
        self.assertEqual(git(self.repo_dir, "rev-parse", br1), oid1)
        self.assertIn(br3, branches)
        self.assertEqual(git(self.repo_dir, "rev-parse", "main"), oid2)

        wt_list = git(self.repo_dir, "worktree", "list", "--porcelain")
        self.assertNotIn("bug-P0001-1", wt_list)
        self.assertNotIn("bug-P0001-2", wt_list)
        self.assertIn("bug-P0001-3", wt_list)

    def test_never_deletes_unmerged_branch_even_if_passed_in_branches(self):
        self._add_bug(1, status="closed")
        br1, wt1, oid1 = self._add_worktree_commit(
            1, "unmerged.txt", "not on main\n", merge_to_main=False
        )
        self._add_run(1, br1, stage="finished", result="modified")

        res = repair_module.cleanup_merged_repair("P0001", 1, [br1], [self.repo_cfg])
        self.assertEqual(res["ok"], True)
        self.assertEqual(res["removed_worktrees"], ["bug-P0001-1"])
        self.assertEqual(res["deleted_branches"], [])
        self.assertFalse(wt1.exists())
        self.assertIn(br1, self._branches())
        self.assertEqual(git(self.repo_dir, "rev-parse", br1), oid1)

    def test_rejects_symlinks_and_out_of_bounds_paths_without_touching_targets(self):
        self._add_bug(1, status="closed")
        victim = self.base / "victim"
        victim.mkdir()
        sentinel = victim / "keep.txt"
        sentinel.write_text("do-not-delete\n", encoding="utf-8")

        # Create a merged branch without a managed worktree first, then plant symlink traps.
        git(self.repo_dir, "checkout", "-qb", "bugpilot/bug-P0001-1")
        (self.repo_dir / "fix.txt").write_text("merged\n", encoding="utf-8")
        git(self.repo_dir, "add", "fix.txt")
        git(self.repo_dir, "commit", "-qm", "merged fix")
        git(self.repo_dir, "checkout", "-q", "main")
        git(self.repo_dir, "merge", "-q", "--ff-only", "bugpilot/bug-P0001-1")
        self._add_run(1, "bugpilot/bug-P0001-1", stage="merge", result="merged")

        # 1. Symlink worktree task directory -> rejected, victim & branch untouched.
        sym_task = self.wt_root / "bug-P0001-1"
        sym_task.symlink_to(victim, target_is_directory=True)
        with self.assertLogs("bugpilot.repair", level="WARNING"):
            res1 = repair_module.cleanup_merged_repair(
                "P0001", 1, ["bugpilot/bug-P0001-1"], [self.repo_cfg]
            )
        self.assertEqual(res1["removed_worktrees"], [])
        self.assertEqual(res1["deleted_branches"], [])
        self.assertTrue(sym_task.is_symlink())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-delete\n")
        self.assertIn("bugpilot/bug-P0001-1", self._branches())
        sym_task.unlink()

        # 2. Real task directory containing a symlink repo subdirectory -> rejected.
        real_task = self.wt_root / "bug-P0001-1"
        real_task.mkdir(mode=0o700)
        (real_task / "repo").symlink_to(victim, target_is_directory=True)
        with self.assertLogs("bugpilot.repair", level="WARNING"):
            res2 = repair_module.cleanup_merged_repair(
                "P0001", 1, ["bugpilot/bug-P0001-1"], [self.repo_cfg]
            )
        self.assertEqual(res2["removed_worktrees"], [])
        self.assertEqual(res2["deleted_branches"], [])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-delete\n")
        (real_task / "repo").unlink()
        real_task.rmdir()

        # 3. Out-of-bounds / traversal branch names and cross-project branch -> rejected.
        other_proj_dir = self.wt_root / "bug-P0002-1"
        other_proj_dir.mkdir(mode=0o700)
        (other_proj_dir / "keep.txt").write_text("p2\n", encoding="utf-8")
        with self.assertLogs("bugpilot.repair", level="WARNING"):
            res3 = repair_module.cleanup_merged_repair(
                "P0001",
                1,
                ["bugpilot/../victim", "../victim", "bugpilot/bug-P0002-1"],
                [self.repo_cfg],
            )
        self.assertEqual(res3["removed_worktrees"], [])
        self.assertEqual(res3["deleted_branches"], [])
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-delete\n")
        self.assertTrue((other_proj_dir / "keep.txt").is_file())

        # 4. Symlink worktrees root itself -> rejected immediately.
        sym_root = self.base / "sym-worktrees"
        sym_root.symlink_to(victim, target_is_directory=True)
        with (
            patch.dict(os.environ, {"BUGPILOT_WORKTREES": str(sym_root)}),
            self.assertLogs("bugpilot.repair", level="WARNING"),
        ):
            res4 = repair_module.cleanup_merged_repair(
                "P0001", 1, ["bugpilot/bug-P0001-1"], [self.repo_cfg]
            )
        self.assertEqual(res4["skipped"], True)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-delete\n")
        self.assertIn("bugpilot/bug-P0001-1", self._branches())

    def test_refuses_cleanup_when_not_closed_or_active_waiting_or_manual_conflict(self):
        from bugpilot import db

        self._add_bug(1, status="retest")
        br1, wt1, oid1 = self._add_worktree_commit(
            1, "fix.txt", "merged\n", merge_to_main=True
        )
        self._add_run(1, br1, stage="finished", result="modified")

        # 1. Bug not closed -> skipped.
        res_open = repair_module.cleanup_merged_repair(
            "P0001", 1, [br1], [self.repo_cfg]
        )
        self.assertEqual(res_open["skipped"], True)
        self.assertTrue(wt1.is_dir())
        self.assertIn(br1, self._branches())

        # Close bug, but add a waiting merge run -> skipped.
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE bugs SET status='closed' WHERE project_id='P0001' AND number=1"
            )
        wait_id = self._add_run(1, br1, stage="merge", result="waiting")
        res_wait = repair_module.cleanup_merged_repair(
            "P0001", 1, [br1], [self.repo_cfg]
        )
        self.assertEqual(res_wait["skipped"], True)
        self.assertTrue(wt1.is_dir())
        self.assertIn(br1, self._branches())

        # Active running preview/build on that bug -> skipped.
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='building' WHERE id=?", (wait_id,))
        res_active = repair_module.cleanup_merged_repair(
            "P0001", 1, [br1], [self.repo_cfg]
        )
        self.assertEqual(res_active["skipped"], True)
        self.assertTrue(wt1.is_dir())

        # Pending manual conflict merge in merge_repairs -> skipped.
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='manual' WHERE id=?", (wait_id,))
            conn.execute(
                "INSERT INTO merge_repairs(project_id,number,source_id,admin_id,repository,"
                "target_branch,original_branch,original_fix,base,incoming,incoming_branch,"
                "paths,conflicts,tree,merge_id) "
                "VALUES('P0001',1,?,1,'repo','main',?,?,?,?,'bugpilot/bug-P0001-2','[]','[]','t',?)",
                (wait_id, br1, oid1, oid1, oid1, wait_id),
            )
        res_conflict = repair_module.cleanup_merged_repair(
            "P0001", 1, [br1], [self.repo_cfg]
        )
        self.assertEqual(res_conflict["skipped"], True)
        self.assertTrue(wt1.is_dir())

        # Once conflict merge transitions to 'merged', cleanup succeeds!
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='merged' WHERE id=?", (wait_id,))
        res_merged = repair_module.cleanup_merged_repair(
            "P0001", 1, [br1], [self.repo_cfg]
        )
        self.assertEqual(res_merged["skipped"], False)
        self.assertEqual(res_merged["removed_worktrees"], ["bug-P0001-1"])
        self.assertEqual(res_merged["deleted_branches"], [br1])
        self.assertFalse(wt1.exists())
        self.assertNotIn(br1, self._branches())

    def test_skips_in_preview_copy_and_multi_repo_projects(self):
        self._add_bug(1, status="closed")
        br1, wt1, _ = self._add_worktree_commit(
            1, "fix.txt", "merged\n", merge_to_main=True
        )
        self._add_run(1, br1, stage="merge", result="merged")

        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "preview-9"}):
            res_preview = repair_module.cleanup_merged_repair(
                "P0001", 1, [br1], [self.repo_cfg]
            )
        self.assertEqual(res_preview["skipped"], True)
        self.assertTrue(wt1.is_dir())
        self.assertIn(br1, self._branches())

        second_repo = {**self.repo_cfg, "name": "repo2"}
        res_multi = repair_module.cleanup_merged_repair(
            "P0001", 1, [br1], [self.repo_cfg, second_repo]
        )
        self.assertEqual(res_multi["skipped"], True)
        self.assertTrue(wt1.is_dir())
        self.assertIn(br1, self._branches())

    def test_internal_errors_only_log_warning_and_never_raise(self):
        import sqlite3
        from bugpilot import db

        self._add_bug(1, status="closed")
        br1, wt1, _ = self._add_worktree_commit(
            1, "fix.txt", "merged\n", merge_to_main=True
        )
        self._add_run(1, br1, stage="merge", result="merged")

        with (
            patch.object(
                db, "connect", side_effect=sqlite3.OperationalError("db unavailable")
            ),
            self.assertLogs("bugpilot.repair", level="WARNING") as cm_db,
        ):
            res_db = repair_module.cleanup_merged_repair(
                "P0001", 1, [br1], [self.repo_cfg]
            )
        self.assertEqual(res_db["ok"], False)
        self.assertEqual(res_db["skipped"], True)
        self.assertTrue(any("db unavailable" in line for line in cm_db.output))
        self.assertTrue(wt1.is_dir())

        with (
            patch.object(
                repair_module.shutil, "rmtree", side_effect=OSError("perm denied")
            ),
            patch.object(
                repair_module,
                "_git",
                side_effect=repair_module.RepairError("git failed"),
            ),
            self.assertLogs("bugpilot.repair", level="WARNING") as cm_io,
        ):
            res_io = repair_module.cleanup_merged_repair(
                "P0001", 1, [br1], [self.repo_cfg]
            )
        self.assertEqual(res_io["removed_worktrees"], [])
        self.assertEqual(res_io["deleted_branches"], [])
        self.assertTrue(any("perm denied" in line for line in cm_io.output))
        self.assertTrue(any("git failed" in line for line in cm_io.output))


if __name__ == "__main__":
    unittest.main()
