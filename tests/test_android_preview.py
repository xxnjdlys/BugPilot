"""Android 安装包隔离自动构建：执行器、产物校验、挂回路径、停止与恢复、锁、命令行与安装钩子。

全部使用临时数据根与临时 Git 仓库。依赖安装步骤在测试里替换为写日志，构建命令在真实
Seatbelt 沙箱里用 shell 脚本产出替身安装包；校验用的 aapt2 与 java 仍是 `ApkCase` 的替身。
不真的执行 npm ci、Gradle 或联网，也不使用真实项目名或应用名。"""

import hashlib
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from bugpilot import db, host, notify, worker
from bugpilot.previews import android, shared
from bugpilot.previews.shared import PreviewError
from scripts import install
from test_apk import CERT, OTHER_CERT, ApkCase, package as apk
from test_build_preview import PACKAGE
from test_wechat_preview import PID, cli, git


REAL_TICK = android.tick
REAL_WAKE = android.wake
REAL_TOOLS = android.tools


class AndroidCase(ApkCase):
    """Android 构建执行器夹具：替换依赖安装步骤并记录通知，其余步骤真实执行。"""

    def setUp(self):
        super().setUp()
        self.notices = []
        self.before_step = None
        self.step_names = []
        self.install_step = None
        self.install_calls = []
        real_step = android.Executor._step

        def step(executor, name, argv, cwd, env, profile, log, timeout):
            self.step_names.append(name)
            if self.before_step is not None:
                self.before_step(name)
            if name == "依赖安装":
                if self.install_step is not None:
                    return self.install_step(
                        executor, argv, cwd, env, profile, log, timeout, real_step
                    )
                log.write(
                    f"\n== {name} ==\n== 依赖安装（测试跳过，不执行 npm ci） ==\n".encode()
                )
                return
            return real_step(executor, name, argv, cwd, env, profile, log, timeout)

        self.enterContext(patch.object(android.Executor, "_step", step))

        def record(conn, event, pid, number, **fields):
            self.notices.append((event, pid, number, fields))
            return 0

        self.enterContext(patch.object(notify, "enqueue", side_effect=record))
        self.enterContext(patch.object(notify, "wake"))
        self.enterContext(
            patch.object(host, "_maven_official_reachable", return_value=True)
        )
        host.reset_maven_probe_cache()
        self.addCleanup(host.reset_maven_probe_cache)

    def android_cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = android.run_cli(cli.parser().parse_args(["android", *args]))
        self.assertEqual(code, 0)
        return out.getvalue()

    def set_fix(self, fix):
        self.fix = fix
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET commits=? WHERE id=("
                "SELECT id FROM runs WHERE project_id=? AND number=? "
                "AND result='modified' ORDER BY id DESC LIMIT 1)",
                (json.dumps([f"{self.repo.name}: {fix}"]), PID, self.number),
            )

    def commit_work(self, files, message="Build change"):
        git(self.work, "add", "--", *files)
        git(self.work, "commit", "-qm", message)
        fix = git(self.work, "rev-parse", "HEAD")
        self.set_fix(fix)
        return fix

    def write_script(self, body, message="Build script"):
        script = self.work / "build-apk.sh"
        script.write_text("#!/bin/sh\nset -eu\n" + body)
        script.chmod(0o755)
        return self.commit_work(["build-apk.sh"], message)

    def write_project_script(self, body, message="Project build script"):
        script = self.repo / "build-apk.sh"
        script.write_text("#!/bin/sh\nset -eu\n" + body)
        script.chmod(0o755)
        git(self.repo, "add", "--", "build-apk.sh")
        git(self.repo, "commit", "-qm", message)
        return git(self.repo, "rev-parse", "HEAD")

    def recipe_script(
        self,
        package_name=PACKAGE,
        code="100",
        version="0.1.0-debug",
        label="示例应用（调试）",
        cert=CERT,
        out="dist/app/release.apk",
    ):
        return (
            "mkdir -p dist/app\n"
            f"printf 'BUGPILOT-APK|{package_name}|{code}|{version}|{label}|{cert}|1\\n'"
            f" > {out}\n"
            "echo built\n"
        )

    def register_recipe(self, *, command=None, restore=None, globs=None):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET command=?, restore=?, apk=? "
                "WHERE project_id=? AND platform='android'",
                (
                    json.dumps(["sh", "build-apk.sh"] if command is None else command),
                    json.dumps(restore or []),
                    json.dumps(["dist/**/*.apk"] if globs is None else globs),
                    PID,
                ),
            )

    def scripted_install(self, outcomes):
        """替身 npm ci：在真实沙箱里按次序返回退出码，或用 0 时限模拟超时。"""
        self.install_calls = []

        def install(executor, argv, cwd, env, profile, log, timeout, real_step):
            index = len(self.install_calls)
            self.install_calls.append(index + 1)
            outcome = outcomes[min(index, len(outcomes) - 1)]
            if outcome == "timeout":
                argv = ["/bin/sh", "-c", "sleep 5"]
                timeout = 0
            else:
                argv = [
                    "/bin/sh",
                    "-c",
                    f"echo attempt {index + 1}; exit {int(outcome)}",
                ]
            return real_step(
                executor, "依赖安装", argv, cwd, env, profile, log, timeout
            )

        self.install_step = install

    def queue_and_run(self):
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        with patch.object(android.signal, "signal"):
            self.assertEqual(android.run(), 0)
        return run_id

    def build(self, body, *, restore=None, globs=None):
        self.write_script(body)
        self.register_recipe(restore=restore, globs=globs)
        return self.queue_and_run()

    def assert_failed(self, run_id, reason):
        self.assertEqual(self.result(run_id)[0], "failed")
        self.assertIn(reason, self.result(run_id)[1])
        entry = self.entry()
        self.assertEqual(entry["status"], "failed")
        self.assertIn(reason, entry["error"])
        self.assertEqual(self.files(), [])
        self.assertFalse(android.run_dir(PID, run_id).exists())
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.assertTrue(
            any(f"Android 构建 #{run_id} 失败" in text for text in self.events())
        )
        self.assertTrue(
            any(event == "preview.apk_failed" for event, *_ in self.notices),
            self.notices,
        )


class BuildSuccessTest(AndroidCase):
    def test_cleanup_error_after_commit_preserves_ready_package(self):
        with patch.object(android, "_drop", side_effect=[PermissionError, None]):
            run_id = self.build(self.recipe_script())
        self.assertEqual(self.result(run_id), ("ready", ""))
        self.assertTrue(android.apk_path(run_id).is_file())

    def test_successful_build_is_ready_downloadable_and_notified(self):
        run_id = self.build(self.recipe_script())
        apk_file = android.apk_path(run_id)
        data = apk_file.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        with db.connect() as conn:
            build = conn.execute(
                "SELECT step FROM build_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            run = conn.execute(
                "SELECT result, error FROM runs WHERE id=?", (run_id,)
            ).fetchone()
            package = conn.execute(
                "SELECT * FROM apks WHERE run_id=?", (run_id,)
            ).fetchone()
        self.assertEqual(build["step"], "ready")
        self.assertEqual((run["result"], run["error"]), ("ready", ""))
        self.assertEqual(
            (
                package["size"],
                package["sha256"],
                package["package_name"],
                package["version_name"],
                package["version_code"],
                package["label"],
                package["cert_sha256"],
                package["removed_at"],
            ),
            (
                len(data),
                digest,
                PACKAGE,
                "0.1.0-debug",
                100,
                "示例应用（调试）",
                CERT,
                "",
            ),
        )
        self.assertTrue(package["ready_at"])
        entry = self.entry()
        info = entry["android"]
        self.assertEqual(
            (entry["status"], entry["run_id"], info["step"], info["source"]),
            ("ready", run_id, "ready", "build"),
        )
        self.assertEqual(info["label"], "示例应用（调试）")
        self.assertEqual(
            (info["version_name"], info["version_code"]), ("0.1.0-debug", 100)
        )
        self.assertEqual((info["size"], info["sha256"]), (len(data), digest))
        self.assertEqual(info["package_name"], PACKAGE)
        self.assertEqual(info["cert_sha256"], CERT)
        self.assertTrue(info["ready_at"])
        self.assertEqual(info["download_url"], f"/api/projects/{PID}/runs/{run_id}/apk")
        self.assertEqual(
            info["qr_url"], f"/api/projects/{PID}/runs/{run_id}/apk/qr.png"
        )
        served = self.member.get(info["download_url"])
        self.assertEqual(served.status_code, 200)
        self.assertEqual(served.content, data)
        detail = self.detail()
        self.assertEqual(
            (detail["bug"]["status"], detail["bug"]["test_version"]),
            ("retest", f"Android 预览 #{run_id}"),
        )
        self.assertTrue(any("Android 安装包已就绪" in text for text in self.events()))
        self.assertTrue(
            any(
                event == "preview.apk_ready" and pid == PID and number == self.number
                for event, pid, number, _ in self.notices
            ),
            self.notices,
        )
        self.assertEqual(self.files(), [apk_file.name])
        self.assertEqual(apk_file.stat().st_mode & 0o777, 0o600)
        self.assertFalse(android.run_dir(PID, run_id).exists())

    def test_unregistered_build_command_refuses_start_and_auto_returns_none(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET command='', auto_build=1 WHERE project_id=?",
                (PID,),
            )
        refused = self.act("start_preview", platform="android", check=409)
        self.assertIn("未登记构建命令", refused.json()["detail"])
        with db.connect(write=True) as conn:
            with self.assertRaisesRegex(PreviewError, "未登记构建命令"):
                android.enqueue(conn, PID, self.number, origin="manual", actor="管理员")
        with db.connect(write=True) as conn:
            self.assertIsNone(android.enqueue_auto(conn, PID, self.number))
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM build_runs").fetchone()[0], 0
            )


class ProjectBuildTest(AndroidCase):
    def issue_audit(self):
        with db.connect() as conn:
            return conn.execute(
                "SELECT status,test_version,updated_at,"
                "(SELECT count(*) FROM events WHERE project_id=bugs.project_id "
                "AND number=bugs.number) FROM bugs WHERE project_id=? AND number=?",
                (PID, self.number),
            ).fetchone()

    def test_project_build_ready_views_and_stop_have_no_issue_side_effects(self):
        issue_run = self.seed("android", "ready", step="ready", origin="manual")
        before = self.issue_audit()
        fix = self.write_project_script(self.recipe_script())
        self.register_recipe()
        run_id = self.seed_project("android", "queued", fix=fix)

        with patch.object(android.signal, "signal"):
            self.assertEqual(android.run(), 0)

        self.assertEqual(self.result(run_id), ("ready", ""))
        self.assertEqual(self.result(issue_run), ("ready", ""))
        with db.connect() as conn:
            run = conn.execute(
                "SELECT r.number,r.stage,r.branch,r.commits,b.origin,b.step "
                "FROM runs r JOIN build_runs b ON b.run_id=r.id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            project_view = android.views(conn, PID, None)[0]
            issue_view = android.views(conn, PID, self.number)[0]
        self.assertEqual(
            (run["number"], run["stage"], run["branch"], run["origin"], run["step"]),
            (None, "build", "main", "manual", "ready"),
        )
        self.assertEqual(json.loads(run["commits"]), [f"{self.repo.name}: {fix}"])
        self.assertEqual(
            (project_view.status, project_view.run_id, project_view.android.origin),
            ("ready", run_id, "manual"),
        )
        self.assertEqual(project_view.android.source, "build")
        self.assertEqual(
            project_view.android.download_url, f"/api/projects/{PID}/runs/{run_id}/apk"
        )
        self.assertEqual(issue_view.run_id, issue_run)
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])
        package = android.apk_path(run_id)
        self.assertTrue(package.is_file())
        self.assertFalse(android.run_dir(PID, run_id).exists())

        with db.connect(write=True) as conn:
            files = android.stop_run(conn, PID, None, run_id, "已停止", "管理员")
            stopped_view = android.views(conn, PID, None)[0]
        self.assertEqual(files, [package])
        self.assertEqual(stopped_view.status, "stopped")
        android.discard(files)
        self.assertFalse(package.exists())
        self.assertEqual(self.result(issue_run), ("ready", ""))
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])

    def test_project_source_change_rejects_ready_and_cleans_artifact(self):
        before = self.issue_audit()
        fix = self.write_project_script(self.recipe_script())
        self.register_recipe()
        run_id = self.seed_project("android", "queued", fix=fix)

        def move_baseline(name):
            if name != "构建安装包":
                return
            (self.repo / "moved.txt").write_text("new baseline head\n")
            git(self.repo, "add", "--", "moved.txt")
            git(self.repo, "commit", "-qm", "Move project baseline")

        self.before_step = move_baseline
        with patch.object(android.signal, "signal"):
            self.assertEqual(android.run(), 0)

        self.assertEqual(self.result(run_id), ("stopped", ""))
        with db.connect() as conn:
            self.assertEqual(android.views(conn, PID, None)[0].status, "stopped")
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM apks WHERE run_id=?", (run_id,)
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.files(), [])
        self.assertFalse(android.run_dir(PID, run_id).exists())
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])

    def test_project_failure_recovery_and_configuration_revoke_are_silent(self):
        before = self.issue_audit()
        fix = self.write_project_script("exit 3\n")
        self.register_recipe()
        failed = self.seed_project("android", "queued", fix=fix)
        with patch.object(android.signal, "signal"):
            self.assertEqual(android.run(), 0)
        self.assertEqual(self.result(failed)[0], "failed")
        self.assertEqual(self.files(), [])
        self.assertFalse(android.run_dir(PID, failed).exists())

        recovered = self.seed_project("android", "building", fix=fix, step="compile")
        run = android.run_dir(PID, recovered)
        (run / "source").mkdir(parents=True)
        (run / shared.MARKER).touch()
        (run / "source/left.txt").write_text("left")
        with db.connect(write=True) as conn:
            android.recover(conn)
        self.assertIn("执行器中断", self.result(recovered)[1])
        android.janitor({})
        self.assertFalse(run.exists())

        queued = self.seed_project("android", "queued", fix=fix)
        with db.connect(write=True) as conn:
            android.set_auto_build(conn, PID, False, "管理员")
        self.assertEqual(self.result(queued), ("queued", ""))
        with db.connect(write=True) as conn:
            android.set_enabled(conn, PID, False, "管理员")
        self.assertEqual(self.result(queued), ("stopped", "项目已停用 Android 预览"))
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])

    def test_project_repo_never_requires_a_repair_parent(self):
        repo = object()
        row = {
            "project_id": PID,
            "number": None,
            "stage": "build",
            "origin": "manual",
            "branch": "main",
            "fix": "a" * 40,
        }
        with (
            patch.object(
                android.wechat, "preview_repo", return_value=repo
            ) as validated,
            patch.object(android.repair, "_git") as git_check,
        ):
            self.assertIs(android._repo(row, self.root / "git-home"), repo)
        validated.assert_called_once()
        git_check.assert_not_called()


class ControlPlaneTest(AndroidCase):
    def test_repair_commit_touching_build_control_plane_fails(self):
        package = self.work / "package.json"
        package.write_text(package.read_text() + "\n")
        self.commit_work(["package.json"])
        first = self.queue_and_run()
        self.assert_failed(first, "修复提交改动了")
        (self.work / "app").mkdir(exist_ok=True)
        (self.work / "app/build.gradle").write_text("// changed\n")
        self.commit_work(["app/build.gradle"])
        second = self.queue_and_run()
        self.assert_failed(second, "修复提交改动了")
        self.assertIn("Gradle", self.result(second)[1])

    def test_version_only_pubspec_and_package_json_pass_control_plane(self):
        # 1. Pure package.json version bump passes full Android preview build.
        pkg = self.work / "package.json"
        data = json.loads(pkg.read_text())
        data["version"] = "1.2.3"
        pkg.write_text(json.dumps(data, indent=2) + "\n")
        self.commit_work(["package.json"])
        run_id = self.build(self.recipe_script(version="1.2.3"))
        self.assertEqual(self.result(run_id)[0], "ready")

        # 2. Pure pubspec.yaml version bump passes android._repo(); dependency edit is blocked.
        pubspec = self.work / "pubspec.yaml"
        base_yaml = (
            "name: demo\n"
            "version: 1.0.0+5\n"
            "dependencies:\n"
            "  flutter:\n"
            "    sdk: flutter\n"
        )
        pubspec.write_text(base_yaml)
        self.commit_work(["pubspec.yaml"], "seed pubspec")

        pubspec.write_text(base_yaml.replace("1.0.0+5", "1.0.1+5"))
        self.commit_work(["pubspec.yaml"], "bump flutter version")
        row = {
            "project_id": PID,
            "number": self.number,
            "branch": git(self.work, "rev-parse", "--abbrev-ref", "HEAD"),
            "fix": self.fix,
        }
        git_home = self.root / "git-home-version-ok"
        git_home.mkdir()
        android._repo(row, git_home)

        pubspec.write_text(base_yaml.replace("1.0.0+5", "1.0.2+5") + "  http: ^1.2.0\n")
        self.commit_work(["pubspec.yaml"], "bump version and add dep")
        row["fix"] = self.fix
        with self.assertRaisesRegex(PreviewError, "pubspec\\.yaml"):
            android._repo(row, git_home)


class ArtifactTest(AndroidCase):
    def test_built_package_must_match_registered_identity(self):
        for kwargs in (
            {"package_name": "com.example.other"},
            {"cert": OTHER_CERT},
        ):
            with self.subTest(kwargs=kwargs):
                run_id = self.build(self.recipe_script(**kwargs))
                self.assert_failed(run_id, "与登记不符")

    def test_artifact_rule_must_match_exactly_one_package(self):
        head = f"BUGPILOT-APK|{PACKAGE}|100|0.1.0-debug|示例应用（调试）|{CERT}|1\\n"
        cases = [
            "mkdir -p dist/app\necho no package\n",
            (
                "mkdir -p dist/app\n"
                f"printf '{head}' > dist/app/a.apk\n"
                f"printf '{head}' > dist/app/b.apk\n"
            ),
        ]
        for body in cases:
            with self.subTest(body=body):
                run_id = self.build(body)
                self.assert_failed(run_id, "须恰好一个")


class RestoreTest(AndroidCase):
    def test_ignored_path_is_restored_into_snapshot_for_the_build(self):
        (self.repo / ".gitignore").write_text("local-assets\n")
        (self.repo / "local-assets").mkdir()
        (self.repo / "local-assets/app-name.txt").write_text("本地配置应用")
        body = (
            "mkdir -p dist/app\n"
            "name=$(cat local-assets/app-name.txt)\n"
            f"printf 'BUGPILOT-APK|{PACKAGE}|100|0.1.0-debug|%s|{CERT}|1\\n'"
            ' "$name" > dist/app/release.apk\n'
            "echo built\n"
        )
        run_id = self.build(body, restore=["local-assets"])
        self.assertEqual(self.result(run_id), ("ready", ""))
        self.assertEqual(self.entry()["android"]["label"], "本地配置应用")
        with db.connect() as conn:
            label = conn.execute(
                "SELECT label FROM apks WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        self.assertEqual(label, "本地配置应用")

    def test_restored_path_must_exist_and_be_ignored(self):
        self.write_script(self.recipe_script())
        # 选一个不在快照里的未跟踪文件，才会走到“是否被忽略”的校验。
        (self.repo / "untracked.txt").write_text("not ignored")
        for restore, message in (
            (["untracked.txt"], "没有被 Git 忽略"),
            (["missing-dir/value.txt"], "不存在"),
        ):
            with self.subTest(restore=restore):
                self.register_recipe(restore=restore)
                run_id = self.queue_and_run()
                self.assert_failed(run_id, message)

    def test_auto_links_safe_ignored_configs_in_compile_only_and_skips_generated_files(
        self,
    ):
        (self.repo / ".gitignore").write_text(
            "\n".join(
                [
                    ".env",
                    ".secrets/",
                    "android/key.properties",
                    "android/local.properties",
                    "android/gradlew",
                    "android/gradle/wrapper/gradle-wrapper.jar",
                    "ios/Flutter/Generated.xcconfig",
                    "ios/Flutter/.last_build_id",
                    "ios/Flutter/App.framework/",
                    "build/",
                    ".dart_tool/",
                    "evil-link.txt",
                    "",
                ]
            )
        )
        (self.repo / ".env").write_text("APP_TITLE=自动关联应用\n")
        (self.repo / ".secrets/android").mkdir(parents=True)
        (self.repo / ".secrets/android/signing.txt").write_text("store-ok")
        skipped_secret_local = self.repo / ".secrets/android/local.properties"
        skipped_secret_local.write_text("sdk.dir=/host/sdk\n")
        (self.repo / "android/gradle/wrapper").mkdir(parents=True)
        (self.repo / "android/key.properties").write_text("keyAlias=upload\n")
        (self.repo / "android/local.properties").write_text("sdk.dir=/host/sdk\n")
        (self.repo / "android/gradlew").write_text("#!/bin/sh\nexit 99\n")
        (self.repo / "android/gradle/wrapper/gradle-wrapper.jar").write_bytes(b"jar")
        (self.repo / "ios/Flutter/App.framework").mkdir(parents=True)
        (self.repo / "ios/Flutter/Generated.xcconfig").write_text("FLUTTER_ROOT=/bad\n")
        (self.repo / "ios/Flutter/.last_build_id").write_text("old-id\n")
        (self.repo / "ios/Flutter/App.framework/App").write_bytes(b"macho")
        (self.repo / "build").mkdir()
        (self.repo / "build/ignored.txt").write_text("stale")
        (self.repo / ".dart_tool").mkdir()
        (self.repo / ".dart_tool/package_config.json").write_text("{}")
        outside = self.root / "outside-secret.txt"
        outside.write_text("top-secret")
        os.symlink(outside, self.repo / "evil-link.txt")

        # 依赖安装阶段：任何自动关联文件都不得暴露给生命周期脚本
        def check_not_linked_during_install(
            executor, argv, cwd, env, profile, log, timeout, real_step
        ):
            probe = [
                "/bin/sh",
                "-c",
                "test ! -e .env && test ! -e android/key.properties "
                "&& test ! -e .secrets/android/signing.txt",
            ]
            return real_step(
                executor, "依赖安装", probe, cwd, env, profile, log, timeout
            )

        self.install_step = check_not_linked_during_install

        body = (
            "set -eu\n"
            'grep -q "keyAlias=upload" android/key.properties\n'
            'grep -q "store-ok" .secrets/android/signing.txt\n'
            # 父目录为真实可写目录，构建期可自由生成同级新文件
            "echo generated > android/gradlew\n"
            "echo sibling > .secrets/android/runtime.tmp\n"
            # 原业务仓库中的被关联文件仍受 Seatbelt 写保护
            "if (echo tampered >> android/key.properties) 2>/dev/null; then exit 41; fi\n"
            # 生成物、构建缓存、local.properties 与符号链接一律排除，且绝对路径亦不可读
            "for p in android/local.properties android/gradle/wrapper/gradle-wrapper.jar "
            "ios/Flutter/Generated.xcconfig ios/Flutter/.last_build_id "
            "ios/Flutter/App.framework/App build/ignored.txt "
            ".dart_tool/package_config.json evil-link.txt "
            ".secrets/android/local.properties; do\n"
            '  if [ -e "$p" ] || [ -L "$p" ]; then echo "unexpected: $p"; exit 42; fi\n'
            "done\n"
            f'if cat "{skipped_secret_local}" >/dev/null 2>&1; then exit 43; fi\n'
            "mkdir -p dist/app\n"
            "name=$(sed -n 's/^APP_TITLE=//p' .env)\n"
            f"printf 'BUGPILOT-APK|{PACKAGE}|100|0.1.0-debug|%s|{CERT}|1\\n'"
            ' "$name" > dist/app/release.apk\n'
        )
        # restore=[]（未登记任何 --restore），编译期自动只读关联生效
        run_id = self.build(body, restore=[])
        self.assertEqual(self.result(run_id), ("ready", ""), self.result(run_id))
        self.assertEqual(self.entry()["android"]["label"], "自动关联应用")
        self.assertEqual(
            (self.repo / "android/key.properties").read_text(), "keyAlias=upload\n"
        )
        self.assertFalse((self.repo / ".secrets/android/runtime.tmp").exists())
        log_text = android.log_path(run_id).read_text()
        self.assertIn("已自动关联本地未入库配置", log_text)


class StepTest(AndroidCase):
    def test_step_markers_advance_from_install_to_compile(self):
        self.write_script(self.recipe_script())
        self.register_recipe()
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        seen = []

        def observe(name):
            with db.connect() as conn:
                step = conn.execute(
                    "SELECT step FROM build_runs WHERE run_id=?", (run_id,)
                ).fetchone()["step"]
            seen.append((name, step))

        self.before_step = observe
        with patch.object(android.signal, "signal"):
            self.assertEqual(android.run(), 0)
        self.assertEqual(seen, [("依赖安装", "install"), ("构建安装包", "compile")])
        with db.connect() as conn:
            step = conn.execute(
                "SELECT step FROM build_runs WHERE run_id=?", (run_id,)
            ).fetchone()["step"]
        self.assertEqual(step, "ready")
        self.assertEqual(self.result(run_id), ("ready", ""))

    def test_failure_stays_at_the_failing_step(self):
        run_id = self.build("exit 3\n")
        self.assert_failed(run_id, "构建安装包失败（exit 3）")
        with db.connect() as conn:
            step = conn.execute(
                "SELECT step FROM build_runs WHERE run_id=?", (run_id,)
            ).fetchone()["step"]
        self.assertEqual(step, "compile")


class InstallRetryTest(AndroidCase):
    def test_install_retries_twice_then_build_succeeds(self):
        self.write_script(self.recipe_script())
        self.register_recipe()
        self.scripted_install([7, 7, 0])
        run_id = self.queue_and_run()
        self.assertEqual(self.install_calls, [1, 2, 3])
        self.assertEqual(self.result(run_id), ("ready", ""))
        self.assertEqual(self.entry()["status"], "ready")
        log = android.log_path(run_id).read_text()
        self.assertIn("依赖安装重试 2/3", log)
        self.assertIn("依赖安装重试 3/3", log)

    def test_install_gives_up_after_three_failures(self):
        self.write_script(self.recipe_script())
        self.register_recipe()
        self.scripted_install([7, 7, 7])
        run_id = self.queue_and_run()
        self.assertEqual(self.install_calls, [1, 2, 3])
        self.assertEqual(self.result(run_id), ("failed", "依赖安装失败（exit 7）"))
        self.assert_failed(run_id, "依赖安装失败（exit 7）")
        log = android.log_path(run_id).read_text()
        self.assertIn("依赖安装重试 2/3", log)
        self.assertIn("依赖安装重试 3/3", log)
        self.assertNotIn("依赖安装重试 4/3", log)

    def test_install_timeout_on_retry_is_not_retried(self):
        self.write_script(self.recipe_script())
        self.register_recipe()
        self.scripted_install([7, "timeout", 0])
        run_id = self.queue_and_run()
        self.assertEqual(self.install_calls, [1, 2])
        result = self.result(run_id)
        self.assertEqual(result[0], "failed")
        self.assertIn("超时", result[1])
        self.assertEqual(self.entry()["status"], "failed")
        self.assertEqual(self.files(), [])
        self.assertFalse(android.run_dir(PID, run_id).exists())
        log = android.log_path(run_id).read_text()
        self.assertIn("依赖安装重试 2/3", log)
        self.assertNotIn("依赖安装重试 3/3", log)


class StopAndReplaceTest(AndroidCase):
    def test_stop_during_build_cancels_and_cleans_up(self):
        self.write_script("sleep 30\necho done\n")
        self.register_recipe()
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        results = []

        def executor():
            results.append(android.run())

        with patch.object(android.signal, "signal"):
            thread = threading.Thread(target=executor)
            thread.start()
            try:
                deadline = time.monotonic() + 30
                child = 0
                while time.monotonic() < deadline:
                    state = android._guard.state()
                    if state.get("run") == run_id and state.get("child"):
                        child = state["child"]
                        break
                    time.sleep(0.1)
                self.assertTrue(child, "构建步骤未启动")
                self.assertTrue(shared.pid_exists(child))
                with (
                    patch.object(android, "executor_running", return_value=True),
                    patch.object(android._guard, "notify"),
                ):
                    stopped = self.act(
                        "stop_preview",
                        platform="android",
                        expected_run_id=run_id,
                        check=200,
                    )
                self.assertEqual(stopped.json()["status"], "modified")
            finally:
                thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
        self.assertEqual(results, [0])
        self.assertEqual(self.result(run_id), ("stopped", ""))
        self.assertFalse(android.run_dir(PID, run_id).exists())
        self.assertEqual(self.files(), [])
        self.assertFalse(shared.pid_exists(child))

    def test_new_build_replaces_ready_package_and_deletes_old_file(self):
        old = self.build(self.recipe_script())
        old_path = android.apk_path(old)
        self.assertTrue(old_path.exists())
        self.assertEqual(self.entry()["status"], "ready")
        self.act("start_preview", platform="android", expected_run_id=old, check=200)
        new = self.queued_build()
        self.assertGreater(new, old)
        self.assertEqual(self.entry()["status"], "queued")
        self.assertEqual(self.result(old)[0], "stopped")
        self.assertFalse(old_path.exists())
        with db.connect() as conn:
            removed = conn.execute(
                "SELECT removed_at FROM apks WHERE run_id=?", (old,)
            ).fetchone()
        self.assertTrue(removed and removed["removed_at"])

    def test_stop_run_removes_package_and_returns_file(self):
        run_id = self.build(self.recipe_script())
        path = android.apk_path(run_id)
        self.assertTrue(path.exists())
        with db.connect(write=True) as conn:
            files = android.stop_run(conn, PID, self.number, run_id, "已停止", "管理员")
        self.assertEqual(files, [path])
        with db.connect() as conn:
            result = conn.execute(
                "SELECT result FROM runs WHERE id=?", (run_id,)
            ).fetchone()[0]
            removed = conn.execute(
                "SELECT removed_at FROM apks WHERE run_id=?", (run_id,)
            ).fetchone()["removed_at"]
        self.assertEqual(result, "stopped")
        self.assertTrue(removed)
        self.assertTrue(
            any(
                f"Android 预览 #{run_id}" in text and "已停止" in text
                for text in self.events()
            )
        )
        self.assertTrue(path.exists())
        android.discard(files)
        self.assertFalse(path.exists())

    def test_close_removes_built_package(self):
        run_id = self.build(self.recipe_script())
        path = android.apk_path(run_id)
        self.assertTrue(path.exists())
        closed = self.act(
            "close", client=self.member, expected_run_id=run_id, check=200
        ).json()
        self.assertEqual(
            (closed["status"], closed["test_version"]),
            ("closed", f"Android 预览 #{run_id}"),
        )
        self.assertFalse(path.exists())
        with db.connect() as conn:
            removed = conn.execute(
                "SELECT removed_at FROM apks WHERE run_id=?", (run_id,)
            ).fetchone()["removed_at"]
        self.assertTrue(removed)
        self.assertTrue(
            any(
                f"Android 预览 #{run_id}" in text and "已关闭" in text
                for text in self.events()
            )
        )

    def test_reopen_removes_built_package(self):
        run_id = self.build(self.recipe_script())
        path = android.apk_path(run_id)
        self.assertTrue(path.exists())
        reopened = self.act(
            "reopen", client=self.member, expected_run_id=run_id, check=200
        ).json()
        self.assertEqual(
            (reopened["status"], reopened["test_version"]), ("pending", "")
        )
        self.assertFalse(path.exists())
        with db.connect() as conn:
            removed = conn.execute(
                "SELECT removed_at FROM apks WHERE run_id=?", (run_id,)
            ).fetchone()["removed_at"]
        self.assertTrue(removed)
        self.assertTrue(
            any(
                f"Android 预览 #{run_id}" in text and "已打回" in text
                for text in self.events()
            )
        )


class TimeoutTest(AndroidCase):
    def test_run_timeout_fails_with_deadline_reason(self):
        self.write_script(self.recipe_script())
        self.register_recipe()
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        with (
            patch.object(android, "RUN_SECONDS", 0),
            patch.object(android.signal, "signal"),
        ):
            self.assertEqual(android.run(), 0)
        self.assertEqual(self.result(run_id)[0], "failed")
        self.assertIn("时限", self.result(run_id)[1])
        self.assertEqual(self.entry()["status"], "failed")
        self.assertEqual(self.files(), [])
        self.assertFalse(android.run_dir(PID, run_id).exists())


class RecoveryTest(AndroidCase):
    def test_tick_recovers_interrupted_build_as_failed(self):
        run_id = self.seed("android", "building", step="install")
        run = android.run_dir(PID, run_id)
        run.mkdir(parents=True)
        (run / shared.MARKER).touch()
        (run / "source").mkdir()
        (run / "source/left.txt").write_text("left")
        with patch.object(android, "wake") as wake:
            self.assertTrue(REAL_TICK())
        wake.assert_called_once()
        self.assertEqual(self.result(run_id)[0], "failed")
        self.assertIn("执行器中断", self.result(run_id)[1])
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        self.assertTrue(
            any(
                f"Android 构建 #{run_id}" in text and "执行器中断" in text
                for text in self.events()
            )
        )
        self.assertFalse(run.exists())

    def test_janitor_cleans_inactive_runs_and_respects_markers(self):
        failed = self.seed("android", "failed", step="compile")
        ready = self.seed("android", "ready", step="ready")
        failed_dir = android.run_dir(PID, failed)
        failed_dir.mkdir(parents=True)
        (failed_dir / shared.MARKER).touch()
        (failed_dir / "source").mkdir()
        (failed_dir / "source/left.txt").write_text("left")
        ready_dir = android.run_dir(PID, ready)
        ready_dir.mkdir(parents=True)
        (ready_dir / shared.MARKER).touch()
        for name in ("source", "home", "tmp"):
            (ready_dir / name).mkdir()
            (ready_dir / name / "temp.txt").write_text("temp")
        (ready_dir / "keep.txt").write_text("keep")
        stranger = android.run_dir(PID, 424242)
        stranger.mkdir(parents=True)
        (stranger / "keep.txt").write_text("keep")
        android.janitor({})
        self.assertFalse(failed_dir.exists())
        self.assertEqual(
            sorted(path.name for path in ready_dir.iterdir()),
            [shared.MARKER, "keep.txt"],
        )
        self.assertTrue(stranger.exists())
        log = db.home() / "logs/android/janitor.log"
        self.assertIn("缺少受管标记", log.read_text())


class LockAndWakeTest(AndroidCase):
    def test_lock_held_makes_run_exit_immediately(self):
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        with android._guard.held() as held:
            self.assertTrue(held)
            started = time.monotonic()
            self.assertEqual(android.run(), 0)
            self.assertLess(time.monotonic() - started, 5)
            self.assertFalse(REAL_TICK())
            self.assertEqual(self.result(run_id), ("queued", ""))

    def test_wake_spawns_detached_android_worker(self):
        with patch.object(android.subprocess, "Popen") as popen:
            sentinel = object()
            popen.return_value = sentinel
            self.assertIs(REAL_WAKE(), sentinel)
            args, kwargs = popen.call_args
            self.assertEqual(
                args[0], [sys.executable, "-P", "-m", "bugpilot", "android-worker"]
            )
            self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
            self.assertEqual(
                kwargs["stdout"].name, str(android.log_path(0).parent / "worker.log")
            )
            self.assertTrue(kwargs["start_new_session"])
            with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "copy"}):
                self.assertIsNone(REAL_WAKE())
            self.assertEqual(popen.call_count, 1)

    def test_work_true_while_build_is_active(self):
        self.assertFalse(android._work())
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        self.assertTrue(android._work())
        self.assertEqual(android._next(), run_id)
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='building' WHERE id=?", (run_id,))
        self.assertTrue(android._work())
        self.assertIsNone(android._next())
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='uploading' WHERE id=?", (run_id,))
        self.assertTrue(android._work())
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (run_id,))
        self.assertFalse(android._work())

    def test_stop_notifies_running_executor_or_drops_directory(self):
        run_id = self.seed("android", "failed", step="compile")
        run = android.run_dir(PID, run_id)
        run.mkdir(parents=True)
        (run / shared.MARKER).touch()
        (run / "left.txt").write_text("left")
        with (
            patch.object(android, "executor_running", return_value=True),
            patch.object(android._guard, "notify") as notify_run,
        ):
            android.stop(run_id)
        notify_run.assert_called_once_with(run_id)
        self.assertTrue(run.exists())
        with patch.object(android, "executor_running", return_value=False):
            android.stop(run_id)
        self.assertFalse(run.exists())

    def test_guard_lock_record_and_signaling(self):
        guard = shared.Guard(lambda: self.root / "guard", "android-worker")
        with guard.held(run_id=7) as held:
            self.assertTrue(held)
            self.assertEqual(held.previous, {})
            state = guard.state()
            self.assertEqual(
                (state["pid"], state["run"], state["child"]),
                (os.getpid(), 7, 0),
            )
            self.assertTrue(state["start"])
            with guard.held() as second:
                self.assertFalse(second)
            guard.update(8, 4321)
            self.assertEqual((guard.state()["run"], guard.state()["child"]), (8, 4321))
            with patch.object(
                shared,
                "command_line",
                return_value=f"{os.getpid()} python -m bugpilot android-worker",
            ):
                self.assertTrue(guard.running())
                self.assertTrue(guard.running(8))
                self.assertFalse(guard.running(7))

                def signaled(calls):
                    return [
                        (item.args[0], item.args[1])
                        for item in calls
                        if item.args[1] == signal.SIGUSR1
                    ]

                with patch.object(shared.os, "kill") as kill:
                    guard.notify(8)
                    self.assertEqual(
                        signaled(kill.call_args_list),
                        [(os.getpid(), signal.SIGUSR1)],
                    )
                    kill.reset_mock()
                    guard.notify(7)
                    self.assertEqual(signaled(kill.call_args_list), [])
            with patch.object(
                shared,
                "command_line",
                return_value=f"{os.getpid()} python -m bugpilot wechat-worker",
            ):
                self.assertFalse(guard.running(8))
            with patch.object(shared, "process_identity", return_value="other-start"):
                self.assertFalse(guard.running(8))
        with guard.held() as again:
            self.assertTrue(again)
            self.assertEqual(
                (again.previous["run"], again.previous["child"]), (8, 4321)
            )
        shared.json_write(
            guard.root() / "lock",
            {"pid": 999999, "start": "gone", "run": 1, "child": 0},
        )
        guard.update(9, 99)
        self.assertEqual(guard.state()["run"], 1)
        self.assertFalse(guard.running(1))
        with patch.object(shared.os, "kill") as kill:
            guard.notify(1)
            self.assertEqual(
                [
                    item
                    for item in kill.call_args_list
                    if item.args[1] == signal.SIGUSR1
                ],
                [],
            )


class SandboxRuleTest(AndroidCase):
    def test_sandbox_network_rules_for_local_https_and_none(self):
        probe = self.root / "sandbox-probe"
        probe.mkdir()

        def profile(network):
            return shared.sandbox_profile(
                deny=[], read=[probe], write=[probe], network=network
            )

        local = profile("local")
        for rule in (
            '(allow network-outbound (remote ip "*:443"))',
            '(allow network-outbound (remote ip "*:53"))',
            '(allow network-outbound (remote ip "localhost:*"))',
            '(allow network-bind (local ip "localhost:*"))',
            '(allow network-inbound (local ip "localhost:*"))',
        ):
            self.assertIn(rule, local)
        self.assertNotIn('(deny network-outbound (remote ip "localhost:*"))', local)
        https = profile("https")
        self.assertIn('(allow network-outbound (remote ip "*:443"))', https)
        self.assertIn('(allow network-outbound (remote ip "*:53"))', https)
        self.assertIn('(deny network-outbound (remote ip "localhost:*"))', https)
        self.assertNotIn('(allow network-outbound (remote ip "localhost:*"))', https)
        self.assertNotIn("(allow network-bind", https)
        self.assertNotIn("(allow network-inbound", https)
        none = profile("none")
        self.assertIn("(deny network*)", none)
        self.assertNotIn("allow network", none)
        with patch.object(shared.isolation, "SANDBOX", "/nonexistent/sandbox-exec"):
            with self.assertRaises(shared.isolation.IsolationError):
                profile("none")


class CliTest(AndroidCase):
    def test_cli_registers_shows_and_updates_build_recipe(self):
        with db.connect() as conn:
            before = conn.execute(
                "SELECT enabled, auto_build, package_name, cert_sha256 "
                "FROM build_configs WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(tuple(before), (1, 0, PACKAGE, CERT))
        out = self.android_cli(
            "set",
            "--project",
            PID,
            "--build-command",
            "node scripts/build.mjs",
            "--apk",
            "dist/**/*.apk",
        )
        self.assertIn("已登记构建命令", out)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM build_configs WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(json.loads(row["command"]), ["node", "scripts/build.mjs"])
        self.assertEqual(row["restore"], "[]")
        self.assertEqual(json.loads(row["apk"]), ["dist/**/*.apk"])
        self.assertEqual(
            (
                row["package_name"],
                row["cert_sha256"],
                row["enabled"],
                row["auto_build"],
            ),
            (PACKAGE, CERT, 1, 0),
        )
        shown = self.android_cli("show", "--project", PID)
        self.assertIn("构建命令：node scripts/build.mjs", shown)
        self.assertIn("挂回路径：无", shown)
        self.assertIn("产物规则：dist/**/*.apk", shown)
        self.assertIn("build-tools 9.9.9", shown)
        self.assertIn("就绪", shown)
        # 只给产物规则时其他配方项与身份、开关保持原样。
        self.android_cli("set", "--project", PID, "--apk", "dist/*.apk")
        with db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM build_configs WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(json.loads(row["command"]), ["node", "scripts/build.mjs"])
        self.assertEqual(row["restore"], "[]")
        self.assertEqual(json.loads(row["apk"]), ["dist/*.apk"])
        self.assertEqual(
            (
                row["package_name"],
                row["cert_sha256"],
                row["enabled"],
                row["auto_build"],
            ),
            (PACKAGE, CERT, 1, 0),
        )
        cleared = self.android_cli("set", "--project", PID, "--clear-build")
        self.assertIn("未登记构建命令", cleared)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM build_configs WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(row["command"], "")
        self.assertEqual(row["restore"], "[]")
        self.assertEqual(row["apk"], "[]")
        self.assertEqual(android.recipe(row), ([], [], []))
        self.assertEqual(
            (
                row["package_name"],
                row["cert_sha256"],
                row["enabled"],
                row["auto_build"],
            ),
            (PACKAGE, CERT, 1, 0),
        )
        shown = self.android_cli("show", "--project", PID)
        self.assertIn("构建配方：未登记", shown)

    def test_cli_registers_ignored_restore_path_and_shows_it(self):
        (self.repo / ".gitignore").write_text("local-assets\n")
        (self.repo / "local-assets").mkdir()
        (self.repo / "local-assets/value.txt").write_text("x")
        self.android_cli(
            "set",
            "--project",
            PID,
            "--build-command",
            "node scripts/build.mjs",
            "--restore",
            "local-assets",
            "--apk",
            "dist/**/*.apk",
        )
        with db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM build_configs WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(json.loads(row["restore"]), ["local-assets"])
        shown = self.android_cli("show", "--project", PID)
        self.assertIn("挂回路径：local-assets", shown)
        self.assertIn("build-tools 9.9.9", shown)

    def test_cli_restore_accepts_ignored_directory_and_rejects_tracked_file(self):
        (self.repo / ".gitignore").write_text("local-assets\n")
        (self.repo / "local-assets").mkdir()
        (self.repo / "local-assets/value.txt").write_text("x")
        self.android_cli(
            "set",
            "--project",
            PID,
            "--restore",
            "local-assets",
            "--apk",
            "dist/**/*.apk",
        )
        with db.connect() as conn:
            row = conn.execute(
                "SELECT restore FROM build_configs "
                "WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(json.loads(row["restore"]), ["local-assets"])
        with self.assertRaises(PreviewError) as raised:
            self.android_cli("set", "--project", PID, "--restore", "package.json")
        self.assertIn("没有被 Git 忽略", str(raised.exception))
        with db.connect() as conn:
            row = conn.execute(
                "SELECT restore FROM build_configs "
                "WHERE project_id=? AND platform='android'",
                (PID,),
            ).fetchone()
        self.assertEqual(json.loads(row["restore"]), ["local-assets"])

    def test_cli_rejects_invalid_restore_and_artifact_paths(self):
        (self.repo / ".gitignore").write_text("local-assets\n")
        (self.repo / "local-assets").mkdir()
        (self.repo / "local-assets/value.txt").write_text("x")
        self.android_cli(
            "set",
            "--project",
            PID,
            "--build-command",
            "node scripts/build.mjs",
            "--restore",
            "local-assets",
            "--apk",
            "dist/*.apk",
        )
        for args, column, message in (
            (
                ("--restore", "package.json"),
                "restore",
                "没有被 Git 忽略",
            ),
            (
                ("--restore", "../outside"),
                "restore",
                "挂回路径须是仓库内的相对路径",
            ),
            (
                ("--restore", str(self.root / "outside")),
                "restore",
                "挂回路径须是仓库内的相对路径",
            ),
            (
                ("--apk", "../dist/*.apk"),
                "apk",
                "产物规则须是仓库内的相对路径",
            ),
            (
                ("--apk", "/tmp/*.apk"),
                "apk",
                "产物规则须是仓库内的相对路径",
            ),
        ):
            with self.subTest(args=args):
                with self.assertRaises(PreviewError) as raised:
                    self.android_cli("set", "--project", PID, *args)
                self.assertIn(message, str(raised.exception))
                with db.connect() as conn:
                    row = conn.execute(
                        "SELECT restore, apk FROM build_configs "
                        "WHERE project_id=? AND platform='android'",
                        (PID,),
                    ).fetchone()
                if column == "restore":
                    self.assertEqual(json.loads(row["restore"]), ["local-assets"])
                else:
                    self.assertEqual(json.loads(row["apk"]), ["dist/*.apk"])

    def test_cli_remove_deletes_registration(self):
        out = self.android_cli("remove", "--project", PID)
        self.assertIn("Android 预览登记已删除", out)
        with db.connect() as conn:
            self.assertIsNone(android.config(conn, PID))
        self.assertIn("尚未登记", self.android_cli("show", "--project", PID))


class InstallerTest(AndroidCase):
    def test_install_helpers_detect_and_stop_android_builds(self):
        root = self.root / "data"
        legacy = self.root / "legacy"
        legacy.mkdir()
        self.assertEqual(install.android_busy(legacy), [])
        sqlite3.connect(legacy / "bugpilot.sqlite3").close()
        self.assertEqual(install.android_busy(legacy), [])
        self.assertEqual(install.android_busy(root), [])
        self.act("start_preview", platform="android", check=200)
        queued = self.queued_build()
        self.assertEqual(install.android_busy(root), [queued])
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='building' WHERE id=?", (queued,))
        self.assertEqual(install.android_busy(root), [queued])
        install.stop_android(root)
        self.assertEqual(self.result(queued), ("stopped", "服务停止，本轮未完成"))
        with db.connect() as conn:
            finished = conn.execute(
                "SELECT finished_at FROM runs WHERE id=?", (queued,)
            ).fetchone()["finished_at"]
        self.assertTrue(finished)
        self.assertEqual(install.android_busy(root), [])
        ready = self.seed("android", "ready", step="ready")
        install.stop_android(root)
        self.assertEqual(self.result(ready), ("ready", ""))

    def test_stop_android_waits_for_executor_lock(self):
        root = self.root / "data"
        with android._guard.held() as held:
            self.assertTrue(held)
            with patch.object(install, "WECHAT_STOP_SECONDS", 0.2):
                with self.assertRaises(install.InstallError) as raised:
                    install.stop_android(root)
            self.assertIn("Android build task is still running", str(raised.exception))
        install.stop_android(root)


class WorkerHookTest(AndroidCase):
    def test_enqueue_auto_queues_and_retires_uploads(self):
        with db.connect(write=True) as conn:
            self.assertIsNone(android.enqueue_auto(conn, PID, self.number))
        _, uploaded = self.released(apk(label="旧上传包"))
        upload_path = android.apk_path(uploaded)
        self.assertTrue(upload_path.exists())
        self.repair("second fix", round_no=2)
        enabled = self.client.patch(
            f"/api/projects/{PID}", json={"android_auto_build": True}
        )
        self.assertEqual(enabled.status_code, 200, enabled.text)
        retire = []
        with db.connect(write=True) as conn:
            run_id = android.enqueue_auto(conn, PID, self.number, retire=retire)
        self.assertIsNotNone(run_id)
        self.assertEqual(retire, [upload_path])
        with db.connect() as conn:
            row = conn.execute(
                "SELECT r.result, r.branch, r.commits, b.origin "
                "FROM runs r JOIN build_runs b ON b.run_id=r.id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            removed = conn.execute(
                "SELECT removed_at FROM apks WHERE run_id=?", (uploaded,)
            ).fetchone()
        self.assertEqual(
            (row["result"], row["branch"], row["origin"]),
            ("queued", "bugpilot/bug-P0001-2", "auto"),
        )
        self.assertEqual(json.loads(row["commits"]), [f"{self.repo.name}: {self.fix}"])
        self.assertTrue(removed and removed["removed_at"])
        self.assertTrue(upload_path.exists())
        android.discard(retire)
        self.assertFalse(upload_path.exists())

    def test_worker_finish_enqueues_auto_build_and_retires_upload(self):
        _, uploaded = self.released(apk(label="旧上传包"))
        upload_path = android.apk_path(uploaded)
        self.repair("second fix", round_no=2)
        with db.connect() as conn:
            job = conn.execute(
                "SELECT id FROM runs WHERE project_id=? AND number=? "
                "AND result='modified' ORDER BY id DESC LIMIT 1",
                (PID, self.number),
            ).fetchone()["id"]
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET result='running', stage='commit' WHERE id=?", (job,)
            )
            conn.execute(
                "UPDATE bugs SET status='fixing' WHERE project_id=? AND number=?",
                (PID, self.number),
            )
            conn.execute(
                "UPDATE build_configs SET auto_build=1 WHERE project_id=?", (PID,)
            )
        entry = f"{self.repo.name}: {self.fix}"
        outcome = worker.Outcome(
            result="modified",
            summary="已修复",
            commits=[entry],
            tests=["单测通过"],
        )
        with patch.object(android, "wake") as wake:
            returned = worker.finish(job, outcome)
        self.assertIsNone(returned)
        wake.assert_called_once()
        with db.connect() as conn:
            build = conn.execute(
                "SELECT r.id, r.result, r.branch, r.commits, b.origin "
                "FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE r.project_id=? AND r.number=? AND b.platform='android' "
                "ORDER BY r.id DESC LIMIT 1",
                (PID, self.number),
            ).fetchone()
            removed = conn.execute(
                "SELECT removed_at FROM apks WHERE run_id=?", (uploaded,)
            ).fetchone()
        self.assertEqual(
            (build["result"], build["branch"], build["origin"]),
            ("queued", "bugpilot/bug-P0001-2", "auto"),
        )
        self.assertEqual(json.loads(build["commits"]), [entry])
        self.assertTrue(removed and removed["removed_at"])
        self.assertFalse(upload_path.exists())


class ProjectReadyTest(AndroidCase):
    def test_android_project_build_ready_reflects_registered_command(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET command='' WHERE project_id=?", (PID,)
            )
        response = self.client.get(f"/api/projects/{PID}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["android"]["build_ready"])
        self.assertIsNone(self.member.get(f"/api/projects/{PID}").json()["android"])
        self.android_cli(
            "set", "--project", PID, "--build-command", "node scripts/build.mjs"
        )
        response = self.client.get(f"/api/projects/{PID}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["android"]["build_ready"])


class ToolLabelTest(AndroidCase):
    def test_apk_verification_finds_mise_jdk_without_java_home_or_shims(self):
        java = self.root / ".local/share/mise/installs/java/temurin-17.0.12/bin/java"
        java.parent.mkdir(parents=True)
        java.touch(mode=0o755)
        (java.parents[1] / "release").write_text('JAVA_VERSION="17.0.12"\n')
        with (
            patch.dict(os.environ, {"HOME": str(self.root), "PATH": ""}, clear=True),
            patch.object(
                android, "_valid_java", side_effect=lambda p: p if p == java else None
            ),
        ):
            self.assertEqual(android._find_java(), java)

    def test_ready_line_names_the_sdkman_java_version(self):
        # SDKMAN 的布局：candidates/java/<版本>/<JDK>/Contents/Home/bin/java
        java = (
            self.root
            / "sdkman"
            / "17.0.18-zulu"
            / "zulu-17.jdk"
            / "Contents"
            / "Home"
            / "bin"
            / "java"
        )
        with patch.object(android, "tools", return_value=(self.aapt2, self.jar, java)):
            self.assertIn(
                "build-tools 9.9.9 · Java 17.0.18-zulu · 就绪", android.doctor()[0]
            )
            self.assertIn(
                "Java 17.0.18-zulu", self.android_cli("show", "--project", PID)
            )

    def test_tools_discovers_java_from_java_home_and_prefers_stable_build_tools(self):
        fake_sdk = self.root / "portable-sdk"
        for ver in ("35.0.0-rc1", "35.0.0"):
            folder = fake_sdk / "build-tools" / ver
            (folder / "lib").mkdir(parents=True)
            (folder / "aapt2").write_text("")
            (folder / "lib" / "apksigner.jar").write_text("")
        fake_jdk = self.root / "portable-jdk"
        (fake_jdk / "bin").mkdir(parents=True)
        (fake_jdk / "bin" / "java").write_text("")
        with patch.dict(
            os.environ,
            {"ANDROID_HOME": str(fake_sdk), "JAVA_HOME": str(fake_jdk)},
            clear=False,
        ):
            aapt2, signer, java = REAL_TOOLS()
        self.assertEqual(aapt2.parent.name, "35.0.0")
        self.assertEqual(
            signer,
            fake_sdk.resolve() / "build-tools" / "35.0.0" / "lib" / "apksigner.jar",
        )
        self.assertEqual(java, (fake_jdk / "bin" / "java").resolve())

    def test_gradle_control_blocks_scripts_wrapper_buildsrc_native_and_vite(self):
        for rel in (
            "scripts/build.mjs",
            "gradlew",
            "gradle/wrapper/gradle-wrapper.jar",
            "buildSrc/src/main/kotlin/Plugin.kt",
            "app/signing.gradle",
            "native/android/Foo.java",
            "vite.config.ts",
        ):
            self.assertIsNotNone(android.GRADLE_CONTROL.search(rel), rel)
        self.assertIsNone(android.GRADLE_CONTROL.search("src/pages/index.vue"))

    def test_certificate_regex_matches_v3_rotation_and_uppercase(self):
        digest = "AB" * 32
        sample = f"Signer (minSdkVersion=28) certificate SHA-256 digest: {digest}\n"
        self.assertEqual(
            [d.lower() for d in android._CERTIFICATE.findall(sample)],
            [digest.lower()],
        )

    def test_watch_filter_skips_unrelated_auto_build_and_allows_clear_watch(self):
        out = self.android_cli(
            "set",
            "--project",
            PID,
            "--watch",
            "apps/client",
            "--watch",
            "native/android",
        )
        self.assertIn("监听路径：apps/client、native/android", out)
        doctor_text = "\n".join(android.doctor())
        self.assertIn(f"{PID} ", doctor_text)
        self.assertIn("监听 apps/client、native/android", doctor_text)
        proj = self.client.get(f"/api/projects/{PID}").json()["android"]
        self.assertEqual(proj["watch"], ["apps/client", "native/android"])
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET auto_build=1 WHERE project_id=?", (PID,)
            )
            # self.fix 只改动仓库根的业务文件，未命中 apps/client 或 native/android -> 跳过自动构建
            skipped = android.enqueue_auto(conn, PID, self.number)
            events = [
                r["text"]
                for r in conn.execute(
                    "SELECT text FROM events WHERE project_id=? AND number=?",
                    (PID, self.number),
                )
            ]
        self.assertIsNone(skipped)
        self.assertTrue(any("已跳过 Android 自动构建" in text for text in events))

        # 清除监听路径后恢复自动触发
        cleared = self.android_cli("set", "--project", PID, "--clear-watch")
        self.assertNotIn("监听路径：", cleared)
        self.assertEqual(
            self.client.get(f"/api/projects/{PID}").json()["android"]["watch"], []
        )
        with db.connect(write=True) as conn:
            queued = android.enqueue_auto(conn, PID, self.number)
        self.assertIsNotNone(queued)

    def test_flutter_pubspec_lock_and_control_plane_and_jdk_selection(self):
        sample = self.root / "flutter-sample"
        sample.mkdir()
        with self.assertRaisesRegex(PreviewError, "缺少有效的 pubspec.yaml"):
            shared.check_pubspec_lock(sample)
        (sample / "pubspec.yaml").write_text("name: sample\n")
        with self.assertRaisesRegex(PreviewError, "缺少 pubspec.lock"):
            shared.check_pubspec_lock(sample)

        valid_lock = (
            "packages:\n"
            "  flutter:\n"
            "    dependency: 'direct main'\n"
            "    description: flutter\n"
            "    source: sdk\n"
            "    version: '0.0.0'\n"
            "  path:\n"
            "    dependency: transitive\n"
            "    description:\n"
            "      name: path\n"
            "      sha256: '" + "a" * 64 + "'\n"
            "      url: 'https://pub.dev'\n"
            "    source: hosted\n"
            "    version: '1.9.1'\n"
            "sdks:\n"
            "  dart: '>=3.8.0 <4.0.0'\n"
        )
        (sample / "pubspec.lock").write_text(valid_lock)
        shared.check_pubspec_lock(sample)

        for bad, reason in (
            (
                valid_lock.replace("source: hosted", "source: git"),
                "不支持 git 类型依赖",
            ),
            (
                valid_lock.replace("https://pub.dev", "https://evil.example.com"),
                "不来自受支持的公共 HTTPS Pub 包源",
            ),
            (
                valid_lock.replace("      sha256: '" + "a" * 64 + "'\n", ""),
                "缺少有效的 SHA-256",
            ),
            (
                valid_lock.replace("a" * 64, "short"),
                "缺少有效的 SHA-256",
            ),
        ):
            (sample / "pubspec.lock").write_text(bad)
            with self.assertRaisesRegex(PreviewError, reason):
                shared.check_pubspec_lock(sample)

        # Flutter 控制面改动（pubspec.yaml / .fvmrc）与 Gradle 一样拒绝构建
        (self.work / ".fvmrc").write_text('{"flutter": "3.41.7"}\n')
        self.commit_work([".fvmrc"])
        blocked = self.queue_and_run()
        self.assert_failed(blocked, ".fvmrc")

        # Gradle 工程声明 VERSION_17 时优先选 JDK 17
        (sample / "android/app").mkdir(parents=True)
        (sample / "android/app/build.gradle.kts").write_text(
            "compileOptions { sourceCompatibility = JavaVersion.VERSION_17 }\n"
        )
        jdk17 = self.root / "jdk17/bin/java"
        jdk21 = self.root / "jdk21/bin/java"
        for exe in (jdk17, jdk21):
            exe.parent.mkdir(parents=True)
            exe.write_text("#!/bin/sh\n")
            exe.chmod(0o755)
        with patch(
            "bugpilot.detect.installed_sdkman",
            return_value=[
                ((21, 0, 5), jdk21, jdk21.parents[1]),
                ((17, 0, 18), jdk17, jdk17.parents[1]),
            ],
        ):
            chosen = android._select_jdk(sample, jdk21.resolve())
        self.assertEqual(chosen, jdk17.parents[1].resolve())

    def test_cert_sha256_enable_flags_and_debug_keystore_discovery_and_staging(self):
        # 1. --cert-sha256 + --enable + --auto-build 一次完成登记与启用
        hex_digest = "ab" * 32
        out = self.android_cli(
            "set",
            "--project",
            PID,
            "--package",
            "com.acme.oneclick",
            "--cert-sha256",
            hex_digest.upper(),
            "--build-command",
            "sh build.sh",
            "--apk",
            "out/*.apk",
            "--enable",
            "--auto-build",
        )
        self.assertIn("已开启 Android 预览与自动构建", out)
        proj = self.client.get(f"/api/projects/{PID}").json()["android"]
        self.assertTrue(proj["enabled"])
        self.assertTrue(proj["auto_build"])
        self.assertEqual(proj["package_name"], "com.acme.oneclick")

        # 2. key.properties 解析、密钥库指纹提取与 debug.keystore 按指纹单文件置入
        sample_repo = self.root / "ks-repo"
        (sample_repo / "android/app").mkdir(parents=True)
        fake_ks = sample_repo / "android/upload.jks"
        fake_ks.write_bytes(b"FAKE_JKS_DATA")
        (sample_repo / "android/key.properties").write_text(
            "storePassword=secret-pw\nkeyPassword=secret-pw\nkeyAlias=upload\nstoreFile=upload.jks\n",
            encoding="utf-8",
        )
        parsed_public = android.parse_key_properties(sample_repo, include_secret=False)
        self.assertIsNotNone(parsed_public)
        self.assertEqual(parsed_public["prop_rel"], "android/key.properties")
        self.assertEqual(parsed_public["keystore_rel"], "android/upload.jks")
        self.assertNotIn("store_password", parsed_public)

        debug_ks = self.root / "fake-home/.android/debug.keystore"
        debug_ks.parent.mkdir(parents=True)
        debug_ks.write_bytes(b"DEBUG_KEYSTORE_BYTES")
        ks_digest = "11" * 32
        dbg_digest = "22" * 32

        def fake_ks_fp(path, storepass: str, alias: str = ""):
            if path.resolve() == fake_ks.resolve() and storepass == "secret-pw":
                return ks_digest, "CN=Release"
            if path.resolve() == debug_ks.resolve() and storepass == "android":
                return dbg_digest, "CN=Android Debug"
            raise PreviewError("口令不符")

        with (
            patch.dict(os.environ, {"BUGPILOT_ANDROID_DEBUG_KEYSTORE": str(debug_ks)}),
            patch.object(android, "keystore_fingerprint", side_effect=fake_ks_fp),
            patch.object(android, "tools", side_effect=PreviewError("no sdk")),
        ):
            cands = android.discover_signing_candidates(
                sample_repo, include_host_debug=True
            )
            self.assertEqual(
                [c["cert_sha256"] for c in cands if c.get("kind") == "ready"],
                [ks_digest, dbg_digest],
            )
            run_home = self.root / "sandbox-home"
            run_home.mkdir()
            log_buf = io.BytesIO()
            # 登记指纹不等于 debug.keystore 指纹时绝不复制
            android._stage_debug_keystore_if_matched(run_home, ks_digest, log_buf)
            self.assertFalse((run_home / ".android/debug.keystore").exists())
            # 登记指纹等于 debug.keystore 指纹时单文件置入 0600 副本
            android._stage_debug_keystore_if_matched(run_home, dbg_digest, log_buf)
            staged_dbg = run_home / ".android/debug.keystore"
            self.assertTrue(staged_dbg.is_file())
            self.assertEqual(staged_dbg.read_bytes(), b"DEBUG_KEYSTORE_BYTES")
            self.assertEqual(staged_dbg.stat().st_mode & 0o777, 0o600)

    def test_host_gradle_ro_cache_wrapper_seed_mirror_init_and_daemon_disabled(self):
        # 1. Shared managed Gradle home survives single-project cleanup
        shared_gradle = android.gradle_cache_dir()
        shared_gradle.mkdir(parents=True, exist_ok=True)
        marker = shared_gradle / "keep.txt"
        marker.write_text("shared")
        proj_cache = android.cache_dir(PID)
        proj_cache.mkdir(parents=True, exist_ok=True)
        android.cleanup_project(PID)
        self.assertFalse(proj_cache.exists())
        self.assertTrue(marker.is_file())

        # 2. Host ~/.gradle/caches/modules-2 read-only discovery & symlink rejection
        fake_host_gradle = self.root / "fake-host-gradle"
        ro_modules = fake_host_gradle / "caches" / "modules-2"
        (ro_modules / "files-2.1" / "demo").mkdir(parents=True)
        (ro_modules / "files-2.1" / "demo" / "a.jar").write_bytes(b"jar-bytes")
        host_props = fake_host_gradle / "gradle.properties"
        host_props.write_text("secretToken=top-secret\n")
        (fake_host_gradle / "init.d").mkdir()
        (fake_host_gradle / "init.d" / "private.gradle").write_text("// secret\n")

        resolved_ro = android._host_gradle_ro_cache(fake_host_gradle)
        self.assertEqual(
            resolved_ro,
            ((fake_host_gradle / "caches").resolve(), ro_modules.resolve()),
        )

        # Symlinked modules-2 is refused
        bad_gradle = self.root / "bad-host-gradle"
        (bad_gradle / "caches").mkdir(parents=True)
        os.symlink(ro_modules, bad_gradle / "caches" / "modules-2")
        self.assertIsNone(android._host_gradle_ro_cache(bad_gradle))

        # 3. _build_env sets GRADLE_OPTS=-Dorg.gradle.daemon=false and GRADLE_RO_DEP_CACHE
        env = android._build_env(
            None,
            self.root / "h",
            self.root / "t",
            self.root / "npm",
            self.root / "jdk",
            self.root / "sdk",
            shared_gradle,
            gradle_ro_cache=resolved_ro[0],
        )
        self.assertEqual(env["GRADLE_OPTS"], "-Dorg.gradle.daemon=false")
        self.assertEqual(env["GRADLE_RO_DEP_CACHE"], str(resolved_ro[0]))
        self.assertEqual(env["GRADLE_USER_HOME"], str(shared_gradle))

        # 4. In real Seatbelt sandbox: modules-2 readable, not writable, host gradle.properties blocked
        real_default_deny = shared.default_deny
        run_id = None
        with (
            patch.object(android, "_host_gradle_ro_cache", return_value=resolved_ro),
            patch.object(
                shared,
                "default_deny",
                side_effect=lambda repos=(): [
                    *real_default_deny(repos),
                    fake_host_gradle,
                ],
            ),
        ):
            body = (
                'test "$GRADLE_OPTS" = "-Dorg.gradle.daemon=false"\n'
                f'test "$GRADLE_RO_DEP_CACHE" = "{resolved_ro[0]}"\n'
                f'test "$GRADLE_USER_HOME" = "{shared_gradle}"\n'
                f'test "$(cat "{ro_modules}/files-2.1/demo/a.jar")" = "jar-bytes"\n'
                f'if (echo x > "{ro_modules}/files-2.1/demo/tamper") 2>/dev/null; then exit 51; fi\n'
                f'if cat "{host_props}" >/dev/null 2>&1; then exit 52; fi\n'
                f'if cat "{fake_host_gradle}/init.d/private.gradle" >/dev/null 2>&1; then exit 53; fi\n'
                + self.recipe_script()
            )
            run_id = self.build(body)
        self.assertEqual(self.result(run_id), ("ready", ""), self.result(run_id))
        self.assertIn(
            "已只读挂载本机 Gradle 依赖缓存", android.log_path(run_id).read_text()
        )

        # 5. Wrapper seeding from host ~/.gradle/wrapper/dists
        sample_src = self.root / "wrapper-src"
        (sample_src / "android/gradle/wrapper").mkdir(parents=True)
        (sample_src / "android/gradle/wrapper/gradle-wrapper.properties").write_text(
            "distributionUrl=https\\://services.gradle.org/distributions/gradle-8.14.4-all.zip\n"
        )
        ok_dist = fake_host_gradle / "wrapper/dists/gradle-8.14.4-all/abc123"
        (ok_dist / "gradle-8.14.4/bin").mkdir(parents=True)
        (ok_dist / "gradle-8.14.4-all.zip.ok").write_text("")
        (ok_dist / "gradle-8.14.4/bin/gradle").write_text("#!/bin/sh\n")
        # Incomplete dist without .ok is ignored
        (fake_host_gradle / "wrapper/dists/gradle-8.14.4-all/000incomplete").mkdir(
            parents=True
        )
        target_gradle = self.root / "target-gradle-home"
        target_gradle.mkdir()
        seeded = android._seed_gradle_wrapper_from_host(
            sample_src, target_gradle, host_gradle=fake_host_gradle
        )
        self.assertEqual(seeded, ["gradle-8.14.4-all"])
        self.assertTrue(
            (
                target_gradle
                / "wrapper/dists/gradle-8.14.4-all/abc123/gradle-8.14.4/bin/gradle"
            ).is_file()
        )
        # Re-running is idempotent
        self.assertEqual(
            android._seed_gradle_wrapper_from_host(
                sample_src, target_gradle, host_gradle=fake_host_gradle
            ),
            [],
        )

        # 6. Managed init.d/bugpilot-mirror.gradle: written on demand, cleaned when unnecessary
        init_script = target_gradle / "init.d" / android._GRADLE_MIRROR_INIT
        with patch.object(host, "maven_mirror_recommended", return_value=False):
            self.assertFalse(
                android._sync_gradle_mirror_init(sample_src, target_gradle)
            )
            self.assertFalse(init_script.exists())
        (sample_src / "android/settings.gradle.kts").write_text(
            'repositories { maven("https://maven.aliyun.com/repository/public") }\n'
        )
        with patch.object(host, "maven_mirror_recommended", return_value=False):
            self.assertTrue(android._sync_gradle_mirror_init(sample_src, target_gradle))
            content = init_script.read_text(encoding="utf-8")
            self.assertIn("maven.aliyun.com/repository/public", content)
            self.assertIn("FAIL_ON_PROJECT_REPOS", content)
        (sample_src / "android/settings.gradle.kts").write_text(
            "repositories { mavenCentral() }\n"
        )
        with patch.object(host, "maven_mirror_recommended", return_value=False):
            self.assertFalse(
                android._sync_gradle_mirror_init(sample_src, target_gradle)
            )
            self.assertFalse(init_script.exists())
        with patch.object(host, "maven_mirror_recommended", return_value=True):
            self.assertTrue(android._sync_gradle_mirror_init(sample_src, target_gradle))
            self.assertTrue(init_script.is_file())

    def test_seed_pub_cache_from_host_verifies_sha256_and_skips_credentials(self):
        good_sha = "a" * 64
        bad_sha = "b" * 64
        missing_sha = "c" * 64
        src = self.root / "flutter-seed-src"
        src.mkdir()
        (src / "pubspec.lock").write_text(
            "packages:\n"
            "  good_pkg:\n"
            "    dependency: direct main\n"
            "    description:\n"
            "      name: good_pkg\n"
            f"      sha256: '{good_sha}'\n"
            "      url: 'https://pub.dev'\n"
            "    source: hosted\n"
            "    version: '1.2.3'\n"
            "  tampered_pkg:\n"
            "    dependency: transitive\n"
            "    description:\n"
            "      name: tampered_pkg\n"
            f"      sha256: '{bad_sha}'\n"
            "      url: 'https://pub.dev'\n"
            "    source: hosted\n"
            "    version: '0.1.0'\n"
            "  uncached_pkg:\n"
            "    dependency: transitive\n"
            "    description:\n"
            "      name: uncached_pkg\n"
            f"      sha256: '{missing_sha}'\n"
            "      url: 'https://pub.dev'\n"
            "    source: hosted\n"
            "    version: '2.0.0'\n"
        )
        host_pub = self.root / "host-pub-cache"
        (host_pub / "hosted/pub.dev/good_pkg-1.2.3/lib").mkdir(parents=True)
        (host_pub / "hosted/pub.dev/good_pkg-1.2.3/lib/good.dart").write_text("// ok\n")
        (host_pub / "hosted-hashes/pub.dev").mkdir(parents=True)
        (host_pub / "hosted-hashes/pub.dev/good_pkg-1.2.3.sha256").write_text(good_sha)

        (host_pub / "hosted/pub.dev/tampered_pkg-0.1.0").mkdir(parents=True)
        (host_pub / "hosted-hashes/pub.dev/tampered_pkg-0.1.0.sha256").write_text(
            "f" * 64
        )
        (host_pub / "credentials.json").write_text('{"accessToken":"secret"}\n')

        managed_pub = self.root / "managed-pub-cache"
        managed_pub.mkdir()
        count = shared.seed_pub_cache_from_host(
            src,
            managed_pub,
            pub_url="https://pub.flutter-io.cn",
            host_pub_cache=host_pub,
        )
        self.assertEqual(count, 1)
        self.assertTrue(
            (
                managed_pub / "hosted/pub.flutter-io.cn/good_pkg-1.2.3/lib/good.dart"
            ).is_file()
        )
        self.assertEqual(
            (
                managed_pub / "hosted-hashes/pub.flutter-io.cn/good_pkg-1.2.3.sha256"
            ).read_text(),
            good_sha,
        )
        self.assertFalse(
            (managed_pub / "hosted/pub.flutter-io.cn/tampered_pkg-0.1.0").exists()
        )
        self.assertFalse((managed_pub / "credentials.json").exists())


if __name__ == "__main__":
    unittest.main()
