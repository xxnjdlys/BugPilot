"""Static previews: disabled-by-default registration, single-repo enrollment, slot and
acceptance binding, member-safe views, and loopback-only Caddy config.

Everything uses a temporary data root, a temporary Git repository and a small Vue/Vite
fixture. Only fixture scripts run. No model request or real project is touched."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from bugpilot import api, db, preview
from bugpilot.models import Transition
from bugpilot.previews import static
from bugpilot.previews.shared import PreviewError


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


def vite_tree(path: Path):
    (path / "src").mkdir(parents=True)
    (path / "package.json").write_text(
        json.dumps(
            {
                "name": "shop",
                "version": "1.0.0",
                "private": True,
                "scripts": {"build": "vite build"},
                "dependencies": {"vue": "^3.5.0"},
                "devDependencies": {"vite": "^7.0.0", "@vitejs/plugin-vue": "^6.0.0"},
            }
        )
    )
    (path / "package-lock.json").write_text(
        json.dumps(
            {
                "name": "shop",
                "version": "1.0.0",
                "lockfileVersion": 3,
                "requires": True,
                "packages": {
                    "": {
                        "name": "shop",
                        "version": "1.0.0",
                        "dependencies": {"vue": "^3.5.0"},
                        "devDependencies": {
                            "vite": "^7.0.0",
                            "@vitejs/plugin-vue": "^6.0.0",
                        },
                    },
                    "node_modules/vue": {
                        "version": "3.5.13",
                        "resolved": "https://registry.npmjs.org/vue/-/vue-3.5.13.tgz",
                        "integrity": "sha512-" + "A" * 56,
                    },
                    "node_modules/vite": {
                        "version": "7.0.0",
                        "dev": True,
                        "resolved": "https://registry.npmjs.org/vite/-/vite-7.0.0.tgz",
                        "integrity": "sha512-" + "B" * 56,
                    },
                    "node_modules/@vitejs/plugin-vue": {
                        "version": "6.0.0",
                        "dev": True,
                        "resolved": "https://registry.npmjs.org/@vitejs/plugin-vue/-/plugin-vue-6.0.0.tgz",
                        "integrity": "sha512-" + "C" * 56,
                    },
                },
            }
        )
    )
    (path / ".node-version").write_text("24.20.0\n")
    (path / "index.html").write_text('<!doctype html><div id="app"></div>\n')
    (path / "vite.config.js").write_text("export default { plugins: [] }\n")
    (path / "src/main.js").write_text(
        "import { createApp } from 'vue'\ncreateApp({}).mount('#app')\n"
    )


class StaticPreviewTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root / "data with spaces"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.data),
                    "BUGPILOT_PREVIEWS": str(self.root / "previews"),
                    "BUGPILOT_WORKTREES": str(self.root / "worktrees"),
                    "BUGPILOT_CACHE": str(self.root / "cache"),
                    "BUGPILOT_PREVIEW_ID": "",
                },
            )
        )
        db.setup()
        self.repo = self.root / "shop"
        self.repo.mkdir()
        vite_tree(self.repo)
        git(self.repo, "init", "-q", "-b", "develop")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-qm", "Baseline")
        self.work = self.root / "work"
        git(
            self.repo,
            "worktree",
            "add",
            "-q",
            "-b",
            "bugpilot/bug-P0001-1",
            str(self.work),
            "develop",
        )
        (self.work / "src/main.js").write_text(
            "import { createApp } from 'vue'\ncreateApp({ fixed: true }).mount('#app')\n"
        )
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", "Fix shop")
        self.fix = git(self.work, "rev-parse", "HEAD")
        self.repos = [
            {
                "path": str(self.repo),
                "name": "shop",
                "stack": "vue",
                "branch": "develop",
                "checks": [],
                "blockers": [],
                "managers": ["npm"],
                "guides": [],
                "verify": "agent",
                "unverified": [],
            }
        ]
        self.seed_project()

    def seed_project(self):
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
                "INSERT INTO users VALUES(6,'Other','other@example.invalid',0,?,?)",
                (db.digest("other-original"), "other-original"),
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos,fault,round) "
                "VALUES('P0001','Shop',?,'lan',1,?,'',1)",
                (str(self.repo), json.dumps(self.repos)),
            )
            conn.execute("INSERT INTO members VALUES('P0001',5)")
            conn.execute("INSERT INTO members VALUES('P0001',6)")
            self.add_bug(conn, 1, self.fix)

    def add_bug(self, conn, number, fix, *, status="modified"):
        conn.execute(
            "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
            "module,device,version,steps,expected,test_version,status,created_at,updated_at) "
            "VALUES('P0001',?,5,'tester',?,0,'web','Mac','0.2.0','步骤','期望','',?,?,?)",
            (number, f"静态预览问题 {number}", status, db.now(), db.now()),
        )
        self.add_repair(conn, number, fix)

    def add_repair(self, conn, number, fix):
        conn.execute(
            "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
            "VALUES('P0001',?, 'finished','modified',?,0,'bugpilot/bug-P0001-1',?)",
            (number, db.now(), json.dumps([f"shop: {fix}"])),
        )

    def configure_enabled(self):
        self.assertIsInstance(static.configure("set", "P0001"), dict)
        self.assertIsInstance(static.configure("enable", "P0001"), dict)

    def eligible(self):
        with db.connect() as conn:
            return static.eligible(conn, "P0001", self.repos)

    def test_set_defaults_to_disabled_and_enable_disable_remove_toggle(self):
        result = static.configure("set", "P0001")
        self.assertIsInstance(result, dict)
        self.assertFalse(self.eligible())
        with self.assertRaises(PreviewError):
            preview.enqueue("P0001", 1)

        self.assertIsInstance(static.configure("enable", "P0001"), dict)
        self.assertTrue(self.eligible())

        self.assertIsInstance(static.configure("disable", "P0001"), dict)
        self.assertFalse(self.eligible())
        with self.assertRaises(PreviewError):
            preview.enqueue("P0001", 1)

        self.assertIsInstance(static.configure("remove", "P0001"), dict)
        self.assertFalse(self.eligible())

    def test_stale_confirmation_cannot_restore_previous_recipe_permissions(self):
        shown = static.configure(
            "set", "P0001", install_network="https", auto_preview=True
        )
        disabled = static.configure("disable", "P0001")
        with self.assertRaisesRegex(PreviewError, "已变化"):
            static.configure(
                "set",
                "P0001",
                expected=(self.repo, shown),
                install_network="https",
                auto_preview=True,
            )
        with self.assertRaisesRegex(PreviewError, "已变化"):
            static.configure(
                "set", "P0001", expected=(self.root / "other", disabled), enable=True
            )
        self.assertEqual(static.configure("show", "P0001"), disabled)

    def test_automatic_start_cannot_take_over_a_manual_request(self):
        from bugpilot import worker

        static.configure("set", "P0001", mode="node", auto_preview=True)
        with db.connect() as conn:
            recipe = static.config(conn, "P0001")
            repair = preview._latest_repair(conn, "P0001", 1)
        manual = preview.enqueue("P0001", 1)
        outcome = worker.Outcome(
            result="modified", commits=[f"shop: {self.fix}"], tests=["通过"]
        )
        with (
            patch.object(preview, "wake") as wake,
            patch.object(worker.notify, "enqueue") as notify,
        ):
            for state in (preview.state(), {}):
                with patch.object(preview, "state", return_value=state):
                    worker._start_preview(
                        repair, self.repos, outcome, recipe=recipe, other_preview=False
                    )
            wake.assert_not_called()
            notify.assert_not_called()
        self.assertEqual(preview.enqueue("P0001", 1), manual)

    def test_automatic_start_rechecks_the_confirmed_recipe(self):
        static.configure("set", "P0001", mode="node", auto_preview=True)
        with db.connect() as conn:
            recipe = static.config(conn, "P0001")
            rid = preview._latest_repair(conn, "P0001", 1)["id"]
        static.configure("set", "P0001", mode="node", auto_preview=True, access="lan")
        with self.assertRaisesRegex(PreviewError, "配置已变化"):
            preview.enqueue("P0001", 1, auto_repair_id=rid, expected_recipe=recipe)
        self.assertFalse(preview.state())

    def test_eligible_rejects_multi_repo_and_repo_path_mismatch(self):
        self.configure_enabled()
        self.assertTrue(self.eligible())
        other = self.root / "other"
        other.mkdir()
        vite_tree(other)
        with db.connect() as conn:
            self.assertFalse(
                static.eligible(
                    conn,
                    "P0001",
                    [self.repos[0], {**self.repos[0], "path": str(other)}],
                )
            )
            self.assertFalse(
                static.eligible(conn, "P0001", [{**self.repos[0], "path": str(other)}])
            )
        self.repos[0]["path"] = str(other)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE projects SET repos=? WHERE id='P0001'",
                (json.dumps(self.repos),),
            )
        self.assertFalse(self.eligible())
        with self.assertRaises(PreviewError):
            preview.enqueue("P0001", 1)

    def test_web_slot_keeps_unqualified_actions_when_android_is_enabled(self):
        self.configure_enabled()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,package_name,"
                "command,updated_at) VALUES('P0001','android',1,0,'com.example.app',?,?)",
                (json.dumps(["true"]), db.now()),
            )
        with db.connect() as conn:
            current = preview.view(conn, "P0001", 1, 1, admin=True)
            self.assertEqual((current.kind, current.enabled), ("static", True))
            self.assertEqual([item.platform for item in current.platforms], ["android"])
            for action in ("start_preview", "stop_preview"):
                self.assertIsNone(
                    api._platform(Transition(action=action), current, action)
                )
            selected = api._platform(
                Transition(action="start_preview", platform="android"),
                current,
                "start_preview",
            )
            self.assertEqual(selected.platform, "android")

    def test_stopping_web_slot_keeps_an_android_acceptance_ready(self):
        self.configure_enabled()
        with db.connect(write=True) as conn:
            package = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,"
                "commits,summary) VALUES('P0001',1,'build','building',?,0,?,?,'Android')",
                (
                    db.now(),
                    "bugpilot/bug-P0001-1",
                    json.dumps([f"shop: {self.fix}"]),
                ),
            ).lastrowid
            conn.execute(
                "INSERT INTO build_runs(run_id,platform,origin) VALUES(?,'android','manual')",
                (package,),
            )
            conn.execute(
                "INSERT INTO build_configs(project_id,platform,enabled,auto_build,package_name,"
                "command,updated_at) VALUES('P0001','android',1,0,'com.example.app',?,?)",
                (json.dumps(["true"]), db.now()),
            )
        web = preview.enqueue("P0001", 1)
        preview._mark(web, "ready", url="http://127.0.0.1:19443")
        with db.connect(write=True) as conn:
            conn.execute("UPDATE runs SET result='ready' WHERE id=?", (package,))
            preview.settle(conn, "P0001", 1)
            self.assertEqual(
                conn.execute(
                    "SELECT test_version FROM bugs WHERE project_id='P0001' AND number=1"
                ).fetchone()[0],
                f"Preview run #{web}",
            )
        with (
            TestClient(api.create_app(), base_url="http://localhost") as client,
            patch.object(preview, "stop") as stop,
        ):
            self.assertTrue(
                client.post("/api/login", json={"code": db.admin_identity()[1]}).json()[
                    "admin"
                ]
            )
            response = client.post(
                "/api/projects/P0001/bugs/1/transition",
                json={
                    "action": "stop_preview",
                    "expected_run_id": web,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            stop.assert_called_once()
        self.assertEqual(response.json()["test_version"], f"Android 预览 #{package}")
        with db.connect() as conn:
            self.assertEqual(preview.accepted(conn, "P0001", 1)["id"], package)

    def test_enqueue_selects_static_and_ready_binds_run_without_member_leak(self):
        self.configure_enabled()
        run_id = preview.enqueue("P0001", 1)
        req = preview.request(run_id)
        self.assertEqual(req.kind, "static")
        self.assertEqual(req.fix, self.fix)
        self.assertEqual(req.repo.work_branch, "bugpilot/bug-P0001-1")
        # 单槽与幂等行为沿用现有预览。
        self.assertEqual(preview.enqueue("P0001", 1), run_id)
        with db.connect(write=True) as conn:
            self.add_bug(conn, 2, self.fix)
        with self.assertRaises(PreviewError):
            preview.enqueue("P0001", 2)

        with db.connect() as conn:
            starting = preview.view(conn, "P0001", 1, 5, admin=False)
            self.assertEqual(starting.kind, "static")
            self.assertEqual(starting.status, "starting")

        url = "http://127.0.0.1:19443"
        preview._mark(run_id, "ready", url=url)
        preview._save(preview._root(), status="ready", url=url, commit=self.fix)
        with (
            patch.object(preview, "_supervisor_alive", return_value=True),
            db.connect() as conn,
        ):
            bug = conn.execute(
                "SELECT status,test_version FROM bugs WHERE project_id='P0001' AND number=1"
            ).fetchone()
            self.assertEqual(bug["status"], "retest")
            self.assertEqual(bug["test_version"], f"Preview run #{run_id}")
            self.assertEqual(preview.accepted(conn, "P0001", 1)["id"], run_id)
            member = preview.view(conn, "P0001", 1, 5, admin=False)
            other = preview.view(conn, "P0001", 1, 6, admin=False)
            admin = preview.view(conn, "P0001", 1, 1, admin=True)
            self.assertEqual(member.kind, "static")
            self.assertEqual(other.kind, "static")
            self.assertEqual(admin.kind, "static")
            self.assertEqual(member.status, "ready")
            self.assertEqual(admin.status, "ready")
            self.assertEqual(admin.url, url)
            self.assertEqual(member.url, "")
            self.assertEqual(other.url, "")
            self.assertEqual(member.login_code, "")
            self.assertEqual(other.login_code, "")
            self.assertEqual(admin.login_code, "")
            self.assertEqual(admin.acceptance_run_id, run_id)
            summaries = conn.execute("SELECT summary FROM runs").fetchall()
            events = conn.execute("SELECT text FROM events").fetchall()
            self.assertFalse(any(url in row[0] for row in [*summaries, *events]))
        with db.connect() as conn:
            self.assertFalse(preview.view(conn, "P0001", 1, 1, admin=True).url)

    def test_build_without_cached_dependencies_fails_before_running_a_process(self):
        source = self.root / "snapshot"
        vite_tree(source)
        output = self.root / "output"
        session = self.root / "session"
        with (
            patch.object(
                static,
                "_resolve_node",
                return_value=(Path("node"), Path("npm"), "24.20.0"),
            ),
            patch.object(static.shared, "run_logged") as command,
        ):
            with self.assertRaisesRegex(PreviewError, "缺少已有的 npm 安装缓存"):
                static.build(
                    source,
                    output,
                    session,
                    self.root / "build.log",
                    [],
                    cancel=lambda: False,
                    on_start=lambda _: None,
                )
        command.assert_not_called()
        self.assertFalse(output.exists())
        self.assertFalse(source.exists())

    def test_changed_repair_commit_invalidates_static_preview_binding(self):
        self.configure_enabled()
        run_id = preview.enqueue("P0001", 1)
        preview._mark(run_id, "ready", url="http://127.0.0.1:19443")
        with db.connect() as conn:
            self.assertEqual(preview.accepted(conn, "P0001", 1)["id"], run_id)

        (self.work / "src/main.js").write_text(
            "import { createApp } from 'vue'\ncreateApp({ fixed: 2 }).mount('#app')\n"
        )
        git(self.work, "add", ".")
        git(self.work, "commit", "-qm", "Second fix")
        changed = git(self.work, "rev-parse", "HEAD")
        self.assertNotEqual(changed, self.fix)
        with db.connect(write=True) as conn:
            self.add_repair(conn, 1, changed)
            conn.execute(
                "UPDATE bugs SET status='modified',test_version='' WHERE project_id='P0001' AND number=1"
            )
        with db.connect() as conn:
            self.assertIsNone(preview.accepted(conn, "P0001", 1))
            view = preview.view(conn, "P0001", 1, 1, admin=True)
            self.assertEqual(view.kind, "static")
            self.assertEqual(view.commit, changed)
            self.assertIsNone(view.acceptance_run_id)

    def test_caddy_config_is_loopback_only_and_rejects_other_hosts(self):
        dist = self.root / "dist"
        dist.mkdir()
        token = "static-preview-token-abc123"
        config = static.caddy_config(dist, 19443, token, self.fix)
        self.assertIn("http://127.0.0.1:19443", config)
        self.assertIn("bind 127.0.0.1", config)
        self.assertIn(str(dist), config)
        self.assertIn("file_server", config)
        self.assertNotIn("reverse_proxy", config)
        self.assertIn(token, config)
        self.assertIn(self.fix, config)
        self.assertIn("Content-Security-Policy", config)
        self.assertIn("connect-src 'none'", config)
        self.assertIn("respond 421", config)
        for forbidden in (
            "0.0.0.0",
            "private_ranges",
            "remote_ip",
            "192.168.",
            "https://",
        ):
            self.assertNotIn(forbidden, config)
        self.assertIsNone(
            re.search(r"\b(?:10\.\d+|172\.(?:1[6-9]|2\d|3[01])\.)", config)
        )
        for line in config.splitlines():
            if "bind" in line.split():
                self.assertIn("127.0.0.1", line)
        with self.assertRaises(PreviewError):
            static.caddy_config(dist, 0, token, self.fix)
        with self.assertRaises(PreviewError):
            static.caddy_config(dist, 65536, token, self.fix)

    def test_static_preview_json_ok_and_guards_repo_addition_and_project_removal(self):
        from bugpilot import projects

        info = static.configure("set", "P0001")
        self.assertTrue(info["ok"])
        enabled_info = static.configure("enable", "P0001")
        self.assertTrue(enabled_info["ok"])

        other = self.root / "other-vite"
        other.mkdir()
        vite_tree(other)
        git(other, "init", "-q", "-b", "develop")
        git(other, "add", ".")
        git(other, "commit", "-qm", "Baseline")
        with self.assertRaisesRegex(ValueError, "已启用静态预览的项目不能新增关联仓库"):
            projects.register(
                self.repo, [other], allow_model_data=True, allow_shared_repo=True
            )

        run_id = preview.enqueue("P0001", 1)
        with db.connect(write=True) as conn:
            with self.assertRaisesRegex(ValueError, "正在启动的隔离预览"):
                projects.ensure_idle(conn, "P0001")
            with self.assertRaisesRegex(ValueError, "正在启动的隔离预览"):
                projects.remove(conn, "P0001")
        preview._mark(run_id, "ready", url="http://127.0.0.1:19443")
        with db.connect(write=True) as conn:
            projects.ensure_idle(conn, "P0001")
            with self.assertRaisesRegex(ValueError, "正在运行的隔离预览"):
                projects.remove(conn, "P0001")
        preview._mark(run_id, "stopped")
        with db.connect(write=True) as conn:
            projects.remove(conn, "P0001")
            self.assertEqual(db.setting(conn, "static_preview:P0001"), "")

    def test_detect_recipe_covers_static_html_script_direct_react_astro_and_subdir(
        self,
    ):
        # 1. Pure static HTML with build.sh outputting to dist/sites
        site_script = self.root / "site-script"
        site_script.mkdir()
        (site_script / "index.html").write_text("<!doctype html><h1>Hello</h1>\n")
        (site_script / "build.sh").write_text(
            '#!/usr/bin/env bash\nSCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            'DIST_ROOT="$SCRIPT_DIR/dist"\nPUBLISH_DIR="$DIST_ROOT/sites"\n'
            'mkdir -p "$PUBLISH_DIR"\ncp "$SCRIPT_DIR/index.html" "$PUBLISH_DIR/"\n'
        )
        recipe = static.detect_recipe(site_script)
        self.assertIsNotNone(recipe)
        self.assertEqual(recipe["mode"], "script")
        self.assertEqual(recipe["script"], "build.sh")
        self.assertEqual(recipe["dist"], "dist/sites")
        self.assertFalse(recipe["spa"])

        # 2. Pure static HTML without build.sh -> direct mode
        site_direct = self.root / "site-direct"
        site_direct.mkdir()
        (site_direct / "index.html").write_text("<!doctype html><h1>Direct</h1>\n")
        direct_recipe = static.detect_recipe(site_direct)
        self.assertEqual(direct_recipe["mode"], "direct")
        self.assertEqual(direct_recipe["dist"], ".")
        self.assertFalse(direct_recipe["spa"])

        # 3. Full-stack repo with React/Vite under web/
        fullstack = self.root / "fullstack"
        (fullstack / "web").mkdir(parents=True)
        (fullstack / "web/package.json").write_text(
            json.dumps(
                {
                    "name": "web-client",
                    "scripts": {"build": "tsc && vite build"},
                    "dependencies": {"react": "^19.0.0"},
                    "devDependencies": {"vite": "^7.0.0"},
                }
            )
        )
        sub_recipe = static.detect_recipe(fullstack)
        self.assertEqual(sub_recipe["mode"], "node")
        self.assertEqual(sub_recipe["dir"], "web")
        self.assertEqual(sub_recipe["script"], "build")
        self.assertEqual(sub_recipe["dist"], "dist")
        self.assertEqual(sub_recipe["stack"], "react")

        # 4. Flutter repo with web/index.html is NOT misclassified as static-html
        flutter_repo = self.root / "flutter-app"
        (flutter_repo / "web").mkdir(parents=True)
        (flutter_repo / "pubspec.yaml").write_text(
            "name: app\ndependencies:\n  flutter:\n    sdk: flutter\n"
        )
        (flutter_repo / "web/index.html").write_text("<!doctype html>\n")
        self.assertIsNone(static.detect_recipe(flutter_repo))

        # 5. uni-app without build:h5 is skipped; with build:h5 is detected
        uni = self.root / "uni-repo"
        uni.mkdir()
        (uni / "package.json").write_text(
            json.dumps(
                {
                    "name": "mini",
                    "scripts": {"build:mp-weixin": "uni build -p mp-weixin"},
                    "dependencies": {"@dcloudio/uni-app": "^3.0.0"},
                }
            )
        )
        self.assertIsNone(static.detect_recipe(uni))
        (uni / "package.json").write_text(
            json.dumps(
                {
                    "name": "mini",
                    "scripts": {
                        "build:mp-weixin": "uni build -p mp-weixin",
                        "build:h5": "uni build",
                    },
                    "dependencies": {"@dcloudio/uni-app": "^3.0.0"},
                }
            )
        )
        uni_recipe = static.detect_recipe(uni)
        self.assertEqual(uni_recipe["script"], "build:h5")
        self.assertEqual(uni_recipe["dist"], "dist/build/h5")

    def test_next_recipe_requires_static_export_even_with_a_start_script(self):
        site = self.root / "next"
        site.mkdir()
        (site / "package.json").write_text(
            json.dumps(
                {
                    "scripts": {"build": "next build", "start": "next start"},
                    "dependencies": {"next": "15.0.0"},
                }
            )
        )
        config = site / "next.config.mjs"
        config.write_text("export default { output: 'standalone' }")
        self.assertIsNone(static.detect_recipe(site))
        config.write_text("export default { output: 'export' }")
        recipe = static.detect_recipe(site)
        self.assertEqual((recipe["script"], recipe["dist"]), ("build", "out"))
        self.assertFalse(recipe["spa"])

    def test_npm_recipe_needs_one_unambiguous_package_lock(self):
        recipe = static.detect_recipe(self.repo)
        self.assertTrue(recipe["node_lock_supported"])
        self.assertTrue(recipe["legacy_vite"])
        for other in ("pnpm-lock.yaml", "yarn.lock", "npm-shrinkwrap.json"):
            with self.subTest(other=other):
                (self.repo / other).touch()
                recipe = static.detect_recipe(self.repo)
                self.assertFalse(recipe["node_lock_supported"])
                self.assertFalse(recipe["legacy_vite"])
                (self.repo / other).unlink()
        (self.repo / "package-lock.json").rename(self.repo / "npm-shrinkwrap.json")
        recipe = static.detect_recipe(self.repo)
        self.assertFalse(recipe["node_lock_supported"])
        self.assertFalse(recipe["legacy_vite"])

    def test_non_npm_projects_can_use_an_explicit_offline_export_script(self):
        (self.repo / "package-lock.json").unlink()
        (self.repo / "build.sh").write_text(
            "set -eu\nmkdir dist\ncp index.html dist/\n"
        )
        for manager, lock in (("pnpm", "pnpm-lock.yaml"), ("yarn", "yarn.lock")):
            with self.subTest(manager=manager):
                (self.repo / lock).touch()
                recipe = static.detect_recipe(self.repo)
                self.assertEqual(recipe["lock"], manager)
                self.assertFalse(recipe["node_lock_supported"])
                self.assertFalse(recipe["legacy_vite"])
                static.configure("set", "P0001", mode="script", script="build.sh")
                with db.connect() as conn:
                    config = static.config(conn, "P0001")
                self.assertEqual(config["install_network"], "none")
                self.assertEqual(config["build_network"], "none")
                source = self.root / "snapshot"
                shutil.copytree(
                    self.repo, source, ignore=shutil.ignore_patterns(".git")
                )
                dist = self.root / manager
                static.build(
                    source,
                    dist,
                    self.root / "session",
                    self.root / "export.log",
                    [],
                    cancel=lambda: False,
                    on_start=lambda _: None,
                    config=config,
                )
                self.assertEqual([p.name for p in dist.iterdir()], ["index.html"])
                (self.repo / lock).unlink()

    def test_workspace_checks_both_root_dependencies_and_child_package_controls(self):
        source = self.root / "snapshot"
        web = source / "web"
        for scripts in (None, {"build": "npm run build --workspace web"}):
            for file, content, valid in (
                ("web/.npmrc", "save-exact=true", True),
                ("web/.npmrc", "registry=https://example.invalid/", False),
                ("web/pnpm-lock.yaml", "", False),
                ("web/yarn.lock", "", False),
                ("web/npm-shrinkwrap.json", "", False),
                ("web/.pnpmfile.cjs", "", False),
                ("web/package.json", {"packageManager": "pnpm@10.0.0"}, False),
                ("package.json", {"packageManager": "yarn@4.0.0"}, False),
                ("package-lock.json", {"resolved": "https://example.invalid/x"}, False),
                ("package-lock.json", {"link": True, "resolved": "../web"}, False),
            ):
                with self.subTest(scripts=scripts, file=file, content=content):
                    vite_tree(web)
                    (web / "package-lock.json").unlink()
                    root_package = {"workspaces": ["web"]}
                    if scripts:
                        root_package["scripts"] = scripts
                    (source / "package.json").write_text(json.dumps(root_package))
                    entry = (
                        content
                        if file == "package-lock.json"
                        else {"link": True, "resolved": "web"}
                    )
                    (source / "package-lock.json").write_text(
                        json.dumps(
                            {
                                "lockfileVersion": 3,
                                "packages": {"node_modules/shop": entry},
                            }
                        )
                    )
                    path = source / file
                    if path.name == "package.json":
                        path.write_text(
                            json.dumps(json.loads(path.read_text()) | content)
                        )
                    elif isinstance(content, str):
                        path.write_text(content)
                    recipe = static.detect_recipe(source)
                    if valid:
                        self.assertTrue(recipe["node_lock_supported"])
                    elif path.name in (
                        "package.json",
                        "pnpm-lock.yaml",
                        "yarn.lock",
                        "npm-shrinkwrap.json",
                    ):
                        self.assertFalse(recipe["node_lock_supported"])
                    # Stop at toolchain resolution so a regression never invokes npm.
                    with (
                        patch.object(
                            static,
                            "_resolve_node_flexible",
                            side_effect=RuntimeError("node"),
                        ) as resolve,
                        self.assertRaises(RuntimeError if valid else PreviewError),
                    ):
                        static.build(
                            source,
                            self.root / "dist",
                            self.root / "session",
                            self.root / "build.log",
                            [],
                            cancel=lambda: False,
                            on_start=lambda _: None,
                            config=recipe,
                        )
                    self.assertEqual(resolve.called, valid)
                    self.assertFalse(source.exists())

    def test_root_lock_cannot_skip_an_intermediate_package_manager(self):
        source = self.root / "snapshot"
        web = source / "apps/web"
        for name, contents in (
            ("package.json", '{"packageManager":"pnpm@10.0.0"}'),
            ("yarn.lock", ""),
            (".npmrc", "script-shell=/bin/sh"),
        ):
            with self.subTest(name=name):
                vite_tree(web)
                (web / "package-lock.json").unlink()
                (web.parent / name).write_text(contents)
                (source / "package.json").write_text('{"workspaces":["apps/web"]}')
                (source / "package-lock.json").write_text(
                    '{"lockfileVersion":3,"packages":{}}'
                )
                with (
                    patch.object(static, "_resolve_node_flexible") as resolve,
                    self.assertRaisesRegex(
                        PreviewError, "packageManager|独立锁文件|配置或钩子"
                    ),
                ):
                    static.build(
                        source,
                        self.root / "dist",
                        self.root / "session",
                        self.root / "build.log",
                        [],
                        cancel=lambda: False,
                        on_start=lambda _: None,
                        config={
                            "mode": "node",
                            "dir": "apps/web",
                            "script": "build",
                            "dist": "dist",
                        },
                    )
                resolve.assert_not_called()

    def test_npm_install_and_build_stay_in_the_validated_workspace(self):
        (self.root / "cache/npm/_cacache").mkdir(parents=True)
        source = self.root / "snapshot"
        web = source / "web"
        tools = (self.root / "bin/node", self.root / "bin/npm", "24.20.0")

        def run_step(_log, _label, argv, cwd, *_args, **_kwargs):
            if "run" in argv:
                (cwd / "dist").mkdir()
                (cwd / "dist/index.html").write_text("export")

        for independent, network in ((False, "none"), (True, "none"), (True, "https")):
            with self.subTest(independent=independent, network=network):
                vite_tree(web)
                if not independent:
                    (web / "package-lock.json").unlink()
                (source / "package.json").write_text('{"workspaces":["web"]}')
                (source / "package-lock.json").write_text(
                    '{"lockfileVersion":3,"packages":'
                    '{"node_modules/shop":{"link":true,"resolved":"web"}}}'
                )
                config = static.detect_recipe(source)
                config.update(install_network=network, build_network="none")
                with (
                    patch.object(static, "_resolve_node_flexible", return_value=tools),
                    patch.object(static, "_run_step", side_effect=run_step) as steps,
                ):
                    static.build(
                        source,
                        self.root / f"dist-{independent}-{network}",
                        self.root / "session",
                        self.root / "build.log",
                        [],
                        cancel=lambda: False,
                        on_start=lambda _: None,
                        config=config,
                    )
                install, build = steps.call_args_list
                self.assertEqual(install.args[3], web if independent else source)
                self.assertEqual(build.args[3], web)
                self.assertEqual("--offline" in install.args[2], network == "none")
                self.assertEqual(build.args[2][-2:], ["run", "build"])
                for step, command in ((install, "ci"), (build, "run")):
                    argv = step.args[2]
                    self.assertIn(command, argv)
                    if independent:
                        self.assertIn("--prefix", argv)
                        self.assertEqual(Path(argv[argv.index("--prefix") + 1]), web)
                    else:
                        self.assertNotIn("--prefix", argv)

    def test_build_direct_and_script_modes_and_refuse_tampered_script(self):
        # 1. Direct mode copies static assets and skips repo metadata/scripts
        src_direct = self.root / "snap-direct"
        (src_direct / "assets").mkdir(parents=True)
        (src_direct / "docs").mkdir()
        (src_direct / "index.html").write_text("<!doctype html><h1>OK</h1>\n")
        (src_direct / "assets/app.js").write_text("console.log(1)\n")
        (src_direct / "AGENTS.md").write_text("secret rules\n")
        (src_direct / "docs/note.md").write_text("doc\n")
        out_direct = self.root / "out-direct"
        sess_direct = self.root / "sess-direct"
        log_direct = self.root / "direct.log"
        static.build(
            src_direct,
            out_direct,
            sess_direct,
            log_direct,
            [],
            cancel=lambda: False,
            on_start=lambda _: None,
            config={
                "mode": "direct",
                "dir": ".",
                "script": "",
                "dist": ".",
                "install_network": "none",
                "build_network": "none",
                "access": "lan",
                "spa": False,
                "csp_mode": "standard",
                "node": "",
                "restore": [],
                "watch": [],
                "legacy": False,
            },
        )
        self.assertTrue((out_direct / "index.html").is_file())
        self.assertTrue((out_direct / "assets/app.js").is_file())
        self.assertFalse((out_direct / "AGENTS.md").exists())
        self.assertFalse((out_direct / "docs").exists())

        # 2. Script mode executes ./build.sh in offline Seatbelt sandbox and publishes dist/sites
        script_repo = self.root / "script-site"
        (script_repo / "assets").mkdir(parents=True)
        (script_repo / "index.html").write_text("<!doctype html><h1>V1</h1>\n")
        (script_repo / "assets/style.css").write_text("body{color:black}\n")
        (script_repo / "build.sh").write_text(
            "#!/usr/bin/env bash\nset -euo pipefail\n"
            'SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"\n'
            'rm -rf "$SCRIPT_DIR/dist"\nmkdir -p "$SCRIPT_DIR/dist/sites"\n'
            'cp "$SCRIPT_DIR/index.html" "$SCRIPT_DIR/dist/sites/"\n'
            'cp -R "$SCRIPT_DIR/assets" "$SCRIPT_DIR/dist/sites/"\n'
        )
        (script_repo / "build.sh").chmod(0o755)
        git(script_repo, "init", "-q", "-b", "main")
        git(script_repo, "add", ".")
        git(script_repo, "commit", "-qm", "Init")
        (script_repo / "index.html").write_text("<!doctype html><h1>V2</h1>\n")
        git(script_repo, "add", "index.html")
        git(script_repo, "commit", "-qm", "Update index")
        good_fix = git(script_repo, "rev-parse", "HEAD")

        src_script = self.root / "snap-script"
        shutil.copytree(script_repo, src_script, ignore=shutil.ignore_patterns(".git"))
        out_script = self.root / "out-script"
        sess_script = self.root / "sess-script"
        log_script = self.root / "script.log"
        script_cfg = {
            "mode": "script",
            "dir": ".",
            "script": "build.sh",
            "dist": "dist/sites",
            "install_network": "none",
            "build_network": "none",
            "access": "lan",
            "spa": False,
            "csp_mode": "standard",
            "node": "",
            "restore": [],
            "watch": [],
            "legacy": False,
        }
        static.build(
            src_script,
            out_script,
            sess_script,
            log_script,
            [str(script_repo)],
            cancel=lambda: False,
            on_start=lambda _: None,
            config=script_cfg,
            repo_source=script_repo,
            fix=good_fix,
        )
        self.assertIn("V2", (out_script / "index.html").read_text())
        self.assertTrue((out_script / "assets/style.css").is_file())

        # 3. Repair commit modifying build.sh is refused before running script
        (script_repo / "build.sh").write_text("#!/usr/bin/env bash\necho hacked\n")
        git(script_repo, "add", "build.sh")
        git(script_repo, "commit", "-qm", "Tamper build.sh")
        bad_fix = git(script_repo, "rev-parse", "HEAD")
        src_bad = self.root / "snap-bad"
        shutil.copytree(script_repo, src_bad, ignore=shutil.ignore_patterns(".git"))
        with self.assertRaisesRegex(PreviewError, "改动了构建脚本"):
            static.build(
                src_bad,
                self.root / "out-bad",
                self.root / "sess-bad",
                self.root / "bad.log",
                [str(script_repo)],
                cancel=lambda: False,
                on_start=lambda _: None,
                config=script_cfg,
                repo_source=script_repo,
                fix=bad_fix,
            )

    def test_lan_static_preview_caddy_config_view_qr_and_web_settings(self):
        dist = self.root / "dist-lan"
        dist.mkdir()
        lan_cfg = static.caddy_config(
            dist,
            19443,
            "token-lan-1",
            self.fix,
            access="lan",
            lan_ip="192.168.1.50",
            spa=False,
            csp_mode="standard",
        )
        self.assertIn("https://192.168.1.50:19443, https://127.0.0.1:19443", lan_cfg)
        self.assertIn("bind 127.0.0.1 192.168.1.50", lan_cfg)
        self.assertIn("remote_ip private_ranges 127.0.0.0/8 ::1", lan_cfg)
        self.assertIn("try_files {path} {path}/index.html =404", lan_cfg)
        self.assertIn("file_server", lan_cfg)
        self.assertNotIn("reverse_proxy", lan_cfg)
        self.assertIn("img-src 'self' https: data: blob:", lan_cfg)

        info = static.configure(
            "set",
            "P0001",
            mode="node",
            project_dir=".",
            script="build",
            dist="dist",
            access="lan",
            enable=True,
            auto_preview=False,
            watch=["src"],
        )
        self.assertTrue(info["enabled"])
        self.assertEqual(info["access"], "lan")
        self.assertEqual(info["watch"], ["src"])

        # Web settings API can toggle enabled and auto_preview
        with TestClient(api.create_app(), base_url="http://localhost") as client:
            self.assertTrue(
                client.post("/api/login", json={"code": db.admin_identity()[1]}).json()[
                    "admin"
                ]
            )
            res = client.patch(
                "/api/projects/P0001",
                json={"static_preview_auto_preview": True},
            )
            self.assertEqual(res.status_code, 200, res.text)
            proj_data = res.json()
            self.assertTrue(proj_data["static_preview"]["enabled"])
            self.assertTrue(proj_data["static_preview"]["auto_preview"])
            self.assertEqual(proj_data["static_preview"]["access"], "lan")

            with db.connect() as conn:
                ok_auto, reason = static.should_auto_preview(
                    conn, "P0001", self.repos, self.fix
                )
                self.assertTrue(ok_auto)
                self.assertEqual(reason, "")

            # Enqueue and mark LAN static preview ready -> member & admin both see URL and QR PNG
            run_id = preview.enqueue("P0001", 1)
            url = "https://192.168.1.50:19443"
            preview._mark(run_id, "ready", url=url)
            preview._save(
                preview._root(),
                status="ready",
                url=url,
                access="lan",
                commit=self.fix,
            )
            with patch.object(preview, "_supervisor_alive", return_value=True):
                with db.connect() as conn:
                    member_view = preview.view(conn, "P0001", 1, 5, admin=False)
                    admin_view = preview.view(conn, "P0001", 1, 1, admin=True)
                    self.assertEqual(member_view.access, "lan")
                    self.assertEqual(member_view.url, url)
                    self.assertEqual(
                        member_view.qr_url,
                        f"/api/projects/P0001/runs/{run_id}/preview/qr.png",
                    )
                    self.assertEqual(admin_view.url, url)
                qr_resp = client.get(
                    f"/api/projects/P0001/runs/{run_id}/preview/qr.png"
                )
                self.assertEqual(qr_resp.status_code, 200)
                self.assertTrue(qr_resp.content.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_project_preview_shows_only_static_for_static_repo_and_runs_main_branch(
        self,
    ):
        # 1. Pure static site (before binding) recommends only static, never unrelated mobile platforms
        site_repo = self.root / "pure-site"
        site_repo.mkdir()
        (site_repo / "index.html").write_text("<!doctype html><h1>Hello</h1>\n")
        git(site_repo, "init", "-q", "-b", "main")
        git(site_repo, "add", ".")
        git(site_repo, "commit", "-qm", "Init site")
        head = git(site_repo, "rev-parse", "HEAD")

        # Non-matching plain repo (e.g. backend CLI) returns empty platforms instead of 3 mobile stubs
        plain_repo = self.root / "plain-cli"
        plain_repo.mkdir()
        (plain_repo / "README.md").write_text("# CLI\n")
        git(plain_repo, "init", "-q", "-b", "main")
        git(plain_repo, "add", ".")
        git(plain_repo, "commit", "-qm", "Init cli")

        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos) VALUES('P0002','pure-site',?,'lan',1,?)",
                (
                    str(site_repo),
                    json.dumps(
                        [
                            {
                                "name": "pure-site",
                                "path": str(site_repo),
                                "branch": "main",
                                "stack": "static-html",
                                "managers": [],
                                "verify": "agent",
                                "checks": [],
                                "guides": [],
                                "blockers": [],
                            }
                        ]
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO projects(id,name,root,access,enabled,repos) VALUES('P0003','plain-cli',?,'lan',1,?)",
                (
                    str(plain_repo),
                    json.dumps(
                        [
                            {
                                "name": "plain-cli",
                                "path": str(plain_repo),
                                "branch": "main",
                                "stack": "",
                                "managers": [],
                                "verify": "agent",
                                "checks": [],
                                "guides": [],
                                "blockers": [],
                            }
                        ]
                    ),
                ),
            )
            member_code = "member-secret-code-123"
            uid = conn.execute(
                "INSERT INTO users(name,email,admin,code_hash,code) VALUES('成员','',0,?,?)",
                (db.digest(member_code), member_code),
            ).lastrowid
            conn.execute(
                "INSERT INTO members(project_id,user_id) VALUES('P0002',?)", (uid,)
            )

        with TestClient(api.create_app(), base_url="http://localhost") as client:
            self.assertTrue(
                client.post("/api/login", json={"code": db.admin_identity()[1]}).json()[
                    "admin"
                ]
            )
            unconfigured = client.get("/api/projects/P0002/preview").json()
            self.assertEqual(
                [p["platform"] for p in unconfigured["platforms"]], ["static"]
            )
            self.assertFalse(unconfigured["platforms"][0]["configured"])
            self.assertEqual(
                client.get("/api/projects/P0003/preview").json()["platforms"], []
            )

            # 2. Configure and enable LAN static preview for P0002 and P0001 before starting
            static.configure(
                "set",
                "P0002",
                mode="direct",
                project_dir=".",
                dist=".",
                access="lan",
                enable=True,
                auto_preview=False,
            )
            static.configure(
                "set",
                "P0001",
                mode="node",
                project_dir=".",
                script="build",
                dist="dist",
                access="lan",
                enable=True,
            )
            p1_head = client.get("/api/projects/P0001/preview").json()["commit"]
            with (
                patch.object(preview, "wake") as wake_mock,
                patch.object(preview, "stop") as stop_mock,
            ):
                started = client.post(
                    "/api/projects/P0002/preview",
                    json={
                        "action": "start",
                        "platform": "static",
                        "expected_run_id": None,
                        "expected_commit": head,
                    },
                )
                self.assertEqual(started.status_code, 200, started.text)
                entry = started.json()["platforms"][0]
                self.assertEqual(entry["platform"], "static")
                self.assertEqual(entry["status"], "building")
                self.assertEqual(entry["branch"], "main")
                self.assertEqual(entry["commit"], head)
                run_id = entry["run_id"]
                wake_mock.assert_called_once_with(run_id)

                # Slot conflict (Option A): another project cannot steal the busy Web slot
                conflict = client.post(
                    "/api/projects/P0001/preview",
                    json={
                        "action": "start",
                        "platform": "static",
                        "expected_run_id": None,
                        "expected_commit": p1_head,
                    },
                )
                self.assertEqual(conflict.status_code, 409)
                self.assertIn("已有预览", conflict.text)

                # Mark ready: LAN preview is visible to members with QR URL, loopback is hidden from members
                lan_url = "https://192.168.1.50:19444"
                preview._mark(run_id, "ready", url=lan_url)
                preview._save(
                    preview._root(),
                    status="ready",
                    url=lan_url,
                    access="lan",
                    commit=head,
                )
                with patch.object(preview, "_supervisor_alive", return_value=True):
                    running_conflict = client.post(
                        "/api/projects/P0001/preview",
                        json={
                            "action": "start",
                            "platform": "static",
                            "expected_run_id": None,
                            "expected_commit": p1_head,
                        },
                    )
                    self.assertEqual(running_conflict.status_code, 409)
                    self.assertIn("已有预览正在运行", running_conflict.text)
                    with db.connect() as conn:
                        p2_row = conn.execute(
                            "SELECT * FROM projects WHERE id='P0002'"
                        ).fetchone()
                        member_lan = preview.project_view(conn, p2_row, admin=False)
                        self.assertEqual(len(member_lan.platforms), 1)
                        self.assertEqual(member_lan.platforms[0].static.url, lan_url)
                        self.assertEqual(
                            member_lan.platforms[0].static.qr_url,
                            f"/api/projects/P0002/runs/{run_id}/preview/qr.png",
                        )
                        progress = preview.project_view(
                            conn, p2_row, admin=False, include_progress=True
                        )
                        self.assertTrue(progress.platforms[0].can_view_log)
                        self.assertEqual(progress.platforms[0].static.dist, "")
                    preview._save(
                        preview._root(),
                        status="ready",
                        url="http://127.0.0.1:19444",
                        access="loopback",
                        commit=head,
                    )
                    with db.connect() as conn:
                        p2_row = conn.execute(
                            "SELECT * FROM projects WHERE id='P0002'"
                        ).fetchone()
                        member_local = preview.project_view(conn, p2_row, admin=False)
                        admin_local = preview.project_view(conn, p2_row, admin=True)
                        self.assertEqual(member_local.platforms, [])
                        self.assertEqual(
                            preview.project_view(
                                conn, p2_row, admin=False, include_progress=True
                            ).platforms,
                            [],
                        )
                        self.assertEqual(
                            admin_local.platforms[0].static.url,
                            "http://127.0.0.1:19444",
                        )

                    # Stop clears running status and dispatches stop with expected_run_id
                    stopped = client.post(
                        "/api/projects/P0002/preview",
                        json={
                            "action": "stop",
                            "platform": "static",
                            "expected_run_id": run_id,
                        },
                    )
                    self.assertEqual(stopped.status_code, 200, stopped.text)
                    self.assertEqual(
                        stopped.json()["platforms"][0]["status"], "stopped"
                    )
                    stop_mock.assert_called_once_with(expected_run_id=run_id)

        # 3. Legacy runs table without 'preview' in CHECK constraint migrates cleanly on db.setup()
        with db.connect(write=True) as conn:
            conn.execute("PRAGMA foreign_keys=OFF")
            old_sql = db._runs_table("runs_legacy", if_not_exists=False).replace(
                "stage IN ('wechat','build','preview')",
                "stage IN ('wechat','build')",
            )
            conn.execute(old_sql)
            conn.execute(
                "INSERT INTO runs_legacy SELECT * FROM runs WHERE number IS NOT NULL"
            )
            conn.execute("DROP TABLE runs")
            conn.execute("ALTER TABLE runs_legacy RENAME TO runs")
        db.setup()
        with db.connect() as conn:
            ddl = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='runs'"
            ).fetchone()[0]
            self.assertIn("stage IN ('wechat','build','preview')", ddl)


if __name__ == "__main__":
    unittest.main()
