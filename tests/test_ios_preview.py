"""iOS 安装包隔离自动构建：执行器、控制面拦截、挂回与监听过滤、三端并存、恢复与安装器钩子。

全部使用临时数据根与临时 Git 仓库。构建命令在真实 Seatbelt 沙箱中运行脚本生成 `.ipa` 并接受
断网沙箱校验；不执行真实 xcodebuild、不联网、不消耗模型额度。"""

from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from bugpilot import db, notify
from bugpilot.previews import ios, shared
from scripts import install
from test_apk import OTHER_CERT
from test_ipa import BUNDLE_ID, IpaCase, TEAM_ID, ipa_package
from test_wechat_preview import PID, cli, git


class IosBuildCase(IpaCase):
    """iOS 构建执行器夹具：记录通知并在真实 Seatbelt 沙箱内跑构建脚本。"""

    def setUp(self):
        super().setUp()
        self.notices = []
        self.seen_steps: list[tuple[str, str]] = []
        self.before_step = None
        real_step = ios.Executor._step

        def step(executor, name, argv, cwd, env, profile, log, timeout):
            if self.before_step is not None:
                self.before_step(name)
            return real_step(executor, name, argv, cwd, env, profile, log, timeout)

        self.enterContext(patch.object(ios.Executor, "_step", step))

        def record(conn, event, pid, number, **fields):
            self.notices.append((event, pid, number, fields))
            return 0

        self.enterContext(patch.object(notify, "enqueue", side_effect=record))
        self.enterContext(patch.object(notify, "wake"))

    def ios_cli(self, *args: str) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            code = ios.run_cli(cli.parser().parse_args(["ios", *args]))
        self.assertEqual(code, 0)
        return out.getvalue()

    def set_fix(self, fix: str) -> None:
        self.fix = fix
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE runs SET commits=? WHERE id=("
                "SELECT id FROM runs WHERE project_id=? AND number=? "
                "AND result='modified' ORDER BY id DESC LIMIT 1)",
                (json.dumps([f"{self.repo.name}: {fix}"]), PID, self.number),
            )

    def commit_work(self, files: list[str], message: str = "iOS change") -> str:
        git(self.work, "add", "--", *files)
        git(self.work, "commit", "-qm", message)
        fix = git(self.work, "rev-parse", "HEAD")
        self.set_fix(fix)
        return fix

    def stage_fixture_ipa(self, **kwargs) -> str:
        """Write a fixture IPA payload into `fixture.ipa.b64` and script `build-ipa.sh` to emit it."""
        import base64

        raw = ipa_package(**kwargs)
        encoded = base64.b64encode(raw).decode("ascii")
        (self.work / "fixture.b64").write_text(encoded)
        script = self.work / "build-ipa.sh"
        script.write_text(
            "#!/bin/sh\nset -eu\nmkdir -p build/ios/ipa\n"
            "/usr/bin/base64 -D -i fixture.b64 -o build/ios/ipa/Runner.ipa\n"
        )
        script.chmod(0o755)
        return self.commit_work(["fixture.b64", "build-ipa.sh"])

    def stage_project_fixture_ipa(self, **kwargs) -> str:
        """Commit the same IPA fixture and recipe script to the registered main branch."""
        import base64

        raw = ipa_package(**kwargs)
        encoded = base64.b64encode(raw).decode("ascii")
        (self.repo / "fixture.b64").write_text(encoded)
        script = self.repo / "build-ipa.sh"
        script.write_text(
            "#!/bin/sh\nset -eu\nmkdir -p build/ios/ipa\n"
            "/usr/bin/base64 -D -i fixture.b64 -o build/ios/ipa/Runner.ipa\n"
        )
        script.chmod(0o755)
        git(self.repo, "add", "--", "fixture.b64", "build-ipa.sh")
        git(self.repo, "commit", "-qm", "Project iOS build fixture")
        return git(self.repo, "rev-parse", "HEAD")

    def register_ios_recipe(self, *, command=None, restore=None, globs=None) -> None:
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET command=?, restore=?, apk=? "
                "WHERE project_id=? AND platform='ios'",
                (
                    json.dumps(["sh", "build-ipa.sh"] if command is None else command),
                    json.dumps(restore or []),
                    json.dumps(["build/ios/ipa/*.ipa"] if globs is None else globs),
                    PID,
                ),
            )

    def queued_ios_build(self) -> int:
        with db.connect() as conn:
            return conn.execute(
                "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE r.number=? AND b.platform='ios' ORDER BY r.id DESC LIMIT 1",
                (self.number,),
            ).fetchone()[0]

    def queue_and_run_ios(self) -> int:
        self.act("start_preview", platform="ios", check=200)
        run_id = self.queued_ios_build()
        with patch.object(ios.signal, "signal"):
            self.assertEqual(ios.run(), 0)
        return run_id


class IosProjectBuildTest(IosBuildCase):
    def issue_audit(self):
        with db.connect() as conn:
            return conn.execute(
                "SELECT status,test_version,updated_at,"
                "(SELECT count(*) FROM events WHERE project_id=bugs.project_id "
                "AND number=bugs.number) FROM bugs WHERE project_id=? AND number=?",
                (PID, self.number),
            ).fetchone()

    def test_project_ready_views_and_stop_preserve_android_and_issue(self):
        before = self.issue_audit()
        fix = self.stage_project_fixture_ipa()
        self.register_ios_recipe()
        android_run = self.seed_project("android", "ready", fix=fix, step="ready")
        run_id = self.seed_project("ios", "queued", fix=fix)

        with patch.object(ios.signal, "signal"):
            self.assertEqual(ios.run(), 0)

        self.assertEqual(self.result(run_id), ("ready", ""))
        self.assertEqual(self.result(android_run), ("ready", ""))
        with db.connect() as conn:
            run = conn.execute(
                "SELECT r.number,r.stage,r.branch,r.commits,b.origin,b.step "
                "FROM runs r JOIN build_runs b ON b.run_id=r.id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            project_view = ios.views(conn, PID, None)[0]
            issue_view = ios.views(conn, PID, self.number)[0]
            android_view = next(
                item
                for item in ios.android.views(conn, PID, None)
                if item.platform == "android"
            )
        self.assertEqual(
            (run["number"], run["stage"], run["branch"], run["origin"], run["step"]),
            (None, "build", "main", "manual", "ready"),
        )
        self.assertEqual(json.loads(run["commits"]), [f"{self.repo.name}: {fix}"])
        self.assertEqual(
            (project_view.status, project_view.run_id, project_view.ios.origin),
            ("ready", run_id, "manual"),
        )
        self.assertEqual(project_view.ios.source, "build")
        self.assertEqual(project_view.ios.bundle_id, BUNDLE_ID)
        self.assertEqual(issue_view.status, "idle")
        self.assertIsNone(issue_view.run_id)
        self.assertEqual(android_view.run_id, android_run)
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])
        package = ios.ipa_path(run_id)
        self.assertTrue(package.is_file())
        self.assertFalse(ios.run_dir(PID, run_id).exists())

        with db.connect(write=True) as conn:
            files = ios.stop_run(conn, PID, None, run_id, "已停止", "管理员")
            stopped_view = ios.views(conn, PID, None)[0]
        self.assertEqual(files, [package])
        self.assertEqual(stopped_view.status, "stopped")
        ios.discard(files)
        self.assertFalse(package.exists())
        self.assertEqual(self.result(android_run), ("ready", ""))
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])

    def test_project_source_change_rejects_ready_and_cleans_artifact(self):
        before = self.issue_audit()
        fix = self.stage_project_fixture_ipa()
        self.register_ios_recipe()
        run_id = self.seed_project("ios", "queued", fix=fix)

        def move_baseline(name):
            if name != "编译与导出安装包":
                return
            (self.repo / "moved.txt").write_text("new baseline head\n")
            git(self.repo, "add", "--", "moved.txt")
            git(self.repo, "commit", "-qm", "Move project baseline")

        self.before_step = move_baseline
        with patch.object(ios.signal, "signal"):
            self.assertEqual(ios.run(), 0)

        self.assertEqual(self.result(run_id), ("stopped", ""))
        with db.connect() as conn:
            self.assertEqual(ios.views(conn, PID, None)[0].status, "stopped")
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM ipas WHERE run_id=?", (run_id,)
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.ipa_files(), [])
        self.assertFalse(ios.run_dir(PID, run_id).exists())
        self.assertEqual(self.issue_audit(), before)
        self.assertEqual(self.notices, [])

    def test_project_failure_recovery_and_configuration_revoke_are_silent(self):
        before = self.issue_audit()
        fix = self.stage_project_fixture_ipa()
        self.register_ios_recipe(command=["/bin/sh", "-c", "exit 3"])
        failed = self.seed_project("ios", "queued", fix=fix)
        with patch.object(ios.signal, "signal"):
            self.assertEqual(ios.run(), 0)
        self.assertEqual(self.result(failed)[0], "failed")
        self.assertEqual(self.ipa_files(), [])
        self.assertFalse(ios.run_dir(PID, failed).exists())

        recovered = self.seed_project("ios", "building", fix=fix, step="compile")
        run = ios.run_dir(PID, recovered)
        (run / "source").mkdir(parents=True)
        (run / shared.MARKER).touch()
        (run / "source/left.txt").write_text("left")
        with db.connect(write=True) as conn:
            ios.recover(conn)
        self.assertIn("执行器中断", self.result(recovered)[1])
        ios.janitor({})
        self.assertFalse(run.exists())

        queued = self.seed_project("ios", "queued", fix=fix)
        with db.connect(write=True) as conn:
            ios.set_auto_build(conn, PID, False, "管理员")
        self.assertEqual(self.result(queued), ("queued", ""))
        with db.connect(write=True) as conn:
            ios.set_enabled(conn, PID, False, "管理员")
        self.assertEqual(self.result(queued), ("stopped", "项目已停用 iOS 预览"))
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
            patch.object(ios.wechat, "preview_repo", return_value=repo) as validated,
            patch.object(ios.repair, "_git") as git_check,
        ):
            self.assertIs(ios._repo(row, self.root / "git-home"), repo)
        validated.assert_called_once()
        git_check.assert_not_called()


class IosExecutorTest(IosBuildCase):
    def test_cleanup_error_after_commit_preserves_ready_package(self):
        self.stage_fixture_ipa()
        self.register_ios_recipe()
        with patch.object(ios, "_drop", side_effect=[PermissionError, None]):
            run_id = self.queue_and_run_ios()
        self.assertEqual(self.result(run_id), ("ready", ""))
        self.assertTrue(ios.ipa_path(run_id).is_file())

    def test_successful_ios_build_advances_steps_binds_ipa_and_notifies(self):
        self.stage_fixture_ipa()
        self.register_ios_recipe()
        self.act("start_preview", platform="ios", check=200)
        run_id = self.queued_ios_build()
        observed: list[tuple[str, str]] = []

        def on_step(name: str) -> None:
            with db.connect() as conn:
                st = conn.execute(
                    "SELECT step FROM build_runs WHERE run_id=?", (run_id,)
                ).fetchone()["step"]
            observed.append((name, st))

        self.before_step = on_step
        with patch.object(ios.signal, "signal"):
            self.assertEqual(ios.run(), 0)

        self.assertEqual(observed, [("编译与导出安装包", "compile")])
        ipa_file = ios.ipa_path(run_id)
        self.assertTrue(ipa_file.is_file())
        self.assertEqual(ipa_file.stat().st_mode & 0o777, 0o600)
        digest = hashlib.sha256(ipa_file.read_bytes()).hexdigest()

        entry = self.entry("ios")
        self.assertEqual(entry["status"], "ready")
        self.assertEqual(entry["run_id"], run_id)
        info = entry["ios"]
        self.assertEqual(info["source"], "build")
        self.assertEqual(info["bundle_id"], BUNDLE_ID)
        self.assertEqual(info["team_id"], TEAM_ID)
        self.assertEqual(info["version_name"], "1.2.0")
        self.assertEqual(info["build_number"], "42")
        self.assertEqual(info["export_method"], "development")
        self.assertEqual(info["device_count"], 2)
        self.assertEqual(info["sha256"], digest)
        self.assertEqual(self.detail()["bug"]["status"], "retest")
        self.assertEqual(self.detail()["bug"]["test_version"], f"iOS 预览 #{run_id}")
        self.assertTrue(
            any(ev == "preview.ipa_ready" for ev, *_ in self.notices),
            self.notices,
        )
        self.assertFalse(ios.run_dir(PID, run_id).exists())

    def test_mismatched_identity_or_control_plane_edits_fail_cleanly(self):
        for kwargs in (
            {"bundle_id": "com.other.bundle"},
            {"cert": OTHER_CERT},
            {"method": "app-store"},
        ):
            with self.subTest(kwargs=kwargs):
                self.stage_fixture_ipa(**kwargs)
                self.register_ios_recipe()
                rid = self.queue_and_run_ios()
                self.assertEqual(self.result(rid)[0], "failed")
                self.assertEqual(self.ipa_files(), [])
                self.assertTrue(
                    any(ev == "preview.ipa_failed" for ev, *_ in self.notices)
                )

        # Xcode / CocoaPods 控制面改动直接拒构
        for rel in (
            "ios/Podfile",
            "ios/Runner.xcodeproj/project.pbxproj",
            "ios/Runner/Info.plist",
        ):
            target = self.work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# modified control file\n")
            self.commit_work([rel])
            self.register_ios_recipe()
            rid = self.queue_and_run_ios()
            self.assertEqual(self.result(rid)[0], "failed")
            self.assertIn(Path(rel).name, self.result(rid)[1])

        # Flutter pubspec.yaml 仅改顶层 version 放行控制面，改依赖仍拒构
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
        self.commit_work(["pubspec.yaml"], "bump ios pubspec version")
        row = {
            "project_id": PID,
            "number": self.number,
            "branch": git(self.work, "rev-parse", "--abbrev-ref", "HEAD"),
            "fix": self.fix,
        }
        git_home = self.root / "git-home-ios-version"
        git_home.mkdir()
        ios._repo(row, git_home)

        pubspec.write_text(base_yaml.replace("1.0.0+5", "1.0.2+5") + "  http: ^1.2.0\n")
        self.commit_work(["pubspec.yaml"], "add dep in pubspec")
        row["fix"] = self.fix
        with self.assertRaisesRegex(ios.PreviewError, "pubspec\\.yaml"):
            ios._repo(row, git_home)

    def test_watch_filter_three_platform_coexistence_and_installer_hooks(self):
        # 1. --watch 路径过滤：未命中 ios/ 或 lib/ 时跳过自动构建
        out = self.ios_cli("set", "--project", PID, "--watch", "lib", "--watch", "ios")
        self.assertIn("监听路径：lib、ios", out)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE build_configs SET auto_build=1 WHERE project_id=? AND platform='ios'",
                (PID,),
            )
            self.assertIsNone(ios.enqueue_auto(conn, PID, self.number))

        self.ios_cli("set", "--project", PID, "--clear-watch")
        with db.connect(write=True) as conn:
            auto_run_id = ios.enqueue_auto(conn, PID, self.number)
        self.assertIsNotNone(auto_run_id)

        # 2. 安装器 ios_busy 与 android_busy 按端互不干扰
        data_root = self.root / "data"
        self.assertEqual(install.ios_busy(data_root), [auto_run_id])
        self.assertEqual(install.android_busy(data_root), [])
        install.stop_ios(data_root)
        self.assertEqual(install.ios_busy(data_root), [])
        self.assertEqual(self.result(auto_run_id)[0], "stopped")

        # 3. 微信 + Android + iOS 三端并存：同属最新修复提交，独立就绪、单独停止互不干扰
        self.stage_fixture_ipa()
        self.register_ios_recipe()
        wx_id = self.seed("wechat", "ready")
        and_id = self.seed("android", "ready")
        ios_id = self.queue_and_run_ios()

        platforms = [p["platform"] for p in self.detail()["preview"]["platforms"]]
        self.assertEqual(platforms, ["wechat", "android", "ios"])
        self.assertEqual(self.detail()["bug"]["test_version"], f"iOS 预览 #{ios_id}")

        # 停止 iOS 预览后，Android 与微信仍就绪，测试版本回退到 Android
        self.act("stop_preview", platform="ios", expected_run_id=ios_id, check=200)
        self.assertEqual(self.entry("ios")["status"], "stopped")
        self.assertEqual(self.entry("android")["status"], "ready")
        self.assertEqual(self.entry("wechat")["status"], "ready")
        self.assertEqual(
            self.detail()["bug"]["test_version"], f"Android 预览 #{and_id}"
        )
        self.assertEqual(self.result(wx_id)[0], "ready")

    def test_recover_janitor_and_cli_show_remove(self):
        building_id = self.seed("ios", "building", step="compile")
        orphan_dir = ios.run_dir(PID, building_id)
        orphan_dir.mkdir(parents=True)
        (orphan_dir / ".bugpilot-preview").touch(mode=0o600)
        (orphan_dir / "source").mkdir()

        with db.connect(write=True) as conn:
            ios.recover(conn)
        ios.janitor({})
        self.assertEqual(self.result(building_id)[0], "failed")
        self.assertFalse(orphan_dir.exists())

        shown = self.ios_cli("show", "--project", PID)
        self.assertIn(BUNDLE_ID, shown)
        removed = self.ios_cli("remove", "--project", PID)
        self.assertIn("已删除", removed)
        with db.connect() as conn:
            self.assertIsNone(ios.config(conn, PID))

    def test_escaped_setsid_daemon_cleanup_is_scoped_to_ios_run(self):
        old_run = ios.run_dir(PID, 22)
        new_run = ios.run_dir(PID, 23)
        for folder in (old_run, new_run):
            (folder / "home").mkdir(parents=True)
            (folder / "tmp").mkdir(parents=True)
            (folder / ".bugpilot-preview").touch(mode=0o600)

        # 模拟脱离会话且 argv 不含 run 路径的 Xcode 后台守护进程（如 ibtoold --sending-client-environment）
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        old_daemon = subprocess.Popen(
            sleeper,
            env={
                "PATH": "/bin:/usr/bin",
                "HOME": str(old_run / "home"),
                "TMPDIR": str(old_run / "tmp"),
            },
            start_new_session=True,
        )
        new_daemon = subprocess.Popen(
            sleeper,
            env={
                "PATH": "/bin:/usr/bin",
                "HOME": str(new_run / "home"),
                "TMPDIR": str(new_run / "tmp"),
            },
            start_new_session=True,
        )
        unrelated = subprocess.Popen(
            sleeper,
            env={"PATH": "/bin:/usr/bin", "HOME": str(self.root / "desktop-xcode")},
            start_new_session=True,
        )
        try:
            found_old = ios._run_daemons(old_run)
            self.assertIn(old_daemon.pid, found_old)
            self.assertNotIn(new_daemon.pid, found_old)
            self.assertNotIn(unrelated.pid, found_old)

            # 编译前清理旧运行残留，仅终止 old_daemon，不误杀 new_daemon 与无关进程
            ios._cleanup_stale_ios_daemons(exclude=new_run)
            old_daemon.wait(timeout=5)
            self.assertIsNotNone(old_daemon.poll())
            self.assertIsNone(new_daemon.poll())
            self.assertIsNone(unrelated.poll())

            # _drop(new_run) 自动结束附着在 new_run 上的守护进程并删目录
            ios._drop(new_run)
            new_daemon.wait(timeout=5)
            self.assertIsNotNone(new_daemon.poll())
            self.assertFalse(new_run.exists())
            self.assertIsNone(unrelated.poll())
        finally:
            for proc in (old_daemon, new_daemon, unrelated):
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
