import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from unittest.mock import patch

import pi_stub
from bugpilot import agents, db, guides, inspect_env, isolation, projects, worker
from bugpilot.__main__ import main
from bugpilot.pi_agent import AgentResult
import bugpilot.repair as repair_module


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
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
    (sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file())
    or (sys.platform == "linux" and isolation.host.probe_host().supported),
    "requires Seatbelt or a working systemd and Bubblewrap session",
)
class ManagedGuidesTests(unittest.TestCase):
    def setUp(self):
        cache = (
            None
            if sys.platform == "linux"
            else subprocess.check_output(
                ["/usr/bin/getconf", "DARWIN_USER_CACHE_DIR"], text=True
            ).strip()
        )
        tmp = tempfile.TemporaryDirectory(prefix="bd-guides-", dir=cache)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        self.data_home = self.home / "Library/Application Support/BugPilot"
        self.worktrees = self.home / ".bugpilot/worktrees"
        self.pkg_cache = self.home / ".bugpilot/cache"
        self.repos_parent = self.base / "repos"
        self.repos_parent.mkdir()
        self.repo = self.repos_parent / "legacy-app"
        self.repo.mkdir()

        stand_in_bin, agent_dir = pi_stub.standalone(self.base / "pi-stand-in")
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(patch("bugpilot.detect._BREW", ()))
        self.env = {
            "HOME": str(self.home),
            "BUGPILOT_HOME": str(self.data_home),
            "BUGPILOT_WORKTREES": str(self.worktrees),
            "BUGPILOT_CACHE": str(self.pkg_cache),
            "BUGPILOT_PI_AGENT_DIR": str(agent_dir),
            "BUGPILOT_LAN_HOST": "demo.local",
            "BUGPILOT_LAN_IP": "192.168.9.6",
            "PATH": f"{stand_in_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

        _git(self.repo, "init", "-q", "-b", "develop")
        self.write_repo(
            "package.json",
            json.dumps(
                {
                    "name": "legacy-app",
                    "dependencies": {"vue": "^3.5.0"},
                    "scripts": {"test": "node test.mjs"},
                }
            ),
        )
        self.write_repo("test.mjs", "console.log('NODE_USED=' + process.version);\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "initial baseline")

    def write_repo(self, rel: str, content: str, *, root: Path | None = None) -> Path:
        target = (root or self.repo) / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    def install_node(self, version: str) -> Path:
        n_bin = self.home / ".n/lib/node_modules/n/bin/n"
        n_bin.parent.mkdir(parents=True, exist_ok=True)
        n_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        n_bin.chmod(0o755)
        link = self.home / ".n/bin/n"
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.exists():
            link.symlink_to(n_bin)
        exe = self.home / f".n/n/versions/node/{version}/bin/node"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text(
            f'#!/bin/sh\nif [ "$1" = "--version" ] || [ "$1" = "-v" ]; then\n'
            f"  printf 'v%s\\n' '{version}'\n"
            f"else\n"
            f"  printf 'NODE_USED=v%s\\n' '{version}'\n"
            f"fi\n",
            encoding="utf-8",
        )
        exe.chmod(0o755)
        return exe

    def run_cli(
        self, *args: str, stdin_text: str = "", cwd: Path | None = None
    ) -> tuple[int, str]:
        buf = io.StringIO()
        with (
            chdir(cwd or self.repo),
            patch("sys.stdin", io.StringIO(stdin_text)),
            redirect_stdout(buf),
            redirect_stderr(buf),
        ):
            code = main(list(args))
        return code, buf.getvalue()

    def register_primary(self, extra_repos: list[Path] | None = None) -> str:
        db.setup()
        info = projects.register(
            self.repo,
            extra_repos or [],
            access="lan",
            main_branch="develop",
            allow_model_data=True,
        )
        return info.id

    def test_wizard_guide_write_rechecks_existing_guide_and_baseline(self):
        pid = self.register_primary()

        def snapshot():
            return guides.project_guides_report(pid, for_wizard=True)["repositories"][
                0
            ]["snapshot"]

        previous = snapshot()
        guides.save_repo_guide(pid, content="原有规范")
        with self.assertRaisesRegex(ValueError, "已变化"):
            guides.save_repo_guide(pid, content="覆盖", expected=previous)
        previous = snapshot()
        self.write_repo("test.mjs", "console.log('changed')\n")
        _git(self.repo, "commit", "-qam", "changed baseline")
        with self.assertRaisesRegex(ValueError, "已变化"):
            guides.save_repo_guide(pid, content="覆盖", expected=previous)
        self.assertEqual(
            guides.project_guides_report(pid)["repositories"][0]["managed_content"],
            "原有规范\n",
        )

    def test_wizard_verification_binds_the_exact_archived_commit(self):
        pid = self.register_primary()
        expected = guides.project_guides_report(pid, for_wizard=True)["repositories"][
            0
        ]["snapshot"]
        baseline = repair_module._baseline

        def move_branch(repo, home):
            original = _git(self.repo, "rev-parse", "HEAD")
            _git(self.repo, "commit", "--allow-empty", "-qm", "changed before archive")
            baseline(repo, home)
            _git(self.repo, "update-ref", "refs/heads/develop", original)

        with (
            patch.object(repair_module, "_baseline", side_effect=move_branch),
            patch.object(repair_module, "_git", wraps=repair_module._git) as git,
            self.assertRaisesRegex(ValueError, "已变化"),
        ):
            guides.verify_in_sandbox(pid, "node test.mjs", expected=expected)
        self.assertFalse(any("archive" in call.args for call in git.call_args_list))

    def test_verify_rejects_cache_inside_repository_as_json(self):
        pid = self.register_primary()
        with patch.dict(os.environ, {"BUGPILOT_CACHE": str(self.repo)}):
            code, out = self.run_cli(
                "guide", "verify", "--project", pid, "--command", "true", "--json"
            )
        self.assertEqual(code, 1, out)
        payload = json.loads(out)
        self.assertEqual(payload["error_kind"], "operation")
        self.assertIn("隔离执行目录", payload["error"])

    @unittest.skipUnless(sys.platform == "linux", "Linux dependency prefetch")
    def test_linux_fetch_is_explicit_bound_to_archive_and_fails_closed(self):
        from bugpilot import linux_deps

        self.write_repo("requirements.txt", "example==1.0.0\n")
        _git(self.repo, "add", "requirements.txt")
        _git(self.repo, "commit", "-qm", "pin dependency")
        self.write_repo("requirements.txt", "different==2.0.0\n")
        pid = self.register_primary()
        with patch.object(
            linux_deps, "_read", side_effect=ValueError("blocked")
        ) as read:
            self.assertTrue(guides.verify_in_sandbox(pid, "true")["ok"])
            read.assert_not_called()
            code, out = self.run_cli(
                "guide",
                "verify",
                "--project",
                pid,
                "--fetch-deps",
                "requirements.txt",
                "--command",
                'touch "$npm_config_cache/unexpected"',
                "--json",
            )
            self.assertEqual(code, 1, out)
            self.assertIn("blocked", json.loads(out)["error"])
            self.assertEqual(
                read.call_args.args[:2], ("pypi.org", "/pypi/example/1.0.0/json")
            )
            self.assertFalse((self.pkg_cache / "npm/unexpected").exists())

    def test_verify_protects_raw_command_and_sandbox_output(self):
        pid = self.register_primary()
        with self.assertRaisesRegex(ValueError, "凭据"):
            guides.verify_in_sandbox(pid, "run --password=do-not-print")
        command = "CI=1; echo ci=$CI; printf '%s=%s\\n' API_TOKEN do-not-print"
        code, out = self.run_cli(
            "guide", "verify", "--project", pid, "--command", command, "--json"
        )
        self.assertEqual(code, 0, out)
        result = json.loads(out)
        self.assertIn("ci=1", result["output"])
        self.assertNotIn("do-not-print", result["output"])

    def test_guide_lifecycle_uncommitted_detection_and_repository_precedence(self):
        # 1. No guide at all -> inspect flags guide_needed and effective_source == 'none'.
        initial_scan = inspect_env.inspect_project(self.repo)
        self.assertEqual(initial_scan["guides"]["effective_source"], "none")
        self.assertFalse(initial_scan["guides"]["ready"])
        self.assertTrue(initial_scan["recommendations"]["guide_needed"])

        # 2. Uncommitted AGENTS.md in working tree is NOT on baseline `develop`.
        uncommitted = self.write_repo("AGENTS.md", "# Draft guide not yet committed\n")
        uncommitted_scan = inspect_env.inspect_project(self.repo)
        self.assertEqual(uncommitted_scan["guides"]["effective_source"], "none")
        self.assertEqual(uncommitted_scan["guides"]["uncommitted_files"], ["AGENTS.md"])
        self.assertTrue(
            any(
                "尚未提交至主分支 develop" in n
                for n in uncommitted_scan["guides"]["notes"]
            )
        )
        uncommitted.unlink()

        pid = self.register_primary()
        git_cfg_before = (self.repo / ".git/config").read_bytes()

        # 3. Validation rejects empty text, oversize text, and line-accurate secret assignments.
        bad_secret = "# AGENTS.md\n\n## 环境\nAPI_KEY=your_placeholder_secret_value\n"
        code, err_json = self.run_cli(
            "guide", "set", "--project", pid, "--stdin", "--json", stdin_text=bad_secret
        )
        self.assertNotEqual(code, 0)
        err_payload = json.loads(err_json)
        self.assertFalse(err_payload["ok"])
        self.assertIn("第 4 行", err_payload["error"])
        self.assertNotIn("your_placeholder_secret_value", err_payload["error"])

        code_long, out_long = self.run_cli(
            "guide",
            "set",
            "--project",
            pid,
            "--stdin",
            "--json",
            stdin_text="规" * 6001,
        )
        self.assertNotEqual(code_long, 0)
        self.assertIn("6000", json.loads(out_long)["error"])

        # 4. Save valid managed guide -> zero touch on business repository.
        managed_md = (
            "# AGENTS.md\n\n## 修改后验证\n- node test.mjs\n- 依赖变量 `VITE_API_URL`\n"
        )
        code_ok, set_out = self.run_cli(
            "guide", "set", "--project", pid, "--stdin", "--json", stdin_text=managed_md
        )
        self.assertEqual(code_ok, 0, set_out)
        set_data = json.loads(set_out)
        repo_state = set_data["repositories"][0]
        self.assertEqual(repo_state["effective_source"], "managed")
        self.assertTrue(repo_state["managed_active"])
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")
        self.assertEqual((self.repo / ".git/config").read_bytes(), git_cfg_before)

        # Export to stdout and file (refusing overwrite without --force).
        code_exp, exported = self.run_cli("guide", "export", "--project", pid)
        self.assertEqual(code_exp, 0)
        self.assertEqual(exported, managed_md)
        out_file = self.base / "exported-AGENTS.md"
        self.assertEqual(
            self.run_cli(
                "guide", "export", "--project", pid, "--output", str(out_file)
            )[0],
            0,
        )
        self.assertEqual(out_file.read_text(encoding="utf-8"), managed_md)
        self.assertNotEqual(
            self.run_cli(
                "guide", "export", "--project", pid, "--output", str(out_file)
            )[0],
            0,
        )

        # 5. Repair worker injects the managed guide when baseline has no guide.
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO users(id,name,admin,code_hash,code) VALUES(1,'管理员',1,'h','c')"
            )
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,device,version,steps,expected,status,created_at,updated_at) "
                "VALUES(?,1,1,'管理员','测试规范注入',2,'','','','','','pending','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
                (pid,),
            )
        job = worker.claim(pid, scheduled=False)
        self.assertIsNotNone(job)
        assert job is not None
        self.assertIn("node test.mjs", job["repos"][0]["managed_guide"])

        prompts: list[str] = []
        fake_runtime = agents.Runtime(
            agents.Profile("mock", "mock-1"),
            Path("/usr/bin/true"),
            Path("/usr/bin/true"),
            agent_dir=self.home / ".pi/agent",
        )

        def capture_invoke(runtime, session, images, prompt, *, task, log=None):
            prompts.append(prompt)
            (task[0] / "legacy-app/test.mjs").write_text(
                "console.log('fixed');\n", encoding="utf-8"
            )
            return AgentResult(
                report={
                    "status": "modified",
                    "analysis": "已修复",
                    "summary": "更新脚本",
                    "verification": ["node test.mjs: ok"],
                },
                stats={"turns": 1, "tool_calls": 2, "bash_ms": 10, "tokens": 50},
            )

        with patch.object(repair_module.pi_agent, "invoke", capture_invoke):
            outcome = repair_module.repair(
                repos=job["repos"],
                ticket=job["ticket"],
                images=[],
                task=job["task"],
                branch=job["branch"],
                runtime=fake_runtime,
                stage=lambda _: None,
            )
        self.assertEqual(outcome["result"], "modified", outcome)
        payload_json = json.loads(prompts[0].split("JSON payload follows:\n", 1)[1])
        self.assertEqual(
            payload_json["guides"],
            [
                {
                    "repo": "legacy-app",
                    "path": "AGENTS.md",
                    "content": managed_md.strip(),
                }
            ],
        )

        # 6. Once the team commits CLAUDE.md to `develop` (even without re-running `bugpilot init`),
        #    the baseline guide automatically takes precedence and the managed guide goes dormant.
        self.write_repo("CLAUDE.md", "# Repository native CLAUDE guide\n")
        _git(self.repo, "add", "CLAUDE.md")
        _git(self.repo, "commit", "-qm", "add repo CLAUDE.md")

        after_commit = guides.project_guides_report(pid)["repositories"][0]
        self.assertEqual(after_commit["effective_source"], "repository")
        self.assertEqual(after_commit["baseline_files"], ["CLAUDE.md"])
        self.assertTrue(after_commit["managed_configured"])
        self.assertFalse(after_commit["managed_active"])

        prompts.clear()
        with patch.object(repair_module.pi_agent, "invoke", capture_invoke):
            outcome2 = repair_module.repair(
                repos=job["repos"],
                ticket=job["ticket"],
                images=[],
                task="bug-P0001-2",
                branch="bugpilot/bug-P0001-2",
                runtime=fake_runtime,
                stage=lambda _: None,
            )
        self.assertEqual(outcome2["result"], "modified", outcome2)
        payload_json2 = json.loads(prompts[0].split("JSON payload follows:\n", 1)[1])
        self.assertEqual(
            payload_json2["guides"],
            [
                {
                    "repo": "legacy-app",
                    "path": "CLAUDE.md",
                    "content": "# Repository native CLAUDE guide\n",
                }
            ],
        )

    def test_fallback_toolchain_and_sandbox_verify_protect_repo_and_warm_cache(self):
        self.install_node("18.20.8")
        self.install_node("24.20.0")
        pid = self.register_primary()

        # Without a version pin in the repo, default inspection picks highest (24.20.0).
        before = inspect_env.inspect_project(self.repo)
        self.assertEqual(before["stacks"][0]["matched_version"], "24.20.0")

        # Unknown / uninstalled fallback version is rejected cleanly.
        bad_code, bad_out = self.run_cli(
            "guide",
            "set",
            "--project",
            pid,
            "--toolchain",
            "node=20.99.0",
            "--json",
        )
        self.assertNotEqual(bad_code, 0)
        self.assertIn("20.99.0", json.loads(bad_out)["error"])

        # Pinning fallback node=18.20.8 selects Node 18 without writing .node-version to repo.
        ok_code, ok_out = self.run_cli(
            "guide",
            "set",
            "--project",
            pid,
            "--toolchain",
            "node=18.20.8",
            "--json",
        )
        self.assertEqual(ok_code, 0, ok_out)
        self.assertFalse((self.repo / ".node-version").exists())
        after = inspect_env.inspect_project(self.repo)
        self.assertEqual(after["stacks"][0]["matched_version"], "18.20.8")
        self.assertTrue(after["all_sdks_ready"])

        # Place an untracked `.env` secret in the business working tree and a secret in BUGPILOT_HOME:
        # `guide verify` runs on a clean baseline archive inside Seatbelt and must see neither,
        # cannot modify the business repository, uses Node 18.20.8, and can write to ~/.bugpilot/cache.
        self.write_repo(".env", "DB_PASSWORD=top-secret-local-only\n")
        secret_db_marker = self.data_home / "private-marker.txt"
        secret_db_marker.write_text("must-stay-hidden", encoding="utf-8")

        verify_cmd = (
            "node --version && "
            "[ ! -e .env ] && "
            f"! cat '{secret_db_marker}' 2>/dev/null && "
            f"! touch '{self.repo}/touched-from-sandbox' 2>/dev/null && "
            '[ -n "$N_PREFIX" ] && '
            'touch "$npm_config_cache/warmed-marker" && '
            "echo SANDBOX_VERIFY_OK"
        )
        v_code, v_out = self.run_cli(
            "guide",
            "verify",
            "--project",
            pid,
            "--command",
            verify_cmd,
            "--json",
        )
        self.assertEqual(v_code, 0, v_out)
        v_data = json.loads(v_out)
        self.assertTrue(v_data["ok"])
        self.assertIn("v18.20.8", v_data["output"])
        self.assertIn("SANDBOX_VERIFY_OK", v_data["output"])
        self.assertFalse((self.repo / "touched-from-sandbox").exists())
        self.assertTrue((self.pkg_cache / "npm/warmed-marker").is_file())

        # Timeout terminates the sandboxed process group cleanly.
        t_code, t_out = self.run_cli(
            "guide",
            "verify",
            "--project",
            pid,
            "--timeout",
            "1",
            "--command",
            "sleep 10",
            "--json",
        )
        self.assertNotEqual(t_code, 0)
        t_data = json.loads(t_out)
        self.assertFalse(t_data["ok"])
        self.assertTrue(t_data["timed_out"])

    def test_single_repo_status_uses_project_budget_for_managed_guide(self):
        other = self.repos_parent / "helper"
        other.mkdir()
        _git(other, "init", "-q", "-b", "develop")
        self.write_repo("main.py", "print(1)\n", root=other)
        self.write_repo("AGENTS.md", "1234567890", root=other)
        _git(other, "add", ".")
        _git(other, "commit", "-qm", "initial")
        pid = self.register_primary(extra_repos=[other])
        guides.save_repo_guide(
            pid, repo_selector="legacy-app", content="# Rules for this repository"
        )
        with patch.object(repair_module, "_GUIDE_BUDGET", 16):
            selected = guides.project_guides_report(pid, repo_selector="legacy-app")[
                "repositories"
            ]
            full = guides.project_guides_report(pid)["repositories"]
        self.assertEqual(
            selected, [item for item in full if item["name"] == "legacy-app"]
        )
        self.assertEqual(selected[0]["guide_status"]["truncated"], ["AGENTS.md"])
        self.assertIn("转人工", "".join(selected[0]["notes"]))
        self.assertFalse(selected[0]["ready"])
        self.assertIn(
            "补读",
            "".join(next(item for item in full if item["name"] == "helper")["notes"]),
        )

    def test_unlinking_repo_or_removing_project_cleans_managed_guides(self):
        second = self.repos_parent / "helper-svc"
        second.mkdir()
        _git(second, "init", "-q", "-b", "develop")
        self.write_repo("main.py", "x = 1\n", root=second)
        self.write_repo(".python-version", "3.13.13\n", root=second)
        _git(second, "add", ".")
        _git(second, "commit", "-qm", "init helper")

        pid = self.register_primary(extra_repos=[second])
        guides.save_repo_guide(pid, repo_selector="legacy-app", content="# Guide A\n")
        guides.save_repo_guide(pid, repo_selector="helper-svc", content="# Guide B\n")

        with db.connect() as conn:
            self.assertEqual(len(guides.load_for_project(conn, pid)), 2)

        # Re-registering / pruning down to only primary repo removes helper-svc's orphan row.
        with db.connect(write=True) as conn:
            row = projects.find(conn, pid)
            kept = [r for r in json.loads(row["repos"]) if r["name"] == "legacy-app"]
            conn.execute(
                "UPDATE projects SET repos=? WHERE id=?",
                (json.dumps(kept, ensure_ascii=False), pid),
            )
            projects.prune_repo_guides(conn, pid, kept)
            remaining = guides.load_for_project(conn, pid)
            self.assertEqual(list(remaining.keys()), [str(self.repo)])

            # Deleting the project removes all remaining repo_guides rows.
            projects.remove(conn, pid)
            self.assertEqual(
                conn.execute("SELECT count(*) FROM repo_guides").fetchone()[0], 0
            )

    def test_playwright_probe_reflects_global_package_and_chromium_cache(self):
        with patch.object(isolation, "_GLOBAL_NODE_MODULES", ()):
            missing = guides.probe_playwright(self.home)
            self.assertFalse(missing["ready"])
            self.assertFalse(missing["package_installed"])
            self.assertFalse(missing["chromium_installed"])

            pkg_json = self.home / ".n/lib/node_modules/playwright/package.json"
            pkg_json.parent.mkdir(parents=True, exist_ok=True)
            pkg_json.write_text('{"name":"playwright"}\n', encoding="utf-8")
            prefix = ".cache" if sys.platform == "linux" else "Library/Caches"
            chromium = self.home / prefix / "ms-playwright/chromium-1169"
            chromium.mkdir(parents=True, exist_ok=True)

            ready = guides.probe_playwright(self.home)
            self.assertTrue(ready["ready"])
            self.assertTrue(ready["package_installed"])
            self.assertTrue(ready["chromium_installed"])

    def test_flutter_guide_template_permits_version_only_updates_and_preserves_build_number(
        self,
    ):
        (self.repo / "pubspec.yaml").write_text(
            "name: sample\nversion: 1.0.0+5\ndependencies:\n  flutter:\n    sdk: flutter\n",
            encoding="utf-8",
        )
        template = guides.generate_default_guide(
            self.repo,
            [{"stack": "flutter"}],
            verify_command="flutter test",
        )
        self.assertIn("仅当问题明确要求修改应用版本号时", template)
        self.assertIn("顶层 `version` 字段", template)
        self.assertIn("切勿丢失 `+N`", template)
        self.assertIn("`pubspec.lock`", template)

    def test_detect_validation_commands_adapts_to_pnpm_and_yarn_lockfiles(self):
        pnpm_repo = self.base / "pnpm-web"
        pnpm_repo.mkdir()
        (pnpm_repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "pnpm-web",
                    "scripts": {
                        "typecheck": "vue-tsc --noEmit",
                        "test": "vitest",
                        "build": "vite build",
                    },
                }
            ),
            encoding="utf-8",
        )
        (pnpm_repo / "pnpm-lock.yaml").write_text(
            "lockfileVersion: '9.0'\n", encoding="utf-8"
        )
        pnpm_cmds = guides.detect_validation_commands(
            pnpm_repo, [{"stack": "vue", "ecosystem": "node", "subdir": "."}]
        )
        self.assertEqual(
            pnpm_cmds[0][0],
            "pnpm install --frozen-lockfile && pnpm run typecheck && pnpm exec vitest run && pnpm run build",
        )

        yarn_repo = self.base / "yarn-web"
        yarn_repo.mkdir()
        (yarn_repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "yarn-web",
                    "scripts": {"lint": "eslint .", "build": "vite build"},
                }
            ),
            encoding="utf-8",
        )
        (yarn_repo / "yarn.lock").write_text("# yarn lockfile v1\n", encoding="utf-8")
        yarn_cmds = guides.detect_validation_commands(
            yarn_repo, [{"stack": "react", "ecosystem": "node", "subdir": "."}]
        )
        self.assertEqual(
            yarn_cmds[0][0],
            "yarn install --frozen-lockfile && yarn run lint && yarn run build",
        )


if __name__ == "__main__":
    unittest.main()
