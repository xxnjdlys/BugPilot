"""Static previews: disabled-by-default registration, single-repo enrollment, slot and
acceptance binding, member-safe views, and loopback-only Caddy config.

Everything uses a temporary data root, a temporary Git repository and a small Vue/Vite
fixture. No build command, model request or real project is touched."""

import json
import os
from pathlib import Path
import re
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
                "INSERT INTO users VALUES(5,'YDS','yds@example.invalid',0,?,?)",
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
            "VALUES('P0001',?,5,'YDS',?,0,'web','Mac','0.1.1','步骤','期望','',?,?,?)",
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


if __name__ == "__main__":
    unittest.main()
