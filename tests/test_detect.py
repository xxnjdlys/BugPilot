import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bugpilot.detect import _host_tool, _version_probe, branches, detect, tool_env


class DetectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="bugpilot-detection-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "repository with spaces"
        self.repo.mkdir()
        self.home = self.base / "home"
        self.home.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.enterContext(
            patch.dict("os.environ", {"EXAMPLE_SECRET": "never pass this"}, clear=True)
        )
        self.git("init", "-q", "-b", "main")
        self.git(
            "-c",
            "user.name=Detection Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "test baseline",
        )

    def git(self, *args, cwd=None):
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.repo,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def write(self, relative, content="", *, root=None, executable=False):
        path = (root or self.repo) / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        if executable:
            path.chmod(0o755)
        return path

    def tool(self, relative, version=""):
        return self.write(
            relative,
            f"#!/bin/sh\nprintf '%s\\n' '{version}'\n",
            root=self.home,
            executable=True,
        )

    def python(self, version="3.13.13"):
        return self.tool(f".pyenv/versions/{version}/bin/python")

    def node(self, version="24.20.0", *, active=False):
        relative = ".n/bin/node" if active else f".n/n/versions/node/{version}/bin/node"
        return self.tool(relative, "v" + version)

    def js(self, name="vue", **fields):
        self.write(
            "package.json", json.dumps({"dependencies": {name: "1.0.0"}, **fields})
        )

    def go(self, version="1.26.2"):
        self.write(f".gvm/gos/go{version}/VERSION", "go" + version, root=self.home)
        return self.tool(f".gvm/gos/go{version}/bin/go")

    def sdkman(self, gradle, java="21.0.10-zulu"):
        self.tool(f".sdkman/candidates/java/{java}/bin/java")
        return self.tool(f".sdkman/candidates/gradle/{gradle}/bin/gradle")

    def flutter(self, version, dart):
        root = self.home / f"fvm/versions/{version}"
        self.tool(f"fvm/versions/{version}/bin/flutter")
        self.tool(f"fvm/versions/{version}/bin/cache/dart-sdk/bin/dart")
        self.write("bin/cache/flutter_tools.snapshot", root=root)
        self.write(
            "bin/cache/flutter.version.json",
            json.dumps({"frameworkVersion": version, "dartSdkVersion": dart}),
            root=root,
        )
        return root

    def test_nested_file_resolves_real_git_root_default_branch_and_guides(self):
        self.git("branch", "other")
        self.git(
            "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/other"
        )
        self.git("checkout", "-qb", "feature/my-branch")
        self.write("AGENTS.md", "project guide")
        self.write("CLAUDE.md", "root guide")
        self.write("src/AGENTS.override.md", "subtree guide")
        location = self.write("src/main.py")
        alias = self.base / "linked"
        alias.symlink_to(self.repo, target_is_directory=True)
        detected = detect(alias / location.relative_to(self.repo))
        self.assertEqual(detected["path"], str(self.repo))
        self.assertEqual(detected["name"], self.repo.name)
        # 默认主分支不随检出分支或 origin 默认分支变化：有 main 就取 main。
        self.assertEqual(detected["branch"], "main")
        self.assertEqual(
            detected["guides"], ["AGENTS.md", "CLAUDE.md", "src/AGENTS.override.md"]
        )
        self.assertEqual(
            set(detected),
            {
                "path",
                "name",
                "stack",
                "branch",
                "checks",
                "blockers",
                "managers",
                "guides",
            },
        )
        self.assertEqual(detected["stack"], "unknown")
        self.assertTrue(detected["blockers"])

    def test_default_branch_prefers_develop_then_master_then_main(self):
        self.git("checkout", "-qb", "feature/my-branch")
        self.assertEqual(detect(self.repo)["branch"], "main")
        self.git("branch", "master")
        self.assertEqual(detect(self.repo)["branch"], "master")
        self.git("branch", "develop")
        self.assertEqual(detect(self.repo)["branch"], "develop")
        # Candidates follow `git branch` order and never include repair branches.
        self.git("branch", "bugpilot/bug-1-1")
        self.assertEqual(
            branches(self.repo), ["develop", "feature/my-branch", "main", "master"]
        )

    def test_default_branch_falls_back_to_the_first_local_branch(self):
        trunk = self.base / "trunk"
        self.git("init", "-q", "-b", "trunk", str(trunk), cwd=self.base)
        self.git(
            "-c",
            "user.name=Detection Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "baseline",
            cwd=trunk,
        )
        self.git("branch", "release", cwd=trunk)
        self.git("branch", "bugpilot/bug-1-1", cwd=trunk)
        self.assertEqual(detect(trunk)["branch"], "release")
        self.assertEqual(branches(trunk), ["release", "trunk"])

    def test_branches_require_the_registered_repository_root(self):
        self.write("src/main.py")
        for path in (self.repo / "src", self.base / "missing"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                branches(path)

    def test_reserved_bugpilot_branch_blocks_and_is_excluded_from_candidates(self):
        from bugpilot.detect import default_branch, reserved_branch_conflict

        self.git("branch", "bugpilot")
        self.assertEqual(branches(self.repo), ["main"])
        self.assertEqual(default_branch(["bugpilot", "main"]), "main")
        self.assertEqual(default_branch(["BugPilot", "release"]), "release")
        self.assertEqual(reserved_branch_conflict(["BugPilot", "release"]), "BugPilot")
        detected = detect(self.repo)
        self.assertEqual(detected["branch"], "main")
        self.assertTrue(
            any(
                "与修复分支前缀 bugpilot/ 冲突" in reason
                for reason in detected["blockers"]
            ),
            detected["blockers"],
        )

    def test_linked_worktree_gets_its_own_root_branch_and_dependencies(self):
        self.node("24.20.0")
        self.js(engines={"node": "24.20.0"}, scripts={"lint": "eslint ."})
        self.write("node_modules/eslint/bin/eslint.js")
        self.write(".gitignore", "node_modules/\n")
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Detection Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        worktree = self.base / "isolated"
        self.git("worktree", "add", "-qb", "bugpilot/bug-1-1", str(worktree))
        self.assertEqual(detect(self.repo)["blockers"], [])
        detected = detect(worktree)
        self.assertEqual(detected["path"], str(worktree))
        # 修复分支不能当主分支，所以 worktree 自己的 bugpilot/* 分支不参与默认解析。
        self.assertEqual(detected["branch"], "main")
        self.assertTrue(
            any("node_modules" in reason for reason in detected["blockers"])
        )

    def test_worktree_recheck_never_probes_node_redirected_to_original_repo(self):
        self.js(engines={"node": "93.93.93"}, scripts={"test": "node --test"})
        sentinel = self.base / "unexpected-execution"
        target = self.write(
            "bin/node",
            f"#!/bin/sh\ntouch {shlex.quote(str(sentinel))}\nprintf 'v93.93.93\\n'\n",
            executable=True,
        )
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Detection Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        worktree = self.base / "isolated"
        self.git("worktree", "add", "-qb", "bugpilot/bug-1-1", str(worktree))
        active = self.home / ".n/bin/node"
        active.parent.mkdir(parents=True)
        active.symlink_to(target)
        with (
            patch("bugpilot.detect._BREW", ()),
            patch("bugpilot.detect._version_probe") as probe,
        ):
            detected = detect(worktree)
            env = tool_env(worktree)
        probe.assert_not_called()
        self.assertFalse(sentinel.exists())
        self.assertTrue(any("Node.js" in reason for reason in detected["blockers"]))
        self.assertNotIn(str(active.parent), env["PATH"].split(":"))

    def test_node_ignores_external_prefix_and_redirected_cache_directory(self):
        self.js(engines={"node": "93.93.93"}, scripts={"test": "node --test"})
        prefix = self.base / "other"
        self.write(
            "bin/node",
            "#!/bin/sh\nprintf 'v93.93.93\\n'\n",
            root=prefix,
            executable=True,
        )
        cached = self.home / ".n/n/versions/node/93.93.93"
        cached.parent.mkdir(parents=True)
        cached.symlink_to(prefix, target_is_directory=True)
        with (
            patch.dict("os.environ", {"N_PREFIX": str(prefix)}),
            patch("bugpilot.detect._BREW", ()),
            patch("bugpilot.detect._version_probe") as probe,
        ):
            detected = detect(self.repo)
        probe.assert_not_called()
        self.assertTrue(any("Node.js" in reason for reason in detected["blockers"]))

    def test_node_preserves_active_alias_to_its_own_versioned_installation(self):
        active = self.node("24.20.0")
        self.node("26.3.0")
        self.js(scripts={"test": "node --test"})
        (self.repo / "node_modules").mkdir()
        alias = self.home / ".n/bin/node"
        alias.parent.mkdir(parents=True)
        alias.symlink_to(active)
        with (
            patch("bugpilot.detect._BREW", ()),
            patch("bugpilot.detect._version_probe") as probe,
        ):
            self.assertEqual(detect(self.repo)["blockers"], [])
            self.assertEqual(
                tool_env(self.repo)["PATH"].split(":")[0], str(active.parent)
            )
        probe.assert_not_called()

    def test_project_node_tie_uses_native_homebrew_order(self):
        from bugpilot.detect import installed_nodes

        native = self.tool("apple/Cellar/node@22/22.14.0/bin/node")
        fallback = self.tool("intel/Cellar/node@22/22.14.0/bin/node")
        roots = (self.home / "apple", self.home / "intel")
        with patch("bugpilot.detect._BREW", roots):
            self.assertEqual(
                [exe for _, exe, _ in installed_nodes()], [native, fallback]
            )

    def test_homebrew_alias_requires_a_matching_versioned_formula_target(self):
        prefix = self.home / "homebrew"
        binary = self.tool("homebrew/Cellar/node/26.3.0/bin/node")
        alias = prefix / "bin/node"
        alias.parent.mkdir()
        alias.symlink_to(binary)
        with (
            patch("bugpilot.detect._BREW", (prefix,)),
            patch("bugpilot.detect._HOST_BIN", (str(alias.parent),)),
        ):
            self.assertEqual(_host_tool(alias, "node"), (binary, binary.parent.parent))
            fake = self.write("Cellar/node/26.3.0/bin/node", executable=True)
            alias.unlink()
            alias.symlink_to(fake)
            self.assertIsNone(_host_tool(alias, "node"))

    def test_version_probe_uses_canonical_sandbox_target_and_fails_closed(self):
        executable = self.tool(".n/bin/installed-node")
        alias = executable.with_name("node")
        alias.symlink_to(executable)
        sandbox = self.tool("sandbox-exec")
        with (
            patch("bugpilot.detect.sys.platform", "darwin"),
            patch("bugpilot.detect._SANDBOX", sandbox),
            patch("bugpilot.detect._probe", return_value="v24.20.0") as probe,
        ):
            self.assertEqual(_version_probe(alias, alias.parent), "v24.20.0")
            argv = probe.call_args.args[0]
            self.assertEqual(argv[:2], [str(sandbox), "-p"])
            self.assertEqual(argv[3:], [str(executable), "--version"])
            self.assertIn("(deny default)", argv[2])
            self.assertIn(
                f"(allow process-exec (literal {json.dumps(str(executable))}))", argv[2]
            )
            self.assertNotIn("(allow network", argv[2])
            self.assertNotIn("(allow file-write", argv[2])
        with (
            patch("bugpilot.detect.sys.platform", "darwin"),
            patch("bugpilot.detect._SANDBOX", sandbox.with_name("absent")),
            patch("bugpilot.detect._probe") as probe,
        ):
            self.assertEqual(_version_probe(alias, alias.parent), "")
        probe.assert_not_called()
        with (
            patch("bugpilot.detect.sys.platform", "linux"),
            patch("bugpilot.detect._probe", return_value="") as probe,
        ):
            self.assertEqual(_version_probe(alias, alias.parent), "")
            probe.assert_called_once()
            argv = probe.call_args.args[0]
            self.assertEqual(argv[0], "/usr/bin/bwrap")
            self.assertIn("--unshare-all", argv)
            self.assertEqual(
                argv[-6:],
                [
                    "--ro-bind",
                    str(alias.parent),
                    str(alias.parent),
                    "--",
                    str(executable),
                    "--version",
                ],
            )
        alias.unlink()
        alias.symlink_to(self.write("outside-node", executable=True))
        with (
            patch("bugpilot.detect._SANDBOX", sandbox),
            patch("bugpilot.detect._probe") as probe,
        ):
            self.assertEqual(_version_probe(alias, alias.parent), "")
        probe.assert_not_called()

    def test_missing_non_repository_and_bare_paths_raise_value_error(self):
        self.git("init", "-q", "--bare", str(self.base / "bare"), cwd=self.base)
        for path in (self.base, self.base / "missing", self.base / "bare"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                detect(path)

    def test_unborn_repository_blocks_baseline(self):
        unborn = self.base / "unborn"
        self.git("init", "-q", "-b", "main", str(unborn), cwd=self.base)
        detected = detect(unborn)
        self.assertEqual(detected["branch"], "")
        self.assertTrue(any("本地基线" in reason for reason in detected["blockers"]))

    def test_python_selects_pinned_pyenv_and_does_not_inherit_secrets(self):
        selected = self.python()
        self.python("3.14.4")
        self.write(".python-version", "3.13.13\n")
        self.write(
            "pyproject.toml",
            "[project]\nrequires-python = '>=3.13,<3.14'\ndependencies = []\n",
        )
        self.write(
            "tests/test_sample.py",
            "raise AssertionError('detection must not import this')\n",
        )
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "python")
        self.assertEqual(detected["checks"], ["python -m unittest discover -s tests"])
        self.assertEqual(detected["blockers"], [])
        env = tool_env(self.repo)
        self.assertEqual(env["PATH"].split(":")[0], str(selected.parent))
        self.assertEqual(set(env), {"PATH", "PYTHONNOUSERSITE"})

    def test_pyenv_accepts_in_installation_alias_but_rejects_external_target(self):
        alias = self.python()
        executable = alias.with_name("python3.13")
        alias.rename(executable)
        alias.symlink_to(executable)
        self.write(".python-version", "3.13.13")
        self.write("tests/test_case.py")
        with patch("bugpilot.detect._version_probe", return_value=""):
            self.assertEqual(detect(self.repo)["blockers"], [])
            alias.unlink()
            alias.symlink_to(self.write("untrusted-python", executable=True))
            self.assertTrue(
                any("Python 3" in reason for reason in detect(self.repo)["blockers"])
            )
            self.assertNotIn(str(alias.parent), tool_env(self.repo)["PATH"].split(":"))

    def test_python_names_the_dependency_file_without_trusting_project_venv(self):
        self.python()
        self.write(".python-version", "3.13.13")
        self.write("tests/test_sample.py")
        self.write(".venv/bin/python", executable=True)
        self.write("requirements.txt", "fastapi==0.128.8\nPyJWT[crypto]==2.12.1\n")
        blockers = detect(self.repo)["blockers"]
        self.assertEqual(len(blockers), 1)
        self.assertIn("requirements.txt", blockers[0])
        self.assertIn("仅支持标准库", blockers[0])
        self.assertIn(".venv", blockers[0])
        self.assertNotIn("fastapi", blockers[0])
        self.assertNotIn(".venv", tool_env(self.repo)["PATH"])

    def test_python_rejects_extra_dependencies_incompatible_pin_and_symlinked_test(
        self,
    ):
        self.python()
        self.write(".python-version", "3.13.13")
        self.write(
            "pyproject.toml",
            "[project]\nrequires-python = '~=3.14.0'\ndependencies = ['pytest']",
        )
        foreign = self.write("outside.py", root=self.base)
        self.write("tests/test_ok.py")
        (self.repo / "tests/test_outside.py").symlink_to(foreign)
        detected = detect(self.repo)
        self.assertTrue(any("Python 3" in reason for reason in detected["blockers"]))
        self.assertTrue(
            any("依赖配置：pyproject.toml" in reason for reason in detected["blockers"])
        )
        self.assertTrue(
            any("test_outside.py" in reason for reason in detected["blockers"])
        )

    def test_python_only_pyproject_or_version_declaration_can_enable_unittest(self):
        self.python()
        self.write("pyproject.toml", "[project]\nrequires-python = '==3.13.*'\n")
        self.write("tests/test_case.py")
        self.assertEqual(detect(self.repo)["blockers"], [])
        (self.repo / "pyproject.toml").unlink()
        self.write(".python-version", "3.13.13\n")
        self.assertEqual(detect(self.repo)["blockers"], [])

    def test_javascript_stacks_use_direct_node_commands_and_respect_constraints(self):
        self.node("26.3.0", active=True)
        selected = self.node("24.20.0")
        self.write(".node-version", "24.20.0\n")
        self.write("pnpm-lock.yaml")
        self.write("node_modules/vitest/vitest.mjs")
        for dependency, expected in (
            ("vue", "vue"),
            ("react", "react"),
            ("@dcloudio/uni-app", "uni-app"),
        ):
            with self.subTest(stack=expected):
                self.js(
                    dependency,
                    packageManager="pnpm@10.0.0",
                    engines={"node": "^24.18 || >=26"},
                    scripts={"test": "vitest"},
                )
                detected = detect(self.repo)
                self.assertEqual(detected["stack"], expected)
                self.assertEqual(detected["managers"], ["n", "pnpm"])
                self.assertEqual(detected["blockers"], [])
                self.assertEqual(
                    [shlex.split(check) for check in detected["checks"]],
                    [["node", "node_modules/vitest/vitest.mjs", "run"]],
                )
                self.assertEqual(
                    tool_env(self.repo)["PATH"].split(":")[0], str(selected.parent)
                )

    def test_javascript_does_not_adopt_shell_lifecycle_or_conflicting_declarations(
        self,
    ):
        self.node("24.20.0")
        self.write(".nvmrc", "v22.0.0\n")
        self.write(".node-version", "24.20.0\n")
        self.write("package-lock.json")
        self.write("yarn.lock")
        self.write(
            "scripts/contracts.test.mjs", "throw new Error('not run during detection')"
        )
        self.write("node_modules/eslint/bin/eslint.js")
        self.js(
            scripts={
                "prelint": "eject",
                "lint": "eslint .",
                "test": "node --test; other",
                "test:api": "node --test scripts/contracts.test.mjs",
            }
        )
        detected = detect(self.repo)
        self.assertEqual(
            detected["checks"],
            [
                "node node_modules/eslint/bin/eslint.js .",
                "node --test scripts/contracts.test.mjs",
            ],
        )
        self.assertTrue(
            any("版本声明冲突" in reason for reason in detected["blockers"])
        )
        self.assertTrue(
            any("多个 JavaScript 包管理器" in reason for reason in detected["blockers"])
        )
        self.assertTrue(
            any("test 脚本不在" in reason for reason in detected["blockers"])
        )

    def test_metadata_symlink_is_not_followed_out_of_repository(self):
        outside = self.write(
            "package.json",
            json.dumps({"dependencies": {"vue": "3.0.0"}}),
            root=self.base,
        )
        (self.repo / "package.json").symlink_to(outside)
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "unknown")
        self.assertTrue(
            any("不安全的元数据路径" in reason for reason in detected["blockers"])
        )

    def test_go_uses_local_toolchain_and_vendor_or_blocks_external_module(self):
        selected = self.go()
        self.write(
            "go.mod",
            "module example.invalid/test\ngo 1.26\ntoolchain go1.26.2\nrequire example.invalid/module v1.0.0\n",
        )
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "go")
        self.assertTrue(
            any("离线模块缓存" in reason for reason in detected["blockers"])
        )
        self.write("vendor/modules.txt")
        detected = detect(self.repo)
        self.assertEqual(
            detected["checks"], ["go test -mod=vendor -buildvcs=false ./..."]
        )
        self.assertEqual(detected["blockers"], [])
        env = tool_env(self.repo)
        self.assertEqual(env["GOTOOLCHAIN"], "local")
        self.assertEqual(env["GOPROXY"], "off")
        self.assertEqual(env["GOWORK"], "off")
        self.assertEqual(env["PATH"].split(":")[0], str(selected.parent))

    def test_go_rejects_external_toolchain_metadata_and_binaries(self):
        go = self.go("93.3.1")
        self.write("go.mod", "module example.invalid/test\ngo 93.3.1\n")
        self.assertEqual(detect(self.repo)["blockers"], [])
        version = go.parent.parent / "VERSION"
        version.unlink()
        version.symlink_to(self.write("go.version", "go93.3.1"))
        self.assertTrue(
            any(" Go " in reason for reason in detect(self.repo)["blockers"])
        )
        version.unlink()
        version.write_text("go93.3.1")
        go.unlink()
        go.symlink_to(self.write("untrusted-go", executable=True))
        self.assertTrue(
            any(" Go " in reason for reason in detect(self.repo)["blockers"])
        )

    def test_go_rejects_workspaces_and_missing_requested_toolchain(self):
        self.go()
        self.write(
            "go.mod", "module example.invalid/test\ngo 1.26\ntoolchain go2.1.0\n"
        )
        self.write("go.work", "go 1.26\nuse .\n")
        detected = detect(self.repo)
        self.assertTrue(any("本机已安装" in reason for reason in detected["blockers"]))
        self.assertTrue(any("Go 工作区" in reason for reason in detected["blockers"]))

    def test_android_does_not_invoke_wrapper_and_respects_sdkman(self):
        gradle = self.sdkman("8.14.4")
        (self.home / "Library/Android/sdk/platforms").mkdir(parents=True)
        self.write(".sdkmanrc", "java=21.0.10-zulu\ngradle=8.14.4\n")
        self.write("settings.gradle", "include ':app', ':library'")
        self.write(
            "build.gradle",
            "plugins { id 'com.android.application' version '8.13.2' apply false }",
        )
        self.write(
            "AGENTS.md", "Use `gradle :library:lint :app:lint`, not `gradle publish`.\n"
        )
        self.write(
            "gradle/wrapper/gradle-wrapper.properties",
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.14.4-bin.zip",
        )
        self.write("gradlew", "this is not an executable fixture")
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "android")
        self.assertEqual(detected["blockers"], [])
        self.assertEqual(
            shlex.split(detected["checks"][0]),
            [
                "gradle",
                "--offline",
                "--no-daemon",
                "--console=plain",
                "-Porg.gradle.java.installations.auto-download=false",
                ":library:lint",
                ":app:lint",
            ],
        )
        self.assertIn(str(gradle.parent), tool_env(self.repo)["PATH"].split(":"))
        self.assertTrue(tool_env(self.repo)["JAVA_HOME"].endswith("21.0.10-zulu"))
        self.write(
            "gradle/wrapper/gradle-wrapper.properties",
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-9.4.1-all.zip",
        )
        self.assertTrue(
            any("版本声明冲突" in reason for reason in detect(self.repo)["blockers"])
        )

    def test_sdkman_rejects_directory_redirection_even_with_matching_pin(self):
        gradle = self.sdkman("8.14.4")
        (self.home / "Library/Android/sdk/platforms").mkdir(parents=True)
        self.write(".sdkmanrc", "java=21.0.10-zulu\ngradle=8.14.4\n")
        self.write("settings.gradle", "include ':library'")
        self.write(
            "build.gradle", "plugins { id 'com.android.application' version '8.13.2' }"
        )
        self.assertEqual(detect(self.repo)["blockers"], [])
        original = gradle.parent.parent
        foreign = self.base / "unexpected-gradle"
        original.rename(foreign)
        original.symlink_to(foreign, target_is_directory=True)
        self.assertTrue(
            any("Gradle" in reason for reason in detect(self.repo)["blockers"])
        )
        self.assertNotIn(str(gradle.parent), tool_env(self.repo)["PATH"].split(":"))

    def test_flutter_matches_dart_and_fvm_then_requires_worktree_packages(self):
        selected = self.flutter("3.41.7", "3.11.5")
        self.flutter("3.44.0", "3.12.0")
        self.write(".fvmrc", json.dumps({"flutter": "3.41.7"}))
        self.write(
            "pubspec.yaml",
            "environment:\n  sdk: ^3.11.5\ndependencies:\n  flutter:\n    sdk: flutter\n",
        )
        self.write("android/settings.gradle.kts", 'include(":app")')
        self.write("test/widget/simple_test.dart")
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "flutter")
        self.assertEqual(detected["managers"], ["fvm", "sdkman"])
        self.assertTrue(any("Dart 包配置" in reason for reason in detected["blockers"]))
        self.write(
            ".dart_tool/package_config.json",
            json.dumps({"packages": [{"name": "demo", "rootUri": "../"}]}),
        )
        detected = detect(self.repo)
        self.assertEqual(detected["blockers"], [])
        self.assertEqual(
            detected["checks"],
            [
                "flutter --suppress-analytics analyze --no-pub",
                "flutter --suppress-analytics test --no-pub",
            ],
        )
        self.assertEqual(tool_env(self.repo)["FLUTTER_ROOT"], str(selected))
        self.write(
            ".dart_tool/package_config.json",
            json.dumps({"packages": [{"name": "demo", "rootUri": self.base.as_uri()}]}),
        )
        self.assertTrue(
            any("越界" in reason for reason in detect(self.repo)["blockers"])
        )

    def test_flutter_ignores_external_cache_and_sdk_directory_redirect(self):
        sdk = self.flutter("3.41.7", "3.11.5")
        self.write(".fvmrc", json.dumps({"flutter": "3.41.7"}))
        self.write("pubspec.yaml", "dependencies:\n  flutter:\n    sdk: flutter\n")
        external = self.base / "unexpected-fvm"
        external.mkdir()
        sdk.rename(external / sdk.name)
        sdk.symlink_to(external / sdk.name, target_is_directory=True)
        with patch.dict("os.environ", {"FVM_CACHE_PATH": str(external)}):
            self.assertTrue(
                any("Flutter/FVM" in reason for reason in detect(self.repo)["blockers"])
            )
            self.assertNotIn("FLUTTER_ROOT", tool_env(self.repo))

    def test_multiple_top_level_stacks_are_not_chosen_silently(self):
        self.write("go.mod", "module example.invalid/test\ngo 1.26\n")
        self.write("pyproject.toml", "[project]\nname='test'\n")
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "go+python")
        self.assertEqual(detected["checks"], [])
        self.assertTrue(
            any("多种顶层技术栈" in reason for reason in detected["blockers"])
        )

    def test_npm_workspaces_detects_uni_app_and_ignores_symlink_or_escape(self):
        self.write(
            "package.json",
            json.dumps(
                {
                    "name": "monorepo",
                    "private": True,
                    "workspaces": ["apps/*", "../outside"],
                    "devDependencies": {"esbuild": "0.20.2"},
                }
            ),
        )
        self.write(
            "apps/client/package.json",
            json.dumps(
                {
                    "name": "@demo/client",
                    "dependencies": {"@dcloudio/uni-app": "3.0.0"},
                }
            ),
        )
        outside = self.base / "outside"
        outside.mkdir()
        (outside / "package.json").write_text(
            json.dumps({"dependencies": {"react": "19.0.0"}})
        )
        (self.repo / "apps" / "linked").symlink_to(outside, target_is_directory=True)
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "uni-app")

    def test_static_html_site_without_package_json_is_detected(self):
        self.write("index.html", "<!doctype html><title>Static</title>\n")
        detected = detect(self.repo)
        self.assertEqual(detected["stack"], "static-html")
        self.assertEqual(detected["blockers"], [])

    def test_multi_manager_node_python_java_flutter_without_default_managers(self):
        from bugpilot import detect as detect_mod

        def make_exec(path: Path) -> Path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)
            return path

        # 1. Node installed only via nvm / fnm / Volta / mise / asdf (no ~/.n)
        nvm_node = make_exec(self.home / ".nvm/versions/node/v22.14.0/bin/node")
        volta_node = make_exec(self.home / ".volta/tools/image/node/20.19.1/bin/node")
        # Symlink escaping outside version directory must be rejected.
        outside = self.base / "escaped"
        make_exec(outside / "node")
        escaped_nvm = self.home / ".nvm/versions/node/v24.1.0/bin/node"
        escaped_nvm.parent.mkdir(parents=True, exist_ok=True)
        escaped_nvm.symlink_to(outside / "node")

        # 2. Python installed only via uv & mise (no pyenv)
        uv_py = make_exec(
            self.home
            / ".local/share/uv/python/cpython-3.13.13-macos-aarch64-none/bin/python3"
        )
        mise_py = make_exec(
            self.home / ".local/share/mise/installs/python/3.12.9/bin/python3"
        )

        # 3. Java installed only via system JVM + Homebrew Cellar (no SDKMAN)
        fake_jvm = self.base / "Library/Java/JavaVirtualMachines"
        jdk17_home = fake_jvm / "temurin-17.jdk/Contents/Home"
        make_exec(jdk17_home / "bin/java")
        (jdk17_home / "release").write_text('JAVA_VERSION="17.0.12"\n')

        fake_brew = self.base / "homebrew"
        jdk21_home = (
            fake_brew / "Cellar/openjdk@21/21.0.5/libexec/openjdk.jdk/Contents/Home"
        )
        make_exec(jdk21_home / "bin/java")
        (jdk21_home / "release").write_text('JAVA_VERSION="21.0.5"\n')

        # 4. Standalone Flutter SDK under ~/development/flutter (no FVM)
        flutter_sdk = self.home / "development/flutter"
        make_exec(flutter_sdk / "bin/flutter")
        make_exec(flutter_sdk / "bin/cache/dart-sdk/bin/dart")
        (flutter_sdk / "bin/cache/flutter.version.json").write_text(
            json.dumps({"frameworkVersion": "3.29.2", "dartSdkVersion": "3.7.2"})
        )
        (flutter_sdk / "bin/cache/flutter_tools.snapshot").write_bytes(b"snap")

        plan = detect_mod._Plan(self.repo)
        with (
            patch.object(detect_mod, "_BREW", (fake_brew,)),
            patch.object(detect_mod, "_JVM_ROOTS", (fake_jvm,)),
            patch.object(detect_mod, "_STUDIO_APPS", ()),
            patch.object(detect_mod, "_host_tool", return_value=None),
        ):
            nodes = detect_mod.installed_nodes()
            node_versions = [v for v, _, _ in nodes]
            self.assertIn((22, 14, 0), node_versions)
            self.assertIn((20, 19, 1), node_versions)
            self.assertNotIn((24, 1, 0), node_versions)
            self.assertIn(nvm_node, [exe for _, exe, _ in nodes])
            self.assertIn(volta_node, [exe for _, exe, _ in nodes])

            pythons = detect_mod.installed_pythons(plan, [])
            py_versions = [v for v, _, _ in pythons]
            self.assertIn((3, 13, 13), py_versions)
            self.assertIn((3, 12, 9), py_versions)
            self.assertIn(uv_py, [exe for _, exe, _ in pythons])
            self.assertIn(mise_py, [exe for _, exe, _ in pythons])

            javas = detect_mod.installed_java(plan)
            java_versions = [v for v, _, _ in javas]
            self.assertIn((17, 0, 12), java_versions)
            self.assertIn((21, 0, 5), java_versions)

            flutters = detect_mod.installed_flutter(plan, [])
            self.assertIn((3, 29, 2), [v for v, _, _ in flutters])
            self.assertIn(flutter_sdk / "bin/flutter", [exe for _, exe, _ in flutters])
