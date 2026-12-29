"""构建预览按端并存：微信与 Android 各自的运行、就绪规则、停止与关闭的作用范围和接口契约。

全部使用临时数据根与临时 Git 仓库。Android 的构建执行器不在本模块范围：运行记录由测试直接
写入，微信的就绪运行同样以记录代替真实出码，所以不访问网络，也不消耗模型额度。"""

import contextlib
import json
import os
import sqlite3
from unittest.mock import patch

from bugpilot import db, preview, projects, runlog, worker
from bugpilot.previews import android, ios, shared, static, wechat
from test_wechat_preview import APPID, BRANCH, PID, WechatCase, git, wechat_entry


PACKAGE = "com.example.app"
LOG_TAIL = 64 * 1024


class BuildCase(WechatCase):
    """The WeChat fixture project with Android registered beside it: two platforms."""

    def setUp(self):
        super().setUp()
        # 入队后 API 会唤醒执行器：测试里一律替换，不真的拉起子进程。
        self.enterContext(patch.object(android, "wake", return_value=None))
        self.enterContext(patch.object(android, "tick", return_value=False))
        self.enable()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,package_name,"
                "command,updated_at) VALUES(?,'android',1,0,?, ?,?)",
                (PID, PACKAGE, json.dumps(["true"]), db.now()),
            )

    def entry(self, platform="android", client=None):
        view = self.detail(client)["preview"]
        return next(item for item in view["platforms"] if item["platform"] == platform)

    def seed(self, platform, result, *, step="", origin="auto", error=""):
        """A run of one platform in the given state, as its executor would leave it."""
        now = db.now()
        with db.connect(write=True) as conn:
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,finished_at,"
                "summary,error,branch,commits) VALUES(?,?,?,?,0,?,?,?,?,?,?)",
                (
                    PID,
                    self.number,
                    (
                        "preview"
                        if platform == "web"
                        else "wechat"
                        if platform == "wechat"
                        else "build"
                    ),
                    result,
                    now,
                    now if result in ("ready", "failed", "stopped") else "",
                    f"{platform} · 测试构建",
                    error,
                    BRANCH,
                    json.dumps([f"{self.repo.name}: {self.fix}"]),
                ),
            ).lastrowid
            if platform == "wechat":
                conn.execute(
                    "INSERT INTO wechat_runs(run_id,target,origin,appid,qr_generated_at,qr_count) "
                    "VALUES(?,'test',?,?,?,1)",
                    (run_id, origin, APPID, now if result == "ready" else ""),
                )
            elif platform != "web":
                conn.execute(
                    "INSERT INTO build_runs(run_id,platform,origin,step) VALUES(?,?,?,?)",
                    (run_id, platform, origin, step),
                )
            preview.settle(conn, PID, self.number)
        return run_id

    def seed_project(
        self,
        platform,
        result,
        *,
        fix=None,
        branch="main",
        step="",
        origin="manual",
        error="",
    ):
        """A project-level build of the registered baseline head, without issue side effects."""
        fix = fix or git(self.repo, "rev-parse", branch)
        now = db.now()
        with db.connect(write=True) as conn:
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,finished_at,"
                "summary,error,branch,commits) VALUES(?,NULL,'build',?,?,0,?,?,?,?,?)",
                (
                    PID,
                    result,
                    now,
                    now if result in ("ready", "failed", "stopped") else "",
                    f"{platform} · 项目构建",
                    error,
                    branch,
                    json.dumps([f"{self.repo.name}: {fix}"]),
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO build_runs(run_id,platform,origin,step) VALUES(?,?,?,?)",
                (run_id, platform, origin, step),
            )
        return run_id

    def result(self, run_id):
        with db.connect() as conn:
            row = conn.execute(
                "SELECT result, error FROM runs WHERE id=?", (run_id,)
            ).fetchone()
        return (row["result"], row["error"]) if row else None

    def queued_build(self):
        with db.connect() as conn:
            return conn.execute(
                "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE r.number=? AND b.platform='android' ORDER BY r.id DESC LIMIT 1",
                (self.number,),
            ).fetchone()[0]


class PreviewLifecycleTest(BuildCase):
    def setUp(self):
        super().setUp()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,package_name,"
                "command,updated_at) VALUES(?,'ios',1,?,?,?)",
                (PID, PACKAGE, json.dumps(["true"]), db.now()),
            )

    def test_watch_requires_a_known_miss_on_all_four_platforms(self):
        repos = [{"path": str(self.repo)}]
        for watch, changed, expected in (
            ([], ["README.md"], True),
            (["src"], None, True),
            (["src"], ["src"], True),
            (["src"], ["src/lib/main.js"], True),
            (["src"], ["src-other/index.js"], False),
            (["src"], [], False),
        ):
            with (
                self.subTest(watch=watch, changed=changed),
                db.connect(write=True) as conn,
                patch.object(shared, "changed_files", return_value=changed) as diff,
                patch.object(static, "eligible", return_value=True),
                patch.object(
                    static, "_read", return_value={"auto_preview": True, "watch": watch}
                ),
            ):
                conn.execute(
                    "UPDATE build_configs SET auto_build=1,watch=? WHERE project_id=?",
                    (json.dumps(watch), PID),
                )
                conn.execute(
                    "UPDATE wechat_configs SET auto_preview=1,watch=? WHERE project_id=?",
                    (json.dumps(watch), PID),
                )
                start, reason = static.should_auto_preview(conn, PID, repos, self.fix)
                self.assertEqual((start, bool(reason)), (expected, not expected))
                for platform in (wechat, android, ios):
                    run = platform.enqueue_auto(conn, PID, self.number)
                    self.assertEqual(run is not None, expected, platform.__name__)
                if not watch:
                    diff.assert_not_called()

    def test_claim_pulse_and_revocation_are_scoped_to_each_executor(self):
        self.enterContext(patch.object(ios, "_cleanup_daemons"))
        for name, platform in (("wechat", wechat), ("android", android), ("ios", ios)):
            with self.subTest(platform=name):
                run_id = self.seed(name, "queued", origin="manual")
                executor = platform.Executor()

                def pipeline(row, run, log):
                    self.assertEqual(row["id"], run_id)
                    self.assertIsNone(platform.Executor()._claim(run_id))
                    self.assertEqual(self.result(run_id)[0], "building")
                    self.assertTrue((run / shared.MARKER).is_file())
                    for part in ("source", "home", "tmp"):
                        self.assertEqual((run / part).stat().st_mode & 0o777, 0o700)
                    with db.connect(write=True) as conn:
                        conn.execute(
                            "UPDATE runs SET heartbeat=0 WHERE id=?", (run_id,)
                        )
                    executor.pulse()
                    with db.connect() as conn:
                        beat = conn.execute(
                            "SELECT heartbeat FROM runs WHERE id=?", (run_id,)
                        ).fetchone()[0]
                    self.assertGreater(beat, 0)
                    self.assertFalse(executor.cancelled())
                    with patch.dict(os.environ, BUGPILOT_PREVIEW_ID="1"):
                        executor.on_signal(None, None)
                        executor._check()
                    self.fail("隔离预览副本内不得继续构建")

                with patch.object(executor, "_pipeline", side_effect=pipeline) as build:
                    executor.build(run_id)
                build.assert_called_once()
                self.assertEqual(self.result(run_id)[0], "stopped")
                self.assertIsNone(executor._claim(run_id))
                self.assertEqual(executor.run_id, 0)

    def test_interrupted_builds_do_not_take_other_queues_or_platforms_with_them(self):
        for name, module, package, other in (
            ("android", android, android.apk_path, "ios"),
            ("ios", ios, ios.ipa_path, "android"),
        ):
            with self.subTest(platform=name):
                queued = self.seed(name, "queued")
                active = self.seed(name, "building", step="pack")
                orphan = self.seed_project(name, "uploading", step="pack")
                ready = self.seed(name, "ready")
                unrelated = self.seed(other, "building")
                partial = package(active).with_name(
                    f".{package(active).name}.12345678.part"
                )
                for path in (
                    partial,
                    package(orphan),
                    package(ready),
                    package(unrelated),
                ):
                    path.write_bytes(b"package")
                    path.chmod(0o600)
                with self.assertRaisesRegex(ValueError, "回滚"):
                    with db.connect(write=True) as conn:
                        module.recover(conn)
                        raise ValueError("回滚")
                self.assertTrue(partial.exists())
                self.assertTrue(package(orphan).exists())
                with db.connect(write=True) as conn:
                    module.recover(conn)
                self.assertFalse(partial.exists())
                self.assertFalse(package(orphan).exists())
                self.assertTrue(package(ready).exists())
                self.assertTrue(package(unrelated).exists())
                self.assertEqual(self.result(queued)[0], "queued")
                self.assertEqual(self.result(ready)[0], "ready")
                self.assertEqual(self.result(unrelated)[0], "building")
                for run_id in (active, orphan):
                    state, reason = self.result(run_id)
                    self.assertEqual(state, "failed")
                    self.assertIn("执行器中断", reason)

    def test_package_collection_rejects_a_linked_parent_directory(self):
        source = self.root / "snapshot"
        source.mkdir()
        other = self.root / "outside"
        other.mkdir()
        (source / "dist").symlink_to(other, target_is_directory=True)
        for module, ext in ((android, "apk"), (ios, "ipa")):
            with self.subTest(platform=module.BUILDER):
                (other / f"app.{ext}").write_bytes(b"outside")
                with self.assertRaises(shared.PreviewError):
                    module._collect(source, [f"dist/*.{ext}"], 151)
                self.assertEqual(list(module.root().iterdir()), [])

    def test_recovery_includes_the_ios_export_step(self):
        run_id = self.seed("ios", "building", step="export")
        path = ios.ipa_path(run_id)
        path.write_bytes(b"unverified")
        path.chmod(0o600)
        with db.connect(write=True) as conn:
            ios.recover(conn)
        self.assertEqual(self.result(run_id)[0], "failed")
        self.assertFalse(path.exists())

    def test_collect_and_failure_cleanup_preserve_existing_packages(self):
        source = self.root / "snapshot"
        source.mkdir()
        for module, package, ext in (
            (android, android.apk_path, "apk"),
            (ios, ios.ipa_path, "ipa"),
        ):
            with self.subTest(platform=module.BUILDER):
                run_id = self.seed(module.BUILDER, "building")
                target = package(run_id)
                target.write_bytes(b"previous")
                (source / f"app.{ext}").write_bytes(b"built")
                with self.assertRaises(shared.PreviewError):
                    module._collect(source, [f"*.{ext}"], run_id)
                self.assertEqual(target.read_bytes(), b"previous")
                module.Executor()._fail(run_id, module.run_dir(PID, run_id), "失败")
                self.assertEqual(target.read_bytes(), b"previous")

    def test_package_collection_keeps_valid_outputs_and_removes_failed_partials(self):
        source = self.root / "snapshot"
        source.mkdir()
        for module, ext in ((android, "apk"), (ios, "ipa")):
            with self.subTest(platform=module.BUILDER):
                artifact = source / f"app.{ext}"
                artifact.write_bytes(b"built")
                os.link(artifact, source / f"{ext}.cache")
                with patch.object(module, "MAX_" + ext.upper(), 4):
                    with self.assertRaisesRegex(shared.PreviewError, "超过 512 MiB"):
                        module._collect(source, [f"*.{ext}"], 151)
                self.assertEqual(list(module.root().iterdir()), [])
                target, size, _ = module._collect(source, [f"*.{ext}"], 151)
                self.assertEqual((target.read_bytes(), size), (b"built", 5))
                self.assertFalse(target.samefile(artifact))
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)


class PlatformViewTest(BuildCase):
    def test_platforms_are_listed_in_order_while_enabled_or_ready(self):
        view = self.detail()["preview"]
        wechat, build = view["platforms"]
        self.assertEqual([wechat["platform"], build["platform"]], ["wechat", "android"])
        self.assertEqual(
            (wechat["enabled"], wechat["auto"], wechat["status"], wechat["reserved"]),
            (True, False, "idle", False),
        )
        self.assertEqual(
            (build["enabled"], build["auto"], build["status"], build["run_id"]),
            (True, False, "idle", None),
        )
        self.assertEqual(
            (build["reserved"], build["wechat"], build["android"], build["error"]),
            (False, None, None, ""),
        )
        # 单槽自身预览与验收字段不受登记的端影响；成员看到同样的端。
        self.assertEqual(
            (view["kind"], view["enabled"], view["acceptance_platform"]),
            ("web", False, None),
        )
        self.assertEqual(
            [
                item["platform"]
                for item in self.detail(self.member)["preview"]["platforms"]
            ],
            ["wechat", "android"],
        )

    def test_a_disabled_platform_stays_only_while_its_package_is_ready(self):
        package = self.seed("android", "ready")
        off = self.client.patch("/api/projects/P0001", json={"android_enabled": False})
        self.assertEqual(off.status_code, 200, off.text)
        shown = self.entry()
        self.assertEqual(
            (shown["enabled"], shown["status"], shown["run_id"]),
            (False, "ready", package),
        )
        refused = self.act(
            "start_preview", platform="android", expected_run_id=package, check=409
        )
        self.assertEqual(refused.json()["detail"], "项目未启用 Android 预览")
        # 停用后仍能停止已就绪的包；之后这一端不再出现。
        self.act("stop_preview", platform="android", expected_run_id=package, check=200)
        self.assertEqual(
            [item["platform"] for item in self.detail()["preview"]["platforms"]],
            ["wechat"],
        )

    def test_a_reserved_platform_has_a_slot_but_no_actions(self):
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,updated_at) "
                "VALUES(?,'ios',1,0,?)",
                (PID, db.now()),
            )
        ios = self.entry("ios")
        self.assertEqual(
            (ios["reserved"], ios["status"], ios["android"]), (True, "idle", None)
        )
        refused = self.act("start_preview", platform="ios", check=409)
        self.assertIn("尚未支持构建", refused.text)
        self.assertEqual(
            [item["platform"] for item in self.detail()["preview"]["platforms"]],
            ["wechat", "android", "ios"],
        )


class AcceptanceTest(BuildCase):
    def test_a_ready_platform_carries_the_acceptance_while_another_failed(self):
        code = self.seed("wechat", "ready")
        failed = self.seed(
            "android", "failed", step="compile", error="Gradle 打包失败（exit 1）"
        )
        view = self.detail()["preview"]
        self.assertEqual(
            (
                view["acceptance_platform"],
                view["acceptance_run_id"],
                view["merge_on_close"],
            ),
            ("wechat", code, False),
        )
        build = self.entry()
        self.assertEqual(
            (build["status"], build["error"], build["android"]["step"]),
            ("failed", "Gradle 打包失败（exit 1）", "compile"),
        )
        closed = self.act("close", client=self.member, expected_run_id=code, check=200)
        self.assertEqual(
            (closed.json()["status"], closed.json()["test_version"]),
            ("closed", f"微信预览 #{code}"),
        )
        # 失败的运行不是预览：关闭只停掉就绪的那一端。
        self.assertEqual(
            (self.result(code)[0], self.result(failed)[0]), ("stopped", "failed")
        )

    def test_stopping_one_platform_leaves_the_other_ready(self):
        code = self.seed("wechat", "ready")
        package = self.seed("android", "ready")
        # 测试版本取最近就绪的一端；任一端就绪即可复测。
        bug = self.detail()["bug"]
        self.assertEqual(
            (bug["status"], bug["test_version"]), ("retest", f"Android 预览 #{package}")
        )
        stopped = self.act(
            "stop_preview", platform="android", expected_run_id=package, check=200
        )
        self.assertEqual(
            (stopped.json()["status"], stopped.json()["test_version"]),
            ("retest", f"微信预览 #{code}"),
        )
        self.assertEqual(self.result(code)[0], "ready")
        self.assertEqual(self.detail()["preview"]["acceptance_run_id"], code)
        # 运行编号按端校验：拿别的端的编号停不了这一端。
        for platform, wrong in (("wechat", package), ("android", code)):
            stale = self.act(
                "stop_preview", platform=platform, expected_run_id=wrong, check=409
            )
            self.assertEqual(
                stale.json()["detail"], "预览运行已变化，请核对当前运行后重试"
            )
        stopped = self.act(
            "stop_preview", platform="wechat", expected_run_id=code, check=200
        )
        self.assertEqual(
            (stopped.json()["status"], stopped.json()["test_version"]), ("modified", "")
        )
        self.assertIsNone(self.detail()["preview"]["acceptance_run_id"])

    def test_a_ready_platform_enters_retest_while_another_is_still_building(self):
        building = self.seed("android", "building", step="install")
        self.assertEqual(self.detail()["bug"]["status"], "modified")
        code = self.seed("wechat", "ready")
        bug = self.detail()["bug"]
        self.assertEqual(
            (bug["status"], bug["test_version"]), ("retest", f"微信预览 #{code}")
        )
        # 关闭取消其余端未就绪的构建，并清理全部预览。
        closed = self.act("close", client=self.member, expected_run_id=code, check=200)
        self.assertEqual(closed.json()["status"], "closed")
        self.assertEqual(
            (self.result(building)[0], self.result(code)[0]), ("stopped", "stopped")
        )
        self.assertTrue(
            any(
                f"Android 预览 #{building}" in text and "已关闭" in text
                for text in self.events()
            )
        )
        self.assertEqual(wechat_entry(self.detail()["preview"])["status"], "stopped")

    def test_reopen_clears_every_platform(self):
        code = self.seed("wechat", "ready")
        package = self.seed("android", "ready")
        reopened = self.act(
            "reopen", client=self.member, expected_run_id=package, check=200
        )
        self.assertEqual(
            (reopened.json()["status"], reopened.json()["test_version"]),
            ("pending", ""),
        )
        self.assertEqual(
            (self.result(code)[0], self.result(package)[0]), ("stopped", "stopped")
        )
        self.assertTrue(
            any(
                f"Android 预览 #{package}" in text and "已打回" in text
                for text in self.events()
            )
        )

    def test_an_android_package_alone_binds_the_merge(self):
        self.enable(auto_merge=True)
        package = self.seed("android", "ready", origin="manual")
        view = self.detail()["preview"]
        self.assertEqual(
            (
                view["acceptance_platform"],
                view["acceptance_run_id"],
                view["merge_on_close"],
            ),
            ("android", package, True),
        )
        with patch("bugpilot.worker.wake_merges") as wake_merge:
            closed = self.act(
                "close", client=self.member, expected_run_id=package, check=200
            )
        wake_merge.assert_called_once()
        self.assertEqual(
            (closed.json()["status"], closed.json()["test_version"]),
            ("closed", f"Android 预览 #{package}"),
        )
        merged = worker.drain_requests(wait=False)
        self.assertEqual([item["result"] for item in merged], ["merged"], merged)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.fix)

    def test_any_ready_platform_bound_to_the_repair_commit_is_an_acceptance(self):
        # 测试版本只记最近就绪的一端；其余就绪的端同样是与修复提交绑定的验收。
        code = self.seed("wechat", "ready")
        package = self.seed("android", "ready")
        with db.connect() as conn:
            self.assertEqual(preview.accepted(conn, PID, self.number)["id"], package)
            conn.execute("UPDATE runs SET result='stopped' WHERE id=?", (package,))
            preview.settle(conn, PID, self.number)
            self.assertEqual(preview.accepted(conn, PID, self.number)["id"], code)
        bug = self.detail()["bug"]
        self.assertEqual(
            (bug["status"], bug["test_version"]), ("retest", f"微信预览 #{code}")
        )

    def test_web_ready_reconciles_the_acceptance_when_android_is_already_ready(self):
        package = self.seed("android", "ready")
        web = self.seed("web", "starting")
        preview._mark(web, "ready", url="https://192.168.1.8:9443")
        with db.connect() as conn:
            bug = conn.execute(
                "SELECT status,test_version FROM bugs WHERE project_id=? AND number=?",
                (PID, self.number),
            ).fetchone()
            self.assertEqual(
                (bug["status"], bug["test_version"]),
                ("retest", f"Preview run #{web}"),
            )
            self.assertEqual(preview.accepted(conn, PID, self.number)["id"], web)
            self.assertNotEqual(package, web)
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM events WHERE project_id=? AND number=? "
                    "AND kind='preview' AND text LIKE '隔离预览已就绪%'",
                    (PID, self.number),
                ).fetchone()
            )

    def test_web_failure_keeps_an_android_acceptance_ready(self):
        package = self.seed("android", "building")
        web = self.seed("web", "starting")
        preview._mark(web, "ready", url="https://192.168.1.8:9443")
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (package,))
            preview.settle(conn, PID, self.number)
            self.assertEqual(
                conn.execute(
                    "SELECT test_version FROM bugs WHERE project_id=? AND number=?",
                    (PID, self.number),
                ).fetchone()[0],
                f"Preview run #{web}",
            )
        preview.mark_failed(web, "预览进程退出")
        with db.connect() as conn:
            bug = conn.execute(
                "SELECT status,test_version FROM bugs WHERE project_id=? AND number=?",
                (PID, self.number),
            ).fetchone()
            self.assertEqual(
                (bug["status"], bug["test_version"]),
                ("retest", f"Android 预览 #{package}"),
            )
            self.assertEqual(preview.accepted(conn, PID, self.number)["id"], package)

    def test_preview_copies_carry_no_build_runs_or_registration(self):
        home = self.root / "copy-home"
        preview.clone_database(
            db.home(), home, self.root / "control", PID, 1, self.root / "snap"
        )
        conn = self.enterContext(
            contextlib.closing(sqlite3.connect(home / "bugpilot.sqlite3"))
        )
        for table, where in (
            ("runs", "stage='build'"),
            ("build_runs", "1=1"),
            ("build_configs", "1=1"),
        ):
            self.assertEqual(
                conn.execute(f"SELECT count(*) FROM {table} WHERE {where}").fetchone()[
                    0
                ],
                0,
                table,
            )
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "copy"}):
            refused = self.act("start_preview", platform="android", check=409)
            self.assertEqual(refused.json()["detail"], "隔离预览副本内不能构建安装包")


class BuildActionTest(BuildCase):
    def test_builds_are_queued_replaced_and_stopped_for_one_platform_only(self):
        self.act("start_preview", client=self.member, platform="android", check=403)
        started = self.act("start_preview", platform="android", check=200)
        self.assertEqual(
            (started.json()["status"], started.json()["test_version"]), ("modified", "")
        )
        first = self.queued_build()
        build = self.entry()
        self.assertEqual((build["status"], build["run_id"]), ("queued", first))
        runs = {run["id"]: run for run in self.detail()["runs"]}
        self.assertEqual(
            (runs[first]["stage"], runs[first]["platform"], runs[first]["result"]),
            ("build", "android", "queued"),
        )
        # 同一端重建：旧运行被替换并留痕；微信那一端不受影响。
        self.act("start_preview", platform="android", expected_run_id=first, check=200)
        second = self.queued_build()
        self.assertGreater(second, first)
        self.assertEqual(self.result(first)[0], "stopped")
        self.assertIn("已被新运行替换", self.events()[-2])
        self.assertIn("已加入队列", self.events()[-1])
        self.assertEqual(wechat_entry(self.detail()["preview"])["status"], "idle")
        stopped = self.act(
            "stop_preview", platform="android", expected_run_id=second, check=200
        )
        self.assertEqual(stopped.json()["status"], "modified")
        self.assertEqual(self.result(second)[0], "stopped")
        self.assertIn("已停止", self.events()[-1])
        self.act("stop_preview", platform="android", expected_run_id=second, check=409)

    def test_actions_name_their_platform(self):
        # 登记了多个端：生成与停止必须指定端；构建目标只属于微信。
        self.act("start_preview", check=422)
        self.act("stop_preview", check=422)
        refused = self.act(
            "start_preview", platform="android", target="test", check=422
        )
        self.assertEqual(refused.json()["detail"], "只有微信预览的生成操作接受构建目标")
        # 重新出码只属于微信；项目里登记了微信时不必再指定端。
        code = self.seed("wechat", "ready")
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET qr_generated_at=? WHERE run_id=?",
                ("2026-01-01T00:00:00+00:00", code),
            )
        self.act("refresh_qr", expected_run_id=code, check=200)
        self.act("refresh_qr", platform="android", expected_run_id=code, check=409)

    def test_release_is_refused_while_any_platform_is_busy(self):
        building = self.seed("android", "building", step="install")
        refused = self.act("release", version="1.0", check=409)
        self.assertEqual(refused.json()["detail"], "请先停止当前隔离预览")
        self.act(
            "stop_preview", platform="android", expected_run_id=building, check=200
        )
        # 端都停下来之后才能发布文字测试版本。
        released = self.act("release", version="1.0", check=200)
        self.assertEqual(
            (released.json()["status"], released.json()["test_version"]),
            ("retest", "1.0"),
        )
        view = self.detail()["preview"]
        self.assertEqual(
            (view["acceptance_platform"], view["merge_on_close"]),
            ("release", False),
        )
        release = next(
            run for run in self.detail()["runs"] if run["stage"] == "release"
        )
        self.assertEqual(
            (view["acceptance_run_id"], release["platform"]), (release["id"], "")
        )

    def test_a_ready_platform_keeps_release_for_a_later_round(self):
        # 就绪的端让问题进入待复测；发布复测只从已修改出发，先停掉预览再发布。
        self.seed("wechat", "ready")
        refused = self.act("release", version="1.0", check=409)
        self.assertEqual(refused.json()["detail"], "状态已变更，当前操作不可用")


class ProjectSwitchTest(BuildCase):
    def test_switches_are_per_platform(self):
        info = self.project().android
        self.assertEqual(
            (info.configured, info.enabled, info.auto_build, info.package_name),
            (True, True, False, PACKAGE),
        )
        with db.connect() as conn:
            self.assertIsNone(
                db.project(conn, projects.find(conn, PID), admin=False).android
            )
        saved = self.client.patch(
            "/api/projects/P0001", json={"android_auto_build": True}
        ).json()
        self.assertEqual(
            (saved["android"]["auto_build"], saved["wechat"]["enabled"]),
            (True, True),
        )
        # 关闭自动构建只取消排队中的自动运行。
        with db.connect(write=True) as conn:
            automatic = android.enqueue_auto(conn, PID, self.number)
        self.assertIsNotNone(automatic)
        self.client.patch("/api/projects/P0001", json={"android_auto_build": False})
        self.assertEqual(self.result(automatic), ("stopped", "已关闭修复后自动构建"))
        with db.connect(write=True) as conn:
            self.assertIsNone(android.enqueue_auto(conn, PID, self.number))
        # 停用 Android 取消进行中的构建，微信的开关不动。
        self.act("start_preview", platform="android", check=200)
        manual = self.queued_build()
        off = self.client.patch(
            "/api/projects/P0001", json={"android_enabled": False}
        ).json()
        self.assertEqual(
            (off["android"]["enabled"], off["wechat"]["enabled"]), (False, True)
        )
        self.assertEqual(self.result(manual), ("stopped", "项目已停用 Android 预览"))
        # 没有登记的项目不能启用。
        stranger = self.client.patch(
            "/api/projects/P0002", json={"android_enabled": True}
        )
        self.assertEqual(stranger.status_code, 409, stranger.text)
        self.assertIn("登记包名与签名证书", stranger.text)

    def test_an_enabled_platform_refuses_more_repositories(self):
        self.client.patch("/api/projects/P0001", json={"wechat_enabled": False})
        both = [str(self.repo), str(self.root / "other-repo")]
        refused = self.client.patch("/api/projects/P0001", json={"repo_paths": both})
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("已启用 Android 预览的项目不能新增关联仓库", refused.text)
        with self.assertRaisesRegex(
            ValueError, "已启用 Android 预览的项目不能新增关联仓库"
        ):
            projects.register(
                self.repo,
                [self.root / "other-repo"],
                allow_model_data=True,
                allow_shared_repo=True,
            )


class ProjectLifecycleTest(BuildCase):
    def test_an_in_progress_build_keeps_the_project_busy(self):
        self.act("start_preview", platform="android", check=200)
        refused = self.client.delete("/api/projects/P0001")
        self.assertEqual(refused.status_code, 409, refused.text)
        self.assertIn("项目有进行中的 Android 构建任务", refused.text)
        self.act(
            "stop_preview",
            platform="android",
            expected_run_id=self.queued_build(),
            check=200,
        )
        package = self.seed("android", "ready")
        # 就绪的安装包没有进程，不阻塞删除；登记与运行明细随项目一起清掉。
        removed = self.client.delete("/api/projects/P0001")
        self.assertEqual(removed.status_code, 200, removed.text)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM build_configs WHERE project_id=?", (PID,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT count(*) FROM build_runs WHERE run_id=?", (package,)
                ).fetchone()[0],
                0,
            )


class BuildLogTest(BuildCase):
    def test_admins_read_the_escaped_tail_of_a_preview_log(self):
        self.act("start_preview", platform="android", check=200)
        run_id = self.queued_build()
        url = f"/api/projects/P0001/runs/{run_id}/log"
        # 执行器还没写日志；成员无权读取。
        self.assertEqual(self.client.get(url).json(), {"text": None})
        self.assertEqual(self.member.get(url).status_code, 403)
        log = runlog.log_path("build", run_id)
        log.parent.mkdir(parents=True, mode=0o700)
        log.write_text(
            "== 安装依赖 ==\n" + "x" * 70_000 + "\n\x1b[31mred\x1b[0m\nlast line\n"
        )
        text = self.client.get(url).json()["text"]
        self.assertTrue(text.endswith("last line\n"), text[-40:])
        self.assertIn("\\x001b[31mred\\x001b[0m", text)
        self.assertNotIn("\x1b", text)
        self.assertLessEqual(len(text), LOG_TAIL)
        # 修复运行的日志只留在 Mac 上；别的项目读不到这次运行。
        repair = next(
            run for run in self.detail()["runs"] if run["stage"] == "finished"
        )
        self.assertEqual(
            self.client.get(f"/api/projects/P0001/runs/{repair['id']}/log").status_code,
            404,
        )
        self.assertEqual(
            self.client.get(f"/api/projects/P0002/runs/{run_id}/log").status_code, 404
        )

    def test_runs_name_their_platform(self):
        code = self.seed("wechat", "ready")
        package = self.seed("android", "ready")
        detail = {run["id"]: run["platform"] for run in self.detail()["runs"]}
        self.assertEqual((detail[code], detail[package]), ("wechat", "android"))
        self.assertIn("", detail.values())
        history = {
            run["id"]: run["platform"] for run in self.client.get("/api/runs").json()
        }
        self.assertEqual((history[code], history[package]), ("wechat", "android"))
