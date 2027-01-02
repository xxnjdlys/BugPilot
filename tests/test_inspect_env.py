import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bugpilot import isolation
from bugpilot.inspect_env import inspect_project


class InspectEnvTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bugpilot-inspect-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "demo-project"
        self.repo.mkdir()
        self.data_home = self.base / "bugpilot-data"
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HOME": str(self.home),
                    "BUGPILOT_HOME": str(self.data_home),
                    "PATH": "/usr/bin:/bin",
                },
                clear=True,
            )
        )

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def init_git(self, branch="develop", with_commit=True):
        self.git("init", "-q", "-b", branch)
        if with_commit:
            self.git(
                "-c",
                "user.name=Tester",
                "-c",
                "user.email=tester@example.invalid",
                "commit",
                "--allow-empty",
                "-qm",
                "baseline",
            )

    def write(
        self,
        relative: str,
        content: str = "",
        *,
        root: Path | None = None,
        executable: bool = False,
    ) -> Path:
        target = (root or self.repo) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        if executable:
            target.chmod(0o755)
        return target

    def install_node(self, version="24.20.0"):
        self.write(".n/bin/n", "#!/bin/sh\n", root=self.home, executable=True)
        return self.write(
            f".n/n/versions/node/{version}/bin/node",
            f"#!/bin/sh\nprintf 'v%s\\n' '{version}'\n",
            root=self.home,
            executable=True,
        )

    def install_python(self, version="3.13.13"):
        self.write(".pyenv/bin/pyenv", "#!/bin/sh\n", root=self.home, executable=True)
        return self.write(
            f".pyenv/versions/{version}/bin/python",
            f"#!/bin/sh\nprintf 'Python %s\\n' '{version}'\n",
            root=self.home,
            executable=True,
        )

    def install_go(self, version="1.24.2"):
        self.write(".gvm/scripts/gvm", "# gvm\n", root=self.home)
        self.write(f".gvm/gos/go{version}/VERSION", f"go{version}\n", root=self.home)
        return self.write(
            f".gvm/gos/go{version}/bin/go",
            "#!/bin/sh\n",
            root=self.home,
            executable=True,
        )

    def install_sdkman(self, java="21.0.6-tem", gradle="8.10.2", with_android_sdk=True):
        self.write(".sdkman/bin/sdkman-init.sh", "# sdkman\n", root=self.home)
        self.write(
            f".sdkman/candidates/java/{java}/bin/java",
            "#!/bin/sh\n",
            root=self.home,
            executable=True,
        )
        self.write(
            f".sdkman/candidates/gradle/{gradle}/bin/gradle",
            "#!/bin/sh\n",
            root=self.home,
            executable=True,
        )
        if with_android_sdk:
            self.write(
                "Library/Android/sdk/platforms/android-35/android.jar", root=self.home
            )
            self.write(
                "Library/Android/sdk/build-tools/35.0.0/aapt2",
                root=self.home,
                executable=True,
            )
            self.write(
                "Library/Android/sdk/build-tools/35.0.0/lib/apksigner.jar",
                root=self.home,
            )

    def install_fvm(self, flutter="3.29.0", dart="3.7.0"):
        self.write(".local/bin/fvm", "#!/bin/sh\n", root=self.home, executable=True)
        sdk = self.home / f"fvm/versions/{flutter}"
        self.write(
            f"fvm/versions/{flutter}/bin/flutter",
            "#!/bin/sh\n",
            root=self.home,
            executable=True,
        )
        self.write("bin/cache/flutter_tools.snapshot", root=sdk)
        self.write("bin/cache/dart-sdk/bin/dart", root=sdk, executable=True)
        self.write(
            "bin/cache/flutter.version.json",
            json.dumps({"frameworkVersion": flutter, "dartSdkVersion": dart}),
            root=sdk,
        )

    def test_multistack_monorepo_detects_python_vue_and_go_and_stays_read_only(self):
        self.init_git("develop")
        self.write(".python-version", "3.13.13\n")
        self.write("requirements.txt", "fastapi==0.115.0\n")
        self.write(".node-version", "24.20.0\n")
        self.write(
            "web/package.json",
            json.dumps(
                {
                    "dependencies": {"vue": "^3.5.0"},
                    "engines": {"node": ">=24.20.0 <25"},
                }
            ),
        )
        self.write("services/gateway/go.mod", "module example.com/gw\n\ngo 1.24\n")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Tester",
            "-c",
            "user.email=tester@example.invalid",
            "commit",
            "-qm",
            "add monorepo files",
        )
        git_cfg_before = (self.repo / ".git/config").read_bytes()

        orig_host_tool = __import__(
            "bugpilot.detect", fromlist=["_host_tool"]
        )._host_tool
        with (
            patch("bugpilot.detect.installed_go", return_value=[]),
            patch("bugpilot.detect.installed_nodes", return_value=[]),
            patch(
                "bugpilot.detect._host_tool",
                side_effect=lambda p, kind: (
                    None if kind == "python" else orig_host_tool(p, kind)
                ),
            ),
        ):
            missing = inspect_project(self.repo)
        self.assertEqual(missing["git"]["default_main_branch"], "develop")
        self.assertFalse(missing["all_sdks_ready"])
        by_stack = {(s["stack"], s["subdir"]): s for s in missing["stacks"]}
        self.assertEqual(
            set(by_stack), {("python", "."), ("vue", "web"), ("go", "services/gateway")}
        )
        self.assertEqual(by_stack[("python", ".")]["recommended_manager"], "pyenv")
        self.assertIn(
            "pyenv install 3.13.13", by_stack[("python", ".")]["install_sdk_cmd"]
        )
        self.assertEqual(by_stack[("vue", "web")]["recommended_manager"], "n")
        self.assertIn(
            'N_PREFIX="$HOME/.n" n download 24.20.0',
            by_stack[("vue", "web")]["install_sdk_cmd"],
        )
        self.assertEqual(
            by_stack[("go", "services/gateway")]["recommended_manager"], "gvm"
        )
        self.assertIn(
            "gvm install go1.24.0",
            by_stack[("go", "services/gateway")]["install_sdk_cmd"],
        )

        # After installing all three via their recommended version managers, all_sdks_ready flips true.
        self.install_python("3.13.13")
        self.install_node("24.20.0")
        self.install_go("1.24.2")
        ready = inspect_project(self.repo / "web")
        self.assertTrue(ready["all_sdks_ready"])
        self.assertEqual(ready["missing_count"], 0)
        self.assertEqual((self.repo / ".git/config").read_bytes(), git_cfg_before)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_android_and_flutter_recommend_sdkman_and_fvm(self):
        self.init_git("main")
        # Android subproject + Flutter mobile subproject
        self.write("native-android/settings.gradle.kts", 'rootProject.name = "demo"\n')
        self.write(
            "native-android/build.gradle.kts",
            'plugins { id("com.android.application") version "8.7.0" apply false }\n',
        )
        self.write("native-android/.sdkmanrc", "java=21.0.6-tem\ngradle=8.10.2\n")
        self.write(
            "mobile/pubspec.yaml",
            "name: app\nenvironment:\n  sdk: ^3.7.0\n  flutter: '>=3.29.0'\ndependencies:\n  flutter:\n    sdk: flutter\n",
        )
        self.write("mobile/.fvmrc", json.dumps({"flutter": "3.29.0"}))
        self.write("mobile/android/build.gradle", "// embedded android\n")

        first = inspect_project(self.repo)
        by_stack = {s["stack"]: s for s in first["stacks"]}
        self.assertEqual(by_stack["android"]["recommended_manager"], "sdkman")
        self.assertFalse(by_stack["android"]["sdk_ready"])
        self.assertIn(
            "sdk install java 21.0.6-tem", by_stack["android"]["install_sdk_cmd"]
        )
        self.assertIn(
            "sdk install gradle 8.10.2", by_stack["android"]["install_sdk_cmd"]
        )

        self.assertEqual(by_stack["flutter"]["recommended_manager"], "fvm")
        self.assertFalse(by_stack["flutter"]["sdk_ready"])
        self.assertEqual(by_stack["flutter"]["install_sdk_cmd"], "fvm install 3.29.0")
        self.assertIn("android", first["recommendations"]["preview_candidates"])

        self.install_sdkman("21.0.6-tem", "8.10.2", with_android_sdk=True)
        self.install_fvm("3.29.0", "3.7.2")
        second = inspect_project(self.repo)
        self.assertTrue(second["all_sdks_ready"])

    def test_generic_node_rust_and_uninitialized_or_conflicting_git_states(self):
        non_git = self.base / "plain-folder"
        non_git.mkdir()
        self.write(
            "package.json",
            json.dumps({"name": "express-api", "dependencies": {"express": "^5.0.0"}}),
            root=non_git,
        )
        self.write(
            "Cargo.toml",
            '[package]\nname = "worker"\nversion = "0.1.0"\n',
            root=non_git,
        )
        report = inspect_project(non_git)
        self.assertFalse(report["git"]["is_repo"])
        self.assertFalse(report["recommendations"]["auto_merge_eligible"])
        stacks = {s["stack"]: s for s in report["stacks"]}
        self.assertEqual(stacks["node"]["recommended_manager"], "n")
        self.assertEqual(stacks["rust"]["recommended_manager"], "rustup")

        # Empty git repo without commits + reserved branch conflict check
        self.init_git("main", with_commit=False)
        empty_report = inspect_project(self.repo)
        self.assertTrue(empty_report["git"]["is_repo"])
        self.assertFalse(empty_report["git"]["has_commits"])
        self.assertTrue(empty_report["git"]["blockers"])

        self.init_git("main", with_commit=True)
        self.git("branch", "bugpilot")
        conflict_report = inspect_project(self.repo)
        self.assertEqual(conflict_report["git"]["reserved_branch_conflict"], "bugpilot")
        self.assertFalse(conflict_report["recommendations"]["agent_repair_eligible"])

    def test_invalid_declarations_never_echo_file_contents(self):
        self.init_git()
        marker = "UNTRUSTED_MARKER"
        for raw in (
            marker,
            "3.13.13\n" + marker,
            "\033[2J" + marker,
            marker + "x" * 4096,
            marker + "x" * (2 * 1024 * 1024),
        ):
            with self.subTest(size=len(raw)):
                for file in (".node-version", ".python-version", "app/.java-version"):
                    self.write(file, raw)
                self.write("app/settings.gradle", "include ':app'")
                self.write("package.json", json.dumps({"engines": {"node": raw}}))
                report = inspect_project(self.repo)
                self.assertFalse(report["all_sdks_ready"])
                self.assertNotIn(marker, json.dumps(report))
                for item in report["stacks"]:
                    self.assertFalse(item["sdk_ready"])
                    self.assertFalse(item["install_actions"])
                    self.assertTrue(item["notes"])

    def test_registration_checks_joint_path_and_registered_head(self):
        from bugpilot import db, projects, inspect_env

        self.install_node("24.20.0")
        self.install_node("18.20.0")
        a = self.repo
        b = self.base / "extra"
        b.mkdir()
        for path, version in ((a, "24.20.0"), (b, "18.20.0")):
            self.repo = path
            self.init_git("main")
            self.git("branch", "release")
            self.write(".node-version", version)
            self.git("add", ".")
            self.git(
                "-c",
                "user.name=Tester",
                "-c",
                "user.email=tester@example.invalid",
                "commit",
                "-qm",
                "fixture",
            )
            self.assertTrue(inspect_project(path)["all_sdks_ready"])
        db.setup()
        single = projects.register(a, [], main_branch="release", allow_model_data=True)
        check = inspect_env.registration_sdks(single.repos)[0]
        self.assertFalse(check["baseline_matches_head"])
        self.assertFalse(check["sdks_ready"])
        both = projects.register(a, [b], main_branch="main", allow_model_data=True)
        results = inspect_env.registration_sdks(both.repos)
        self.assertEqual(len(results), 2)
        for result in results:
            self.assertTrue(result["baseline_matches_head"])
            self.assertFalse(result["sdks_ready"])
            self.assertIn("node", result["pending_stacks"])

    def test_settings_plugin_constraints_apply_to_android(self):
        self.init_git()
        self.install_sdkman()
        self.write(".sdkmanrc", "java=21.0.6-tem\ngradle=8.10.2")
        self.write(
            "app/build.gradle.kts",
            'plugins { id("com.android.application") }\nandroid { compileSdk = 35 }',
        )
        self.write(
            "settings.gradle.kts",
            'pluginManagement { plugins { id("com.android.application") version "9.0.0" } }\ninclude(":app")',
        )
        item = inspect_project(self.repo)["stacks"][0]
        self.assertFalse(item["sdk_ready"])
        self.assertIn("Android Gradle Plugin", " ".join(item["notes"]))

    def test_invalid_versions_never_produce_install_actions(self):
        self.init_git()
        for name, value in {
            "mobile/pubspec.yaml": "name: app",
            "mobile/.fvmrc": '{"flutter":"not a version"}',
            "api/.sdkmanrc": "java=21.0.6-tem extra\ngradle=bad",
            "api/settings.gradle": "include ':app'",
            "Gemfile": "",
            ".ruby-version": "3.3.0 # extra",
            "Cargo.toml": "",
            "rust-toolchain.toml": '[toolchain]\nchannel="not valid"',
            "go.mod": "module demo\ngo invalid",
            "web/package.json": '{"engines":{"node":"invalid"}}',
            ".python-version": "invalid",
        }.items():
            self.write(name, value)
        items = inspect_project(self.repo)["stacks"]
        self.assertEqual(len(items), 7)
        for item in items:
            with self.subTest(item["stack"]):
                self.assertFalse(item["install_sdk_cmd"])
                self.assertEqual(item["install_actions"], [])
                self.assertFalse(item["sdk_ready"])
                self.assertTrue(item["notes"])

    def test_npm_installed_n_link_is_trusted_only_in_its_package(self):
        self.init_git()
        self.write("package.json", "{}")
        n = self.write(".n/lib/node_modules/n/bin/n", root=self.home, executable=True)
        alias = self.home / ".n/bin/n"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(n)
        with (
            patch("bugpilot.host.version_manager_bins", return_value=[]),
            patch("bugpilot.detect._BREW", ()),
        ):
            self.assertTrue(
                inspect_project(self.repo)["stacks"][0]["manager_installed"]
            )
            alias.unlink()
            alias.symlink_to(self.write("n", executable=True))
            self.assertFalse(
                inspect_project(self.repo)["stacks"][0]["manager_installed"]
            )

    def test_preview_uses_brew_alias_and_install_uses_verified_target(self):
        from bugpilot import inspect_env

        brew = self.home / "brew"
        target = self.write("Cellar/fvm/3.2/bin/fvm-cli", root=brew, executable=True)
        alias = brew / "bin/fvm"
        alias.parent.mkdir()
        alias.symlink_to(target)
        with (
            patch("bugpilot.detect._BREW", (brew,)),
            patch("bugpilot.host.version_manager_bins", return_value=[alias.parent]),
        ):
            self.assertEqual(inspect_env._which_trusted("fvm", self.home), str(alias))
            self.assertEqual(inspect_env._manager_entry("fvm", self.home), target)

    def test_sdk_install_uses_the_inspected_manager_and_not_the_checkout(self):
        from bugpilot import inspect_env
        from bugpilot.cli.onboarding import _execute_sdk_install_action
        from bugpilot.cli_ui import UI

        target = self.write(
            ".n/lib/node_modules/n/bin/n", root=self.home, executable=True
        )
        alias = self.home / ".n/bin/n"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(target)
        init = self.write(".sdkman/bin/sdkman-init.sh", root=self.home)
        pyenv = self.write(".pyenv/bin/pyenv", root=self.home, executable=True)
        untrusted = self.write("bin/n", executable=True)
        shadow = self.home / ".local/bin/n"
        shadow.parent.mkdir(parents=True)
        shadow.symlink_to(untrusted)
        ui = UI(plain=True)
        n_action = inspect_env._actions("n", [("node", "24.20.0")])[0][0]
        p_action = inspect_env._actions("pyenv", [("python", "3.13.13")])[0][0]
        j_action = inspect_env._actions("sdkman", [("java", "21.0.6-tem")])[0][0]
        with (
            patch.dict(
                os.environ,
                PATH=str(untrusted.parent),
                N_PREFIX=str(self.repo),
                SDKMAN_DIR=str(self.repo),
                BASH_ENV=str(self.repo / "init.sh"),
            ),
            patch("bugpilot.detect._BREW", ()),
            patch("bugpilot.host.HOST_TOOL_BINS", ()),
            patch("bugpilot.cli_ui.UI.write"),
            patch(
                "subprocess.run", return_value=subprocess.CompletedProcess([], 0)
            ) as run,
        ):
            self.assertTrue(_execute_sdk_install_action("n", n_action, ui))
            self.assertEqual(
                run.call_args.args[0], [str(target), "download", "24.20.0"]
            )
            self.assertEqual(run.call_args.kwargs["cwd"], self.home)
            env = run.call_args.kwargs["env"]
            self.assertNotIn(str(self.repo), env["PATH"])
            self.assertIsNone(env.get("BASH_ENV"))
            self.assertEqual(env["N_PREFIX"], str(self.home / ".n"))
            self.assertEqual(os.environ["N_PREFIX"], str(self.repo))
            self.assertTrue(_execute_sdk_install_action("sdkman", j_action, ui))
            self.assertIn(str(init), run.call_args.args[0])
            self.assertEqual(
                run.call_args.kwargs["env"]["SDKMAN_DIR"], str(self.home / ".sdkman")
            )
            self.assertTrue(_execute_sdk_install_action("pyenv", p_action, ui))
            self.assertEqual(run.call_args.args[0], [str(pyenv), "install", "3.13.13"])
            run.return_value = subprocess.CompletedProcess(
                [], 1, stderr="Cookie: sid=fixture\nfailed"
            )
            with patch.object(ui, "note") as output:
                self.assertFalse(_execute_sdk_install_action("n", n_action, ui))
                self.assertNotIn("fixture", str(output.call_args_list))
                self.assertIn("已隐藏", str(output.call_args_list))
            with patch.dict(os.environ, PYENV_ROOT=str(self.repo)):
                run.reset_mock()
                self.assertFalse(_execute_sdk_install_action("pyenv", p_action, ui))
                self.assertEqual(os.environ["PYENV_ROOT"], str(self.repo))
                run.assert_not_called()
            alias.unlink()
            init.unlink()
            run.reset_mock()
            self.assertFalse(_execute_sdk_install_action("n", n_action, ui))
            self.assertFalse(_execute_sdk_install_action("sdkman", j_action, ui))
            run.assert_not_called()
            shadow.unlink()
            self.write(".local/bin/n", root=self.home, executable=True)
            (self.home / ".n").rename(self.home / "elsewhere")
            (self.home / ".n").symlink_to(self.home / "elsewhere")
            self.assertFalse(_execute_sdk_install_action("n", n_action, ui))
            run.assert_not_called()

    def test_root_inspection_follows_registered_subdirectory_guide(self):
        from bugpilot import db, guides, projects

        self.init_git()
        target = self.write("web/AGENTS.md", "Web instructions").parent
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "add guide",
        )
        db.setup()
        info = projects.register(target, [], allow_model_data=True)
        report = inspect_project(self.repo)
        actual = guides.project_guides_report(info.id)["repositories"][0]
        self.assertEqual(actual["baseline_files"], ["web/AGENTS.md"])
        self.assertEqual(report["guides"]["baseline_files"], actual["baseline_files"])
        self.assertFalse(report["recommendations"]["guide_needed"])

    def test_range_is_not_a_pin_and_path_cannot_supply_an_untrusted_manager(self):
        self.init_git()
        self.write("package.json", '{"engines":{"node":"<20"}}')
        self.write("bin/n", "", executable=True)
        with (
            patch.dict(os.environ, {"PATH": str(self.repo / "bin")}),
            patch("bugpilot.detect.installed_nodes", return_value=[]),
            patch("bugpilot.host.version_manager_bins", return_value=[]),
        ):
            item = inspect_project(self.repo)["stacks"][0]
        self.assertFalse(item["manager_installed"])
        self.assertFalse(item["install_actions"])
        self.assertFalse(item["install_sdk_cmd"])
        self.assertTrue(item["notes"])

    def test_deep_target_and_truncated_or_empty_scan(self):
        self.init_git()
        empty = inspect_project(self.repo)
        self.assertFalse(empty["all_sdks_ready"])
        target = self.write("company/product/frontend/package.json", "{}").parent
        self.write(".node-version", "24.20.0")
        for i in range(55):
            (self.repo / f"module{i}").mkdir()
        self.install_node()
        report = inspect_project(target)
        self.assertTrue(report["scan_truncated"])
        self.assertFalse(report["all_sdks_ready"])
        self.assertEqual(report["stacks"][0]["subdir"], "company/product/frontend")
        self.assertTrue(report["stacks"][0]["sdk_ready"])

    def test_deep_only_sdk_does_not_claim_automatic_selection(self):
        self.init_git()
        self.install_node()
        target = self.write("company/product/frontend/package.json", "{}").parent
        report = inspect_project(target)
        self.assertFalse(report["scan_truncated"])
        self.assertTrue(report["stacks"][0]["sdk_ready"])
        self.assertFalse(report["stacks"][0]["agent_path_ready"])
        self.assertFalse(report["all_sdks_ready"])
        self.write("package.json", '{"workspaces":["company/product/*"]}')
        self.assertTrue(inspect_project(target)["all_sdks_ready"])

    def test_unparseable_python_metadata_requires_review(self):
        self.init_git()
        self.install_python()
        self.write("pyproject.toml", "[project")
        item = inspect_project(self.repo)["stacks"][0]
        self.assertFalse(item["sdk_ready"])
        self.assertFalse(item["install_actions"])

    def test_flutter_root_pin_and_go_workspace_minimum(self):
        self.init_git()
        self.write(".fvmrc", '{"flutter":"3.29.0"}')
        self.write(
            "mobile/pubspec.yaml",
            "name: mobile\ndependencies:\n  flutter:\n    sdk: flutter\n",
        )
        self.write("go.work", "go 1.25.0\nuse ./server\n")
        self.write("server/go.mod", "module demo\ngo 1.22\n")
        self.install_go("1.22.1")
        self.install_fvm("3.30.0")
        with patch("bugpilot.detect._BREW", ()):
            items = {i["stack"]: i for i in inspect_project(self.repo)["stacks"]}
        self.assertEqual(items["flutter"]["install_sdk_cmd"], "fvm install 3.29.0")
        self.assertFalse(items["flutter"]["sdk_ready"])
        self.assertIn("go1.25.0", items["go"]["install_sdk_cmd"])
        self.assertNotIn("--default", items["go"]["install_sdk_cmd"])
        self.assertFalse(items["go"]["sdk_ready"])

    def test_sdkman_exact_tag_gradle_and_maven(self):
        # The runner may already provide Maven and Gradle via Homebrew.
        self.enterContext(patch("bugpilot.detect._BREW", ()))
        self.init_git()
        self.install_sdkman()
        self.write("api/.sdkmanrc", "java=21.0.6-zulu\ngradle=8.12.1")
        self.write("api/settings.gradle", "include ':app'")
        self.write(
            "other/pom.xml", "<project><java.version>21</java.version></project>"
        )
        items = {i["stack"]: i for i in inspect_project(self.repo)["stacks"]}
        self.assertFalse(items["java-maven"]["sdk_ready"])
        jvm = items["java-gradle"]
        self.assertFalse(jvm["sdk_ready"])
        self.assertIn("sdk install java 21.0.6-zulu", jvm["install_sdk_cmd"])
        self.assertIn("sdk install gradle 8.12.1", jvm["install_sdk_cmd"])
        self.write(
            ".sdkman/candidates/maven/3.9.9/bin/mvn", root=self.home, executable=True
        )
        items = {i["stack"]: i for i in inspect_project(self.repo)["stacks"]}
        self.assertTrue(items["java-maven"]["sdk_ready"])

    def test_android_rejects_conflicting_plugin_or_gradle_jdk_settings(self):
        self.init_git()
        self.install_sdkman()
        self.write("settings.gradle", "include ':app'")
        build = self.write(
            "build.gradle", 'plugins { id("com.android.application") version "9.0.0" }'
        )
        self.write(".sdkmanrc", "java=21.0.6-tem\ngradle=8.10.2")
        item = inspect_project(self.repo)["stacks"][0]
        self.assertFalse(item["sdk_ready"])
        self.assertFalse(item["install_actions"])
        self.assertIn("Android Gradle Plugin", " ".join(item["notes"]))
        build.write_text("android { compileSdk = 35 }")
        self.write("gradle/gradle-daemon-jvm.properties", "toolchainVersion=17")
        item = inspect_project(self.repo)["stacks"][0]
        self.assertFalse(item["sdk_ready"])
        self.assertIn("daemon JDK", " ".join(item["notes"]))

    def test_android_requires_matching_platform_and_build_tools(self):
        self.init_git()
        self.install_sdkman()
        self.write("settings.gradle", "include ':app'")
        build = self.write("app/build.gradle", "android { compileSdk = 36 }")
        self.assertFalse(inspect_project(self.repo)["all_sdks_ready"])
        build.write_text('android { compileSdk = 35\n buildToolsVersion "34.0.0" }')
        self.assertFalse(inspect_project(self.repo)["all_sdks_ready"])
        build.write_text("android { compileSdk = 35 }")
        self.assertTrue(inspect_project(self.repo)["all_sdks_ready"])

    def test_agent_path_uses_matching_versions_and_reports_conflicts(self):
        self.init_git()
        old = self.install_go("1.22.1")
        self.install_go("1.24.2")
        self.write("go.mod", "module demo\ngo 1.22\ntoolchain go1.22.1")
        self.write("web/package.json", '{"engines":{"node":"18.20.0"}}')
        node = self.install_node("18.20.0")
        self.install_node()
        env = isolation.bash_env(self.base / "session", repositories=[self.repo])
        for tool, expected in [("node", node), ("go", old)]:
            self.assertEqual(shutil.which(tool, path=env["PATH"]), str(expected))
        self.assertEqual(env["GOTOOLCHAIN"], "local")
        self.write("other/package.json", '{"engines":{"node":"24.20.0"}}')
        report = inspect_project(self.repo)
        nodes = [i for i in report["stacks"] if i["ecosystem"] == "node"]
        self.assertEqual(len(nodes), 2)
        for item in nodes:
            self.assertTrue(item["sdk_installed"])
            self.assertTrue(item["sdk_ready"])
            self.assertFalse(item["agent_path_ready"])
        self.assertFalse(report["all_sdks_ready"])

    def test_uv_python3_is_usable_in_guided_validation(self):
        from bugpilot import guides

        self.init_git()
        self.write(".python-version", "3.13.13")
        exe = self.write(
            ".local/share/uv/python/cpython-3.13.13-macos-aarch64-none/bin/python3",
            root=self.home,
            executable=True,
        )
        report = inspect_project(self.repo)
        self.assertEqual(report["stacks"][0]["matched_executable"], str(exe))
        self.assertTrue(report["all_sdks_ready"])
        commands = guides.detect_validation_commands(self.repo, report["stacks"])
        self.assertEqual(commands[0][0], "python3 -m compileall -q .")

    def test_new_repository_pin_takes_priority_over_an_older_fallback(self):
        self.init_git()
        self.install_node("18.20.8")
        pinned = self.install_node("24.20.0")
        self.write(".node-version", "24.20.0")
        self.write("package.json", '{"name":"app"}')
        env = isolation.bash_env(
            self.base / "session",
            repositories=[self.repo],
            toolchains={str(self.repo): {"node": "18.20.8"}},
        )
        self.assertEqual(shutil.which("node", path=env["PATH"]), str(pinned))

        self.write(".node-version", "invalid")
        with patch(
            "bugpilot.inspect_env._readonly_repo_guide",
            return_value={"toolchains": {"node": "18.20.8"}},
        ):
            item = inspect_project(self.repo)["stacks"][0]
        self.assertFalse(item["sdk_ready"])
        self.assertIsNone(item["matched_executable"])

    def test_homebrew_framework_python_uses_isolated_libexec_without_shadowing_node(
        self,
    ):
        self.init_git()
        brew = self.base / "homebrew"
        real_py = self.write(
            "Cellar/python@3.14/3.14.4_1/Frameworks/Python.framework/Versions/3.14/bin/python3.14",
            "#!/bin/sh\nprintf 'Python 3.14.4\\n'\n",
            root=brew,
            executable=True,
        )
        libexec_py = brew / "Cellar/python@3.14/3.14.4_1/libexec/bin/python"
        libexec_py.parent.mkdir(parents=True, exist_ok=True)
        libexec_py.symlink_to(real_py)
        brew_py3 = brew / "bin/python3"
        brew_py3.parent.mkdir(parents=True, exist_ok=True)
        brew_py3.symlink_to(real_py)
        # Put a conflicting Node 24 binary in Homebrew's shared bin/ while project pins Node 18.
        brew_node = self.write(
            "Cellar/node/24.20.0/bin/node",
            "#!/bin/sh\nprintf 'v24.20.0\\n'\n",
            root=brew,
            executable=True,
        )
        (brew / "bin/node").symlink_to(brew_node)
        pinned_node = self.install_node("18.20.0")
        self.write(
            "pyproject.toml", '[project]\nname = "svc"\nrequires-python = ">=3.14"\n'
        )
        self.write("web/package.json", '{"engines":{"node":"18.20.0"}}')
        with (
            patch("bugpilot.detect._BREW", (brew,)),
            patch("bugpilot.detect._HOST_BIN", (str(brew / "bin"),)),
            patch("bugpilot.detect._version_probe", return_value="Python 3.14.4"),
        ):
            report = inspect_project(self.repo)
            self.assertTrue(report["all_sdks_ready"])
            by_stack = {s["stack"]: s for s in report["stacks"]}
            self.assertEqual(by_stack["python"]["matched_executable"], str(libexec_py))
            env = isolation.bash_env(self.base / "session", repositories=[self.repo])
            self.assertEqual(shutil.which("node", path=env["PATH"]), str(pinned_node))
            self.assertEqual(shutil.which("python", path=env["PATH"]), str(libexec_py))

    def test_go_conflicting_toolchains_and_legacy_minor_pin(self):
        self.init_git()
        self.write("go.work", "go 1.22\ntoolchain go1.22.1\nuse ./server\n")
        self.write("server/go.mod", "module demo\ngo 1.22\ntoolchain go1.24.2\n")
        with patch("bugpilot.detect.installed_go", return_value=[]):
            server_go = next(
                s
                for s in inspect_project(self.repo)["stacks"]
                if s["stack"] == "go" and s["subdir"] == "server"
            )
            self.assertFalse(server_go["sdk_ready"])
            self.assertEqual(server_go["install_actions"], [])
            self.assertIn("冲突", " ".join(server_go["notes"]))

        (self.repo / "go.work").unlink()
        self.write("server/go.mod", "module demo\ngo 1.20\n")
        with patch("bugpilot.detect.installed_go", return_value=[]):
            legacy = inspect_project(self.repo)["stacks"][0]
            self.assertEqual(
                legacy["install_sdk_cmd"],
                'source "$HOME/.gvm/scripts/gvm" && gvm install go1.20 -B',
            )
            self.assertEqual(
                legacy["install_actions"],
                [
                    {
                        "tool": "go",
                        "version": "1.20",
                        "argv": ["gvm", "install", "go1.20", "-B"],
                    }
                ],
            )

    def test_flutter_dual_platform_skips_embedded_swift_and_exports_native_tool_env(
        self,
    ):
        from bugpilot import inspect_env

        self.write(
            "pubspec.yaml",
            "name: sample_flutter\nenvironment:\n  sdk: ^3.8.0\ndependencies:\n  flutter:\n    sdk: flutter\n",
        )
        self.write(".fvmrc", '{"flutter": "3.41.7"}\n')
        self.write(
            "android/app/build.gradle.kts",
            'android {\n  namespace = "com.sample.app"\n  compileSdk = 36\n}\n',
        )
        self.write("ios/Podfile", "platform :ios, '13.0'\n")
        self.write("ios/Runner.swift", "import UIKit\n")
        self.write("macos/Runner.swift", "import Cocoa\n")

        fake_home = self.base / "fake-home"
        flutter_sdk = fake_home / "fvm/versions/3.41.7"
        flutter_bin = flutter_sdk / "bin/flutter"
        java_home = fake_home / ".sdkman/candidates/java/17.0.18-zulu"
        java_bin = java_home / "bin/java"
        android_sdk = fake_home / "Library/Android/sdk"
        (android_sdk / "platforms/android-36").mkdir(parents=True)
        (android_sdk / "platforms/android-36/android.jar").write_bytes(b"jar")
        for exe in (flutter_bin, java_bin):
            exe.parent.mkdir(parents=True, exist_ok=True)
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)

        with (
            patch.object(inspect_env.Path, "home", return_value=fake_home),
            patch(
                "bugpilot.detect.installed_flutter",
                return_value=[((3, 41, 7), flutter_bin, flutter_sdk)],
            ),
            patch(
                "bugpilot.detect.installed_sdkman",
                side_effect=lambda _plan, tool: (
                    [((17, 0, 18), java_bin, java_home)] if tool == "java" else []
                ),
            ),
            patch("bugpilot.previews.android.sdk", return_value=android_sdk.resolve()),
            patch.object(
                inspect_env,
                "_which_trusted",
                side_effect=lambda name, _home=None, *, canonical=False: {
                    "fvm": "/opt/homebrew/bin/fvm",
                    "pod": "/opt/homebrew/bin/pod",
                }.get(name, ""),
            ),
            patch.object(inspect_env.Path, "is_file", Path.is_file),
        ):
            report = inspect_project(self.repo)
            env = inspect_env.agent_tool_env([self.repo])

        self.assertEqual([s["stack"] for s in report["stacks"]], ["flutter"])
        self.assertTrue(report["all_sdks_ready"])
        self.assertEqual(report["stacks"][0]["notes"], [])
        self.assertEqual(
            report["recommendations"]["preview_candidates"], ["android", "ios"]
        )
        self.assertEqual(env.get("FLUTTER_SUPPRESS_ANALYTICS"), "true")
        self.assertEqual(env.get("ANDROID_HOME"), str(android_sdk.resolve()))
        self.assertEqual(env.get("JAVA_HOME"), str(java_bin.parent.parent.resolve()))

    def test_static_html_and_react_vite_recommend_static_preview(self):
        # 1. Pure static HTML site with build.sh
        self.write("index.html", "<!doctype html><h1>Site</h1>\n")
        self.write(
            "build.sh",
            '#!/usr/bin/env bash\nDIST_ROOT="$SCRIPT_DIR/dist"\nPUBLISH_DIR="$DIST_ROOT/sites"\n',
        )
        report = inspect_project(self.repo)
        self.assertEqual([s["stack"] for s in report["stacks"]], ["static-html"])
        self.assertTrue(report["all_sdks_ready"])
        self.assertIn("static", report["recommendations"]["preview_candidates"])

        # 2. React + Vite project with tsc && vite build
        react_repo = self.base / "react_app"
        react_repo.mkdir()
        (react_repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "react-app",
                    "scripts": {"build": "tsc -b && vite build"},
                    "dependencies": {"react": "^19.0.0"},
                    "devDependencies": {
                        "vite": "^7.0.0",
                        "@vitejs/plugin-react": "^4.0.0",
                    },
                }
            )
        )
        (react_repo / "index.html").write_text('<!doctype html><div id="root"></div>\n')
        subprocess.run(
            ["/usr/bin/git", "-C", str(react_repo), "init", "-q", "-b", "main"],
            check=True,
        )
        subprocess.run(["/usr/bin/git", "-C", str(react_repo), "add", "."], check=True)
        subprocess.run(
            [
                "/usr/bin/git",
                "-C",
                str(react_repo),
                "-c",
                "user.name=T",
                "-c",
                "user.email=t@e.invalid",
                "commit",
                "-qm",
                "init",
            ],
            check=True,
        )
        react_report = inspect_project(react_repo)
        self.assertIn("static", react_report["recommendations"]["preview_candidates"])

    def test_adapts_recommended_manager_to_fnm_and_uv_and_reads_tool_versions_and_mise_toml(
        self,
    ):
        self.init_git("main")
        self.write(
            ".tool-versions",
            "# asdf / mise declarations\nnodejs 22.14.0\n",
        )
        self.write(
            "mise.toml",
            '[tools]\npython = "3.12.9"\n',
        )
        self.write(
            "package.json",
            json.dumps({"name": "web-app", "dependencies": {"vue": "^3.5.0"}}),
        )
        self.write("requirements.txt", "httpx==0.28.0\n")

        # Install fnm and uv (without n or pyenv) under self.home.
        self.write(
            ".local/share/fnm/aliases/default/bin/fnm",
            "#!/bin/sh\n",
            root=self.home,
            executable=True,
        )
        self.write(".local/bin/uv", "#!/bin/sh\n", root=self.home, executable=True)
        (self.home / ".local/share/uv").mkdir(parents=True, exist_ok=True)

        orig_host_tool = __import__(
            "bugpilot.detect", fromlist=["_host_tool"]
        )._host_tool
        with (
            patch("bugpilot.detect.installed_nodes", return_value=[]),
            patch(
                "bugpilot.detect._host_tool",
                side_effect=lambda p, kind: (
                    None if kind == "python" else orig_host_tool(p, kind)
                ),
            ),
        ):
            report = inspect_project(self.repo)

        by_stack = {s["stack"]: s for s in report["stacks"]}
        self.assertEqual(
            by_stack["vue"]["version_sources"], {".tool-versions#nodejs": "22.14.0"}
        )
        self.assertEqual(by_stack["vue"]["recommended_manager"], "fnm")
        self.assertTrue(by_stack["vue"]["manager_installed"])
        self.assertEqual(by_stack["vue"]["install_sdk_cmd"], "fnm install 22.14.0")

        self.assertEqual(
            by_stack["python"]["version_sources"], {"mise.toml#tools.python": "3.12.9"}
        )
        self.assertEqual(by_stack["python"]["recommended_manager"], "uv")
        self.assertTrue(by_stack["python"]["manager_installed"])
        self.assertEqual(
            by_stack["python"]["install_sdk_cmd"], "uv python install 3.12.9"
        )


if __name__ == "__main__":
    unittest.main()
