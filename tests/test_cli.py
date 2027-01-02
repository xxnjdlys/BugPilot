import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
import qrcode
from PIL import Image, ImageChops

import pi_stub
from bugpilot import db, projects, site
import bugpilot.__main__
from bugpilot.__main__ import main
from bugpilot.cli import diagnostics
from bugpilot.models import Cloudflare


class StorageReportTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "data"
        self.home.mkdir(mode=0o700)
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "BUGPILOT_HOME": str(self.home),
                    "BUGPILOT_CACHE": str(self.root / "cache"),
                    "BUGPILOT_PREVIEWS": str(self.root / "previews"),
                    "BUGPILOT_WORKTREES": str(self.root / "worktrees"),
                },
            )
        )

    def test_storage_reports_only_metadata_and_never_follows_links(self):
        secret = b"private-data-not-for-output"
        for name in (
            "bugpilot.sqlite3",
            "bugpilot.sqlite3-wal",
            "site.token",
            "caddy/Caddyfile",
            "caddy/data/private.key",
            "attachments/private-file",
            "backups/version/bugpilot.sqlite3",
            "backups/version/manifest.json",
            "backups/version/probe/bugpilot.sqlite3",
        ):
            file = self.home / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(secret)
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "private-file").write_bytes(secret)
        (self.root / "cache").symlink_to(outside)
        (self.home / "backups/link").symlink_to(outside)
        (self.home / "attachments/link").symlink_to(outside / "private-file")
        (self.home / "attachments/hard-link").hardlink_to(outside / "private-file")
        (self.home / "certs").symlink_to(outside)
        (self.home / "site.toml").symlink_to(outside / "private-file")
        os.mkfifo(self.home / "attachments/pipe")
        os.environ["BUGPILOT_PREVIEWS"] = str(self.root / "cache" / "nested")
        (outside / "nested").mkdir()
        (outside / "nested" / "private-file").write_bytes(secret)

        with patch("os.open", wraps=os.open) as opened:
            storage = diagnostics._storage_report()
        for call in opened.call_args_list:
            self.assertTrue(call.args[1] & os.O_DIRECTORY)
            self.assertTrue(call.args[1] & os.O_NOFOLLOW)
        usage = storage["usage"]
        self.assertEqual(
            usage["database"], {"bytes": 2 * len(secret), "partial": False}
        )
        self.assertEqual(usage["backups"]["database_snapshots"], 1)
        for key, count in (
            ("backups", 3),
            ("attachments", 1),
            ("certificates", 1),
            ("configuration", 2),
            ("cache", 0),
            ("previews", 0),
        ):
            self.assertTrue(usage[key]["partial"], key)
            self.assertEqual(usage[key]["bytes"], count * len(secret), key)
        self.assertEqual(usage["worktrees"], {"bytes": 0, "partial": False})
        self.assertFalse((self.root / "worktrees").exists())
        for value in (str(self.root), secret.decode(), "private-file", "site.token"):
            self.assertNotIn(value, json.dumps(storage))

    def test_storage_limits_apply_to_each_category_and_io_errors_are_partial(self):
        logs = self.home / "logs"
        logs.mkdir()
        for i in range(5):
            (logs / str(i)).write_bytes(b"x")
        deep = self.home / "attachments" / "one" / "two"
        deep.mkdir(parents=True)
        (deep / "file").write_bytes(b"hidden")
        with (
            patch.object(diagnostics, "_STORAGE_ENTRIES", 3),
            patch.object(diagnostics, "_STORAGE_DEPTH", 2),
            patch("os.fstatvfs", side_effect=PermissionError),
        ):
            storage = diagnostics._storage_report()
        self.assertIsNone(storage["free_bytes"])
        self.assertEqual(storage["usage"]["logs"], {"bytes": 3, "partial": True})
        partial = {"bytes": 0, "partial": True}
        self.assertEqual(storage["usage"]["attachments"], partial)
        with patch("os.scandir", side_effect=PermissionError):
            self.assertEqual(diagnostics._storage_report()["usage"]["logs"], partial)


class InitTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "sample"
        self.home = root / "data"
        # The CLI subprocess must resolve a Pi: give it the stand-in instead of the real one.
        stand_in_bin, agent_dir = pi_stub.standalone(root / "pi-stand-in")
        self.env = dict(
            os.environ,
            PATH=str(stand_in_bin) + os.pathsep + os.environ.get("PATH", ""),
            BUGPILOT_PI_AGENT_DIR=str(agent_dir),
            PYTHONPATH=str(Path(db.__file__).resolve().parents[1]),
            BUGPILOT_HOME=str(self.home),
            BUGPILOT_PREVIEWS=str(root / "previews"),
            BUGPILOT_CACHE=str(root / "cache"),
            BUGPILOT_WORKTREES=str(root / "worktrees"),
            BUGPILOT_LAN_HOST="demo.local",
            BUGPILOT_LAN_IP="192.168.9.6",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        subprocess.run(["git", "init", "-q", self.repo], env=self.env, check=True)

    def cli(self, *args, cwd=None):
        return subprocess.check_output(
            [sys.executable, "-P", "-m", "bugpilot", *args],
            env=self.env,
            cwd=cwd or self.repo,
            text=True,
        )

    def test_json_before_subcommand_still_disables_prompts(self):
        parser = bugpilot.__main__.parser()
        for command in (
            ["cert", "show"],
            ["domain", "remove"],
            ["domain", "alias", "list"],
            ["connect", "uninstall"],
        ):
            for pos in range(1, len(command) + 1):
                argv = [*command[:pos], "--json", *command[pos:]]
                with self.subTest(argv=argv):
                    self.assertTrue(parser.parse_args(argv).as_json)
            self.assertFalse(parser.parse_args(command).as_json)

    def test_inferred_node_recipe_offline_until_explicitly_authorized(self):
        (self.repo / "package.json").write_text(
            json.dumps(
                {
                    "scripts": {"build": "astro build"},
                    "dependencies": {"astro": "1.0.0"},
                }
            )
        )
        (self.repo / "package-lock.json").write_text(
            '{"lockfileVersion":3,"packages":{}}'
        )
        self.cli("init", "--allow-model-data")

        def register(*args):
            return json.loads(self.cli("static-preview", "set", "--json", *args))

        inferred = register()
        self.assertEqual(inferred["mode"], "node")
        self.assertEqual(inferred["install_network"], "none")
        self.assertEqual(inferred["build_network"], "none")
        self.assertFalse(inferred["enabled"])
        self.assertFalse(inferred["auto_preview"])
        authorized = register("--install-network", "https", "--auto-preview")
        self.assertEqual(authorized["install_network"], "https")
        self.assertTrue(authorized["auto_preview"])
        self.assertEqual(register(), authorized)
        changed = register("--script", "other")
        self.assertEqual(changed["install_network"], "none")
        self.assertFalse(changed["auto_preview"])

    def test_admin_and_code_commands_display_names_with_invite_codes(self):
        self.assertIn("尚未记录", self.cli("admin"))
        self.cli("init", "--allow-model-data")
        admin_code = self.cli("admin-code").strip()
        self.assertIn(f"管理员：{admin_code}", self.cli("admin"))
        with patch.dict(os.environ, self.env):
            from fastapi.testclient import TestClient

            from bugpilot.api import create_app

            client = TestClient(create_app(), base_url="http://127.0.0.1")
            self.assertEqual(
                client.post("/api/login", json={"code": admin_code}).status_code, 200
            )
            invite = client.post(
                "/api/projects/P0001/members",
                json={"name": "王琳", "email": "lin@example.org"},
            ).json()["code"]
        listing = self.cli("code")
        self.assertIn(f"王琳（lin@example.org）：{invite}", listing)

    def test_upgrade_adds_plaintext_code_column_to_existing_databases(self):
        import sqlite3

        self.home.mkdir(parents=True, mode=0o700)
        conn = sqlite3.connect(self.home / "bugpilot.sqlite3")
        conn.executescript(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL DEFAULT '',"
            " admin INTEGER NOT NULL DEFAULT 0, code_hash TEXT NOT NULL UNIQUE);"
            "INSERT INTO users(name,admin,code_hash) VALUES('管理员',1,'legacy');"
        )
        conn.commit()
        conn.close()
        self.assertIn("重新生成", self.cli("admin"))
        with sqlite3.connect(self.home / "bugpilot.sqlite3") as conn:
            self.assertNotIn(
                "code", [r[1] for r in conn.execute("PRAGMA table_info(users)")]
            )
        conn.close()

    def interactive(self, replies, *args, code=0):
        output = io.StringIO()
        previous = os.umask(0o077)
        try:
            with (
                chdir(self.repo),
                patch.dict(os.environ, self.env),
                patch("sys.stdin", io.StringIO(replies)),
                patch("sys.stdin.isatty", return_value=True),
                redirect_stdout(output),
                redirect_stderr(output),
                patch.object(output, "isatty", return_value=True),
            ):
                result = main(["init", *args])
        finally:
            os.umask(previous)
        self.assertNotIn("secret-fixture", output.getvalue())
        self.assertEqual(result, code, output.getvalue())
        return output.getvalue()

    def test_init_interactive_defaults_and_explicit_modes(self):
        with patch.object(site, "provision") as provision:
            output = self.interactive("y\ninvalid\n\n")
            self.assertIn("[y/N]", output)
            self.assertIn("[lan]", output)
            self.assertIn("请输入 y 或 n", output)
            self.assertNotIn("[y/N]", self.interactive("", "--access", "lan"))
            self.assertNotIn("[y/N]", self.cli("init"))
            self.assertNotIn("[y/N]", self.interactive("", "--no-input"))
            self.cli(
                "cloudflare",
                "--team",
                "test",
                "--hostname",
                "bugs.example.org",
                "--aud",
                "a" * 32,
                "--admin-email",
                "admin@example.org",
            )
            self.assertIn("[both]", self.interactive("Y\n"))
            self.assertIn("[Y/n]", self.interactive("\n"))
            self.assertIn("[both]", self.cli("status"))
            self.assertIn("[lan]", self.interactive("n\n"))
            provision.assert_not_called()

    def test_init_cancelled_setup_keeps_lan_and_never_uses_credentials(self):
        with (
            patch.object(site, "provision") as provision,
            patch.object(site.getpass, "getpass") as prompt,
        ):
            self.assertIn("[lan]", self.interactive("y\ny\nn\n"))
            self.assertIn("[lan]", self.cli("status"))
            provision.assert_not_called()
            prompt.assert_not_called()

    def test_init_guides_first_setup_and_reuses_site_without_saving_management_token(
        self,
    ):
        config = Cloudflare(
            team="test",
            hostname="example.test.workers.dev",
            aud="a" * 32,
            admin_email="admin@example.org",
        )
        with (
            patch.object(site, "connector", return_value="/bin/cloudflared"),
            patch.object(site, "check_origin"),
            patch.object(
                site.getpass, "getpass", return_value="secret-fixture"
            ) as prompt,
            patch.object(
                site, "provision", return_value=(config, "tunnel-fixture")
            ) as provision,
            patch.object(site.os, "execve") as connect,
        ):
            replies = (
                "y\ny\ny\nbad\n"
                + "a" * 32
                + "\ninvalid\nadmin@example.org\ntester@example.org\ny\nn\n"
            )
            output = self.interactive(replies)
            self.assertIn(
                "外网访问链接：https://example.test.workers.dev/p/P0001", output
            )
            self.assertIn("bugpilot site --connect", output)
            options = provision.call_args.args[2]
            self.assertEqual(options.admin_email, config.admin_email)
            self.assertEqual(options.allow_emails, ["tester@example.org"])
            self.assertFalse((self.home / "site.toml").exists())
            self.assertIn("[both]", self.interactive("\n"))
            prompt.assert_called_once()
            provision.assert_called_once()
            connect.assert_not_called()

    def test_init_file_defaults_still_need_consent_and_cancel_keeps_lan(self):
        self.cli("site", "--init-config")
        path = self.home / "site.toml"
        path.write_text(
            'account_id = "'
            + "a" * 32
            + '"\nadmin_email = "admin@example.org"\nallow_emails = ["member@example.org"]\napi_token = "secret-fixture"\n'
        )
        before = path.read_bytes()
        with (
            patch.object(site, "connector"),
            patch.object(site, "check_origin"),
            patch.object(site.getpass, "getpass") as prompt,
            patch.object(
                site, "provision", side_effect=RuntimeError("开通失败")
            ) as provision,
        ):
            output = self.interactive("y\ny\ny\n\n")
            self.assertIn("[lan]", output)
            self.assertNotIn("Account ID（", output)
            provision.assert_not_called()
            self.assertIn("开通失败", self.interactive("y\ny\ny\n", code=1))
            provision.assert_called_once()
            prompt.assert_not_called()
        self.assertEqual(path.read_bytes(), before)
        self.assertIn("[lan]", self.cli("status"))
        self.assertFalse((self.home / "site.token").exists())

    def test_interactive_decline_does_not_register_or_provision(self):
        with patch.object(site, "provision") as provision:
            for reply in ("n\n", "\n"):
                self.assertIn("源码片段", self.interactive(reply, code=130))
                self.assertFalse(self.cli("projects"))
            provision.assert_not_called()

    def test_dialog_rejects_retargeted_repository_and_changed_owners(self):
        b, c, alias = [self.repo.parent / d for d in ("b", "c", "link")]
        for path in (b, c):
            subprocess.run(["git", "init", "-q", path], env=self.env, check=True)
        alias.symlink_to(b)

        def retarget(*args, **kwargs):
            alias.unlink()
            alias.symlink_to(c)
            return True

        with patch.object(bugpilot.__main__, "confirm", side_effect=retarget):
            output = self.interactive(
                "", "--plain", "--access", "lan", "--repo", str(alias), code=1
            )
        self.assertIn("已变化", output)
        self.assertFalse(self.cli("projects"))
        self.cli("init", "--allow-model-data", cwd=c)

        def share(*args, **kwargs):
            projects.register(b, [c], allow_model_data=True, allow_shared_repo=True)
            return True

        with patch.object(bugpilot.__main__, "confirm", side_effect=share):
            output = self.interactive(
                "",
                "--plain",
                "--access",
                "lan",
                "--repo",
                str(c),
                "--allow-model-data",
                code=1,
            )
        self.assertIn("已变化", output)
        self.assertNotIn("sample", self.cli("projects"))

    def test_plain_and_access_still_ask_before_registering(self):
        for flags in (
            ("--plain",),
            ("--access", "lan"),
            ("--plain", "--access", "lan"),
        ):
            with self.subTest(flags=flags):
                self.assertIn("源码片段", self.interactive("\n", *flags, code=130))
                self.assertFalse(self.cli("projects"))
        output = self.interactive("y\n", "--plain", "--access", "lan")
        self.assertIn("P0001", output)
        self.assertNotIn("源码片段", self.interactive("", "--plain", "--access", "lan"))

    def test_shared_repo_requires_separate_confirmation_and_never_resumes(self):
        other = self.repo.parent / "other"
        subprocess.run(["git", "init", "-q", other], env=self.env, check=True)
        self.cli("init", "--allow-model-data", "--repo", str(self.repo), cwd=other)
        self.cli("pause", cwd=other)
        for answer in ("\n", "y\nn\n"):
            output = self.interactive(answer, "--plain", "--access", "lan", code=130)
            self.assertIn("P0001（已暂停）", output)
            self.assertNotIn("P0002", self.cli("projects"))
        self.assertIn("P0002", self.interactive("y\ny\n", "--plain", "--access", "lan"))
        self.assertIn("暂停", self.cli("status", cwd=other))

    def test_registration_admin_hint_never_suggests_rotating_an_existing_code(self):
        self.assertIn(
            "bugpilot admin-code 创建", self.cli("init", "--allow-model-data")
        )
        secret = self.cli("admin-code").strip()
        for output in (
            self.cli("init", "--plain"),
            self.interactive("", "--access", "lan"),
            self.cli("init", "--json"),
        ):
            self.assertNotIn("admin-code", output)
            self.assertIn("bugpilot admin 查看", output)
            self.assertNotIn(secret, output)
        self.assertIn(secret, self.cli("admin"))

    def test_init_eof_before_choice_does_not_register_a_project(self):
        self.assertIn("已取消", self.interactive("", code=130))
        self.assertFalse(self.cli("projects"))

    def test_deleted_project_ids_are_not_reused(self):
        second = self.repo.parent / "second"
        subprocess.run(["git", "init", "-q", second], env=self.env, check=True)
        self.cli("init", "--allow-model-data")
        self.cli("init", "--allow-model-data", cwd=second)
        with patch.dict(os.environ, self.env):
            for gone, expected in (("P0001", "P0003"), ("P0003", "P0004")):
                with db.connect(write=True) as conn:
                    projects.remove(conn, gone)
                self.assertIn(expected, self.cli("init", "--allow-model-data"))
        listing = self.cli("projects")
        for shown in ("P0002", "P0004"):
            self.assertIn(shown, listing)
        for gone in ("P0001", "P0003"):
            self.assertNotIn(gone, listing)

    def test_init_prints_the_same_lan_ip_link_as_the_saved_qr(self):
        for ip in ("192.168.9.6", "10.0.0.7"):
            self.env["BUGPILOT_LAN_IP"] = ip
            link = f"https://{ip}:8443/p/P0001"
            output = self.cli("init", "--allow-model-data")
            self.assertIn(f"局域网访问链接：{link}", output.splitlines())
            self.assertNotIn("demo.local", output)
            expected = qrcode.make(link, border=3, box_size=9).get_image()
            with Image.open(self.home / "qr/P0001.png") as actual:
                self.assertEqual(actual.size, expected.size)
                self.assertIsNone(ImageChops.difference(actual, expected).getbbox())

    def test_external_project_keeps_its_public_link_alongside_the_lan_link(self):
        self.cli(
            "cloudflare",
            "--team",
            "example",
            "--hostname",
            "bugs.example.org",
            "--aud",
            "0123456789abcdef",
            "--admin-email",
            "admin@example.org",
        )
        output = self.cli("init", "--allow-model-data", "--access", "both")
        self.assertIn("局域网访问链接：https://192.168.9.6:8443/p/P0001", output)
        self.assertIn("外网访问链接：https://bugs.example.org/p/P0001", output)

    def external_project(self):
        self.cli(
            "cloudflare",
            "--team",
            "example",
            "--hostname",
            "bugs.example.org",
            "--aud",
            "0123456789abcdef",
            "--admin-email",
            "admin@example.org",
        )
        self.cli("init", "--allow-model-data", "--access", "both")

    def run_main(self, *args):
        # Run a command in this process so that process-wide state can be patched.
        output = io.StringIO()
        previous = os.umask(0o077)
        try:
            with (
                chdir(self.repo),
                patch.dict(os.environ, self.env),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                code = main([*args])
        finally:
            os.umask(previous)
        return code, output.getvalue()

    def test_tunnel_detection_matches_this_installations_connector_only(self):
        token = self.home / "site.token"
        others = (
            "/opt/homebrew/bin/cloudflared tunnel --config /Users/x/.example/config.yml"
            " --url http://127.0.0.1:1\n"
            "/bin/zsh -lc pgrep -fl cloudflared --token-file /elsewhere/site.token\n"
        )
        running = (
            "/opt/homebrew/bin/cloudflared tunnel --no-autoupdate --protocol quic run"
            f" --token-file {token}\n"
        )
        for listing, expected in (
            ("", False),
            (others, False),
            (others + running, True),
        ):
            with (
                patch.dict(os.environ, self.env),
                patch.object(
                    bugpilot.__main__.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess([], 0, stdout=listing),
                ) as run,
            ):
                self.assertEqual(bugpilot.__main__.tunnel_running(), expected, listing)
                run.assert_called_once_with(
                    ["/bin/ps", "-axo", "args="],
                    capture_output=True,
                    text=True,
                    check=False,
                )

    def test_open_falls_back_to_the_lan_link_while_the_tunnel_is_down(self):
        self.external_project()
        opened = self.enterContext(patch("webbrowser.open"))
        tunnel = self.enterContext(
            patch.object(bugpilot.__main__, "tunnel_running", return_value=False)
        )
        code, output = self.run_main("open")
        self.assertEqual(code, 0, output)
        lan = "https://192.168.9.6:8443/p/P0001"
        self.assertEqual(opened.call_args.args, (lan,))
        self.assertIn(f"外网隧道未连接，已改为打开局域网地址：{lan}", output)
        self.assertIn("外网访问链接：https://bugs.example.org/p/P0001", output)
        self.assertIn("bugpilot site --connect", output)
        self.assertIn(bugpilot.__main__.TUNNEL_START, output)
        tunnel.return_value = True
        code, output = self.run_main("open")
        self.assertEqual(code, 0, output)
        self.assertEqual(opened.call_args.args, ("https://bugs.example.org/p/P0001",))
        self.assertNotIn("外网隧道", output)

    def test_open_recovers_a_managed_tunnel_but_doctor_only_checks_it(self):
        self.external_project()
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            db.save_setting(conn, "site_host", "bugs.example.org")
        opened = self.enterContext(patch("webbrowser.open"))
        ready = self.enterContext(patch("bugpilot.tunnel.ready", return_value=True))
        code, output = self.run_main("open")
        self.assertEqual(code, 0, output)
        ready.assert_called_once_with(recover=True)
        opened.assert_called_once_with("https://bugs.example.org/p/P0001")

        ready.reset_mock(return_value=True)
        ready.side_effect = RuntimeError("隧道连接超时")
        code, output = self.run_main("open")
        self.assertEqual(code, 0, output)
        self.assertIn("外网隧道检查失败：隧道连接超时", output)
        self.assertEqual(opened.call_args.args, ("https://192.168.9.6:8443/p/P0001",))

        ready.reset_mock(side_effect=True)
        ready.return_value = False
        self.enterContext(patch("httpx.get", side_effect=httpx.ConnectError("down")))
        self.run_main("doctor")
        ready.assert_called_once_with(recover=False)

    def test_start_and_restart_recover_the_managed_tunnel_without_opening_browser(self):
        self.external_project()
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            db.save_setting(conn, "site_host", "bugs.example.org")
        installer = (
            Path(bugpilot.__main__.__file__).resolve().parents[2] / "scripts/install.py"
        )
        with (
            patch("webbrowser.open") as opened,
            patch("bugpilot.tunnel.ready", return_value=False) as ready,
            patch.object(subprocess, "run") as launch,
        ):
            for cmd in ("start", "restart"):
                with self.subTest(cmd=cmd):
                    ready.reset_mock()
                    launch.return_value = subprocess.CompletedProcess([], 0)
                    code, output = self.run_main(cmd)
                    self.assertEqual(code, 0, output)
                    self.assertIn("本机服务已就绪，外网隧道未连接", output)
                    launch.assert_called_with(
                        [sys.executable, "-P", str(installer), cmd]
                    )
                    ready.assert_called_once_with(recover=True)
                    ready.reset_mock()
                    launch.return_value = subprocess.CompletedProcess([], 7)
                    self.assertEqual(self.run_main(cmd), (7, ""))
                    ready.assert_not_called()
            opened.assert_not_called()

    def test_start_skips_unmanaged_tunnels_and_projects_that_only_use_lan(self):
        self.external_project()
        with (
            patch("bugpilot.tunnel.ready") as ready,
            patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
            ),
        ):
            self.assertEqual(self.run_main("start"), (0, ""))
            with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
                db.save_setting(conn, "site_host", "bugs.example.org")
                conn.execute("UPDATE projects SET access = 'lan'")
            self.assertEqual(self.run_main("restart"), (0, ""))
            ready.assert_not_called()

    def test_open_of_a_lan_project_never_consults_the_tunnel(self):
        self.cli("init", "--allow-model-data")
        opened = self.enterContext(patch("webbrowser.open"))
        with patch.object(
            bugpilot.__main__, "tunnel_running", side_effect=AssertionError
        ) as tunnel:
            code, output = self.run_main("open")
        self.assertEqual(code, 0, output)
        self.assertEqual(opened.call_args.args, ("https://192.168.9.6:8443/p/P0001",))
        tunnel.assert_not_called()

    def test_open_entry_lan_skips_the_tunnel(self):
        self.external_project()
        opened = self.enterContext(patch("webbrowser.open"))
        tunnel = self.enterContext(
            patch.object(
                bugpilot.__main__, "tunnel_running", side_effect=AssertionError
            )
        )
        code, output = self.run_main("open", "--entry", "lan")
        self.assertEqual(code, 0, output)
        self.assertEqual(opened.call_args.args, ("https://192.168.9.6:8443/p/P0001",))
        self.assertNotIn("外网隧道", output)
        tunnel.assert_not_called()

    def test_open_entry_external_on_a_lan_project_notices_and_opens_lan(self):
        self.cli("init", "--allow-model-data")
        opened = self.enterContext(patch("webbrowser.open"))
        code, output = self.run_main("open", "--entry", "external")
        self.assertEqual(code, 0, output)
        self.assertEqual(opened.call_args.args, ("https://192.168.9.6:8443/p/P0001",))
        self.assertIn("该项目未开启外网，已改为打开局域网链接", output)

    def test_doctor_reports_the_tunnel_only_for_projects_with_external_links(self):
        self.enterContext(patch("httpx.get", side_effect=httpx.ConnectError("down")))
        tunnel = self.enterContext(
            patch.object(bugpilot.__main__, "tunnel_running", return_value=False)
        )
        code, output = self.run_main("doctor")
        self.assertNotIn("外网隧道", output)
        tunnel.assert_not_called()
        self.external_project()
        code, output = self.run_main("doctor")
        self.assertEqual(code, 1, output)
        self.assertIn("外网隧道：未连接，外网地址可能打不开", output)
        self.assertIn(bugpilot.__main__.TUNNEL_START, output)
        tunnel.return_value = True
        code, output = self.run_main("doctor")
        self.assertIn("外网隧道：运行中", output)
        self.assertNotIn("launchctl submit", output)

    def test_source_run_selects_a_private_ipv4_only(self):
        addresses = ["127.0.0.1", "169.254.5.6", "203.0.113.1", "172.16.1.2"]
        with (
            patch.dict(os.environ, {"BUGPILOT_HOME": str(self.home)}),
            patch.object(
                db.socket, "gethostbyname_ex", return_value=("", [], addresses)
            ),
        ):
            os.environ.pop("BUGPILOT_LAN_IP", None)
            os.environ.pop("BUGPILOT_LAN_URL", None)
            self.assertEqual(db.lan_url(), "https://172.16.1.2:8443")
            addresses.pop()
            self.assertEqual(db.lan_url(), "https://127.0.0.1:8443")

    def test_loopback_only_install_does_not_advertise_a_lan_qr(self):
        self.env["BUGPILOT_LAN_IP"] = ""
        output = self.cli("init", "--allow-model-data")
        self.assertIn("仅本机访问：https://127.0.0.1:8443/p/P0001", output)
        self.assertNotIn("局域网访问链接：", output)
        self.assertFalse((self.home / "qr/P0001.png").exists())

    def test_scheduled_run_rebinds_a_binding_whose_address_left_the_mac(self):
        installer = (
            Path(bugpilot.__main__.__file__).resolve().parents[2] / "scripts/install.py"
        )
        self.cli("init", "--allow-model-data")
        launched = self.enterContext(
            patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
            )
        )
        with patch("bugpilot.worker.run", return_value=[]) as scan:
            # 192.0.2.1 is documentation-only and never assigned to an interface.
            self.env["BUGPILOT_LAN_IP"] = "192.0.2.1"
            code, output = self.run_main("run", "--scheduled")
            self.assertEqual(code, 0, output)
            launched.assert_called_with(
                [sys.executable, "-P", str(installer), "rebind"]
            )
            scan.assert_called_once_with(None, True)
            launched.reset_mock()
            self.env["BUGPILOT_LAN_IP"] = "127.0.0.1"
            self.run_main("run", "--scheduled")
            launched.assert_not_called()

    def test_doctor_names_a_binding_whose_address_left_the_mac(self):
        self.enterContext(patch("httpx.get", side_effect=httpx.ConnectError("down")))
        self.env["BUGPILOT_LAN_IP"] = "192.0.2.1"
        code, output = self.run_main("doctor")
        self.assertEqual(code, 1, output)
        self.assertIn("局域网绑定失效： 192.0.2.1 已不在本机网卡上", output)
        self.assertIn("bugpilot restart", output)
        self.env["BUGPILOT_LAN_IP"] = "127.0.0.1"
        _, output = self.run_main("doctor")
        self.assertNotIn("局域网绑定失效", output)

    def test_refresh_qr_redraws_lan_codes_for_the_current_binding(self):
        self.cli("init", "--allow-model-data")
        self.env["BUGPILOT_LAN_IP"] = "10.0.0.7"
        self.cli("refresh-qr")
        expected = qrcode.make("https://10.0.0.7:8443/p/P0001", border=3, box_size=9)
        with Image.open(self.home / "qr/P0001.png") as actual:
            self.assertEqual(actual.size, expected.get_image().size)
            self.assertIsNone(
                ImageChops.difference(actual, expected.get_image()).getbbox()
            )

    def seed(self, *files):
        for name, content in files:
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        for args in (
            ("add", "."),
            (
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "Baseline",
            ),
        ):
            subprocess.run(
                ["git", "-C", str(self.repo), *args], env=self.env, check=True
            )

    def stored(self):
        with patch.dict(os.environ, self.env), db.connect() as conn:
            return json.loads(projects.find(conn, "P0001")["repos"])[0]

    def test_environment_blockers_leave_the_agent_enabled(self):
        self.seed(
            (".python-version", "3.13.13\n"),
            ("requirements.txt", "fastapi==0.128.8\n"),
            ("app.py", "print('sample')\n"),
        )
        output = self.cli("init", "--allow-model-data")
        self.assertIn("Agent 已启用", output)
        self.assertIn("验证：由 Agent 自行执行，BugPilot 不做独立验证", output)
        self.assertNotIn("requirements.txt", output)
        self.assertNotIn("暂停原因", output)
        repo = self.stored()
        self.assertEqual(
            (repo["verify"], repo["checks"], repo["blockers"], repo["unverified"]),
            ("agent", [], [], []),
        )
        self.assertIn("Agent 已启用", self.cli("resume"))
        self.assertEqual(self.stored()["verify"], "agent")

    def test_standard_library_repository_defaults_to_the_agent(self):
        self.seed(
            (".python-version", "3.13.13\n"),
            ("app.py", "print('sample')\n"),
            (
                "tests/test_sample.py",
                "import unittest\n\nclass Sample(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            ),
        )
        output = self.cli("init", "--allow-model-data")
        self.assertIn("Agent 已启用", output)
        self.assertIn("验证：由 Agent 自行执行，BugPilot 不做独立验证", output)
        repo = self.stored()
        self.assertEqual(
            (repo["verify"], repo["checks"], repo["blockers"], repo["unverified"]),
            ("agent", [], [], []),
        )

    def test_repository_without_a_baseline_is_still_paused(self):
        output = self.cli("init", "--allow-model-data")
        self.assertIn("Agent 暂停", output)
        self.assertIn("本地基线", output)
        self.assertNotIn("自行执行", output)
        repo = self.stored()
        self.assertEqual((repo["verify"], repo["unverified"]), ("checks", []))
        self.assertTrue(repo["blockers"])

    def test_resume_moves_a_previously_blocked_repository_to_the_agent(self):
        self.seed(
            (".python-version", "3.13.13\n"), ("requirements.txt", "fastapi==1\n")
        )
        self.cli("init", "--allow-model-data")
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            repo = {
                key: value
                for key, value in json.loads(projects.find(conn, "P0001")["repos"])[
                    0
                ].items()
                if key not in ("verify", "unverified")
            }
            repo.update(blockers=["旧版阻断"], checks=[])
            conn.execute(
                "UPDATE projects SET repos=?,enabled=0 WHERE id='P0001'",
                (json.dumps([repo]),),
            )
            self.assertFalse(db.project(conn, projects.find(conn, "P0001")).enabled)
        output = self.cli("resume")
        self.assertIn("Agent 已启用", output)
        self.assertNotIn("旧版阻断", output)
        self.assertEqual(self.stored()["verify"], "agent")

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def choose_main_branch(self, branch):
        """Save the project's main branch the way the settings page does."""
        from fastapi.testclient import TestClient

        from bugpilot.api import create_app

        with patch.dict(os.environ, self.env):
            client = TestClient(create_app(), base_url="http://127.0.0.1")
            code = db.admin_identity()[1] or self.cli("admin-code").strip()
            self.assertEqual(
                client.post("/api/login", json={"code": code}).status_code, 200
            )
            response = client.patch("/api/projects/P0001", json={"main_branch": branch})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["repos"][0]["branch"]

    def main_branch(self):
        with patch.dict(os.environ, self.env), db.connect() as conn:
            return projects.find(conn, "P0001")["main_branch"]

    def test_resume_and_reinit_keep_the_chosen_main_branch(self):
        self.seed(("app.py", "print('sample')\n"))
        self.git("branch", "develop")
        self.cli("init", "--allow-model-data")
        self.assertEqual(self.stored()["branch"], "develop")
        self.assertEqual(self.choose_main_branch("master"), "master")
        self.assertIn("Agent 已启用", self.cli("resume"))
        self.assertEqual(
            (self.stored()["branch"], self.main_branch()), ("master", "master")
        )
        self.cli("init")
        self.assertEqual(
            (self.stored()["branch"], self.main_branch()), ("master", "master")
        )
        self.assertEqual(self.choose_main_branch(""), "develop")
        self.assertEqual((self.stored()["branch"], self.main_branch()), ("develop", ""))

    def test_resume_blocks_when_the_default_main_branch_moved(self):
        self.seed(("app.py", "print('sample')\n"))
        self.cli("init", "--allow-model-data")
        self.assertEqual(self.stored()["branch"], "master")
        self.git("branch", "develop")
        # 默认主分支变了但登记没变：resume 仍然暂停并说明原因，退出码为 1。
        blocked = subprocess.run(
            [sys.executable, "-P", "-m", "bugpilot", "resume"],
            env=self.env,
            cwd=self.repo,
            capture_output=True,
            text=True,
        )
        self.assertEqual(blocked.returncode, 1, blocked.stdout + blocked.stderr)
        self.assertIn("暂停原因", blocked.stdout)
        self.assertTrue(
            any("基线已改变" in reason for reason in self.stored()["blockers"])
        )
        self.cli("init", "--allow-model-data")
        self.assertEqual(
            (self.stored()["branch"], self.stored()["blockers"]), ("develop", [])
        )

    def test_reserved_bugpilot_branch_blocks_until_renamed_and_resumed(self):
        from fastapi.testclient import TestClient

        from bugpilot.api import create_app

        self.seed(("app.py", "print('sample')\n"))
        self.git("branch", "develop")
        self.git("branch", "bugpilot")
        self.cli("init", "--allow-model-data")
        stored = self.stored()
        self.assertEqual(stored["branch"], "develop")
        self.assertTrue(
            any(
                "与修复分支前缀 bugpilot/ 冲突" in reason
                for reason in stored["blockers"]
            ),
            stored["blockers"],
        )
        with patch.dict(os.environ, self.env):
            client = TestClient(create_app(), base_url="http://127.0.0.1")
            code = self.cli("admin-code").strip()
            self.assertEqual(
                client.post("/api/login", json={"code": code}).status_code, 200
            )
            bad = client.patch("/api/projects/P0001", json={"main_branch": "bugpilot"})
            self.assertEqual(bad.status_code, 409, bad.text)
            self.assertIn("主分支不能命名为 bugpilot", bad.text)
        self.git("branch", "-m", "bugpilot", "bugpilot-base")
        self.assertIn("Agent 已启用", self.cli("resume"))
        self.assertEqual(self.stored()["blockers"], [])

    def test_preview_cli_help_global_flags_and_init_hints(self):
        root_help = self.cli("--help", "--plain")
        self.assertIn("android", root_help)
        self.assertIn("wechat", root_help)

        init_out = self.cli("init", "--allow-model-data", "--plain", "--no-input")
        self.assertIn("bugpilot wechat set / bugpilot android set", init_out)

        # wechat / android 子命令接受全局 --plain / --no-input
        wx_show = self.cli("wechat", "show", "--plain", "--no-input")
        self.assertIn("微信预览：未登记", wx_show)
        apk_show = self.cli("android", "show", "--plain", "--no-input")
        self.assertIn("尚未登记 Android 预览", apk_show)

        # uni-app workspace 仓库初始化后识别为 uni-app 并给出精准指引
        (self.repo / "apps/client").mkdir(parents=True)
        (self.repo / "package.json").write_text(
            json.dumps({"name": "mono", "workspaces": ["apps/*"]})
        )
        (self.repo / "apps/client/package.json").write_text(
            json.dumps(
                {"name": "@mono/client", "dependencies": {"@dcloudio/uni-app": "3.0.0"}}
            )
        )
        self.git("add", "package.json", "apps/client/package.json")
        self.git("commit", "-q", "-m", "add uni workspace")
        reinit = self.cli("init", "--allow-model-data", "--plain", "--no-input")
        self.assertIn("uni-app", reinit)
        self.assertIn("bugpilot wechat set --project P0001", reinit)
        self.assertIn("bugpilot android set --project P0001", reinit)

    def test_wechat_set_interactive_wizard_and_non_interactive_validation(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        (self.repo / "apps/client/dist/build/mp-weixin").mkdir(parents=True)
        (self.repo / "contracts").mkdir(parents=True)
        (self.repo / "scripts").mkdir(parents=True)
        (self.repo / "scripts/prepare.mjs").write_text(
            "const cfg = 'client_config_test.json'; await fetch('https://example.invalid/pub');\n"
        )
        (self.repo / ".gitignore").write_text(
            "client_config_test.json\napps/client/dist/\n"
        )
        (self.repo / "client_config_test.json").write_text('{"env":"test"}')
        (self.repo / ".nvmrc").write_text("24.20.0\n")
        (self.repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "mono",
                    "workspaces": ["apps/*"],
                    "scripts": {
                        "lint": "eslint .",
                        "build:mp-weixin": "npm run build:mp-weixin -w @mono/client",
                    },
                }
            )
        )
        (self.repo / "apps/client/package.json").write_text(
            json.dumps(
                {
                    "name": "@mono/client",
                    "dependencies": {"@dcloudio/uni-app": "3.0.0"},
                }
            )
        )
        appid = "wx23f5b86f991213e4"
        (self.repo / "apps/client/dist/build/mp-weixin/project.config.json").write_text(
            json.dumps({"appid": appid})
        )
        self.git(
            "add",
            ".gitignore",
            ".nvmrc",
            "package.json",
            "apps/client/package.json",
            "scripts/prepare.mjs",
        )
        self.git("commit", "-q", "-m", "workspace mini repo")
        self.cli("init", "--allow-model-data", "--plain", "--no-input")

        # 非交互模式缺必填参数必须明确报错而不挂起
        proc = subprocess.run(
            [sys.executable, "-P", "-m", "bugpilot", "wechat", "set", "--no-input"],
            env=self.env,
            cwd=self.repo,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("缺少必填参数", proc.stderr)

        # 生成临时 PEM 私钥供交互式向导输入
        pem_key = self.repo.parent / "private.wx23f5b86f991213e4.key"
        pem_key.write_bytes(
            rsa.generate_private_key(65537, 2048).private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )

        # 交互式向导输入顺序（明确授权挂回推荐文件与受控 HTTPS）：
        # 0. 项目：回车确认当前目录项目 (P0001)
        # 1. 脚本：回车选第 1 项 (build:mp-weixin)
        # 2. 产物：回车选第 1 项 (apps/client/dist/build/mp-weixin)
        # 3. AppID：回车选第 1 项 (wx23f5b86f991213e4)
        # 4. 私钥路径：输入 pem_key 路径
        # 5. 挂回策略：选择 1，挂回 client_config_test.json
        # 6. 编译网络：选择 2，允许受控 HTTPS
        # 7. 自动出码触发范围：选 2 (filter)
        # 8. 监听多选：直接回车（保持自动预勾选的 workspace 子包 apps/client）
        # 9. 正式构建/robot：n
        # 10. 确认保存：y
        # 11. 若真实预检就绪询问三项默认开关：n
        replies = "\n".join(
            ["", "", "", "", str(pem_key), "1", "2", "2", "", "n", "y", "n", ""]
        )
        output = io.StringIO()
        previous = os.umask(0o077)
        try:
            with (
                chdir(self.repo),
                patch.dict(os.environ, self.env),
                patch(
                    "bugpilot.cli.preview_wizards._recent_download_keys",
                    return_value=[],
                ),
                patch("sys.stdin", io.StringIO(replies)),
                patch("sys.stdin.isatty", return_value=True),
                redirect_stdout(output),
                redirect_stderr(output),
                patch.object(output, "isatty", return_value=True),
            ):
                code = main(["wechat", "set"])
        finally:
            os.umask(previous)
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("当前目录", output.getvalue())
        self.assertIn("以当前项目路径作为基准", output.getvalue())
        shown = self.cli("wechat", "show", "--plain")
        self.assertIn("build:mp-weixin → apps/client/dist/build/mp-weixin", shown)
        self.assertIn(f"AppID {appid}", shown)
        self.assertIn("挂回路径：client_config_test.json", shown)
        self.assertIn("编译网络：https", shown)
        self.assertIn("监听路径：apps/client", shown)

        # 同 AppID 已托管私钥时，重新 set 不传 --test-key 可直接沿用已托管私钥
        updated = self.cli(
            "wechat",
            "set",
            "--no-input",
            "--test-script",
            "build:mp-weixin",
            "--test-dist",
            "apps/client/dist/build/mp-weixin",
            "--test-appid",
            appid,
            "--build-network",
            "https",
        )
        self.assertIn("私钥： 已托管", updated)

        # 存在未结束的微信预览时，交互向导在保存步骤提供「停止当前微信预览并保存配置」选项
        self.cli("admin-code")
        with patch.dict(os.environ, self.env), db.connect(write=True) as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE admin=1").fetchone()[0]
            now = db.now()
            conn.execute(
                "INSERT INTO bugs(project_id,number,reporter_id,reporter,description,priority,"
                "module,device,version,steps,expected,test_version,status,created_at,updated_at) "
                "VALUES('P0001',1,?,'管理员','测试','2','','','','','','微信预览 #1','retest',?,?)",
                (admin_id, now, now),
            )
            run_id = conn.execute(
                "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,branch,commits) "
                "VALUES('P0001',1,'wechat','ready',?,0,'bugpilot/bug-P0001-1','[]')",
                (now,),
            ).lastrowid
            conn.execute(
                "INSERT INTO wechat_runs(run_id,target,origin,appid,robot) VALUES(?,'test','manual',?,30)",
                (run_id, appid),
            )
        # 交互向导顺序：项目(回车) -> 脚本(回车) -> 产物(回车) -> AppID(回车) -> 私钥沿用(回车)
        # -> 挂回(3=不挂回) -> 编译网络(1=none) -> 监听(1=all) -> 正式构建(n) -> 停止预览并保存(1)
        stop_replies = "\n".join(["", "", "", "", "", "3", "1", "1", "n", "1", ""])
        stop_out = io.StringIO()
        previous = os.umask(0o077)
        try:
            with (
                chdir(self.repo),
                patch.dict(os.environ, self.env),
                patch(
                    "bugpilot.cli.preview_wizards._recent_download_keys",
                    return_value=[],
                ),
                patch("sys.stdin", io.StringIO(stop_replies)),
                patch("sys.stdin.isatty", return_value=True),
                redirect_stdout(stop_out),
                redirect_stderr(stop_out),
                patch.object(stop_out, "isatty", return_value=True),
            ):
                code = main(["wechat", "set"])
        finally:
            os.umask(previous)
        self.assertEqual(code, 0, stop_out.getvalue())
        self.assertIn("已停止微信预览", stop_out.getvalue())
        with patch.dict(os.environ, self.env), db.connect() as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT result FROM runs WHERE id=?", (run_id,)
                ).fetchone()[0],
                "stopped",
            )

    def test_android_set_interactive_wizard(self):
        from bugpilot.__main__ import main

        (self.repo / "app").mkdir()
        (self.repo / "app/build.gradle").write_text(
            'android { defaultConfig { applicationId "com.acme.demo" } }\n',
            encoding="utf-8",
        )
        (self.repo / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
        (self.repo / "package.json").write_text(
            json.dumps(
                {
                    "name": "demo-android",
                    "workspaces": ["apps/client"],
                    "scripts": {"build:android": "node scripts/build-android.mjs"},
                }
            ),
            encoding="utf-8",
        )
        (self.repo / "apps/client").mkdir(parents=True)
        (self.repo / "apps/client/package.json").write_text(
            json.dumps({"name": "@demo/client"}), encoding="utf-8"
        )
        (self.repo / ".gitignore").write_text("local.properties\n", encoding="utf-8")
        (self.repo / "local.properties").write_text("sdk.dir=/tmp\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "android fixture")
        self.cli("init", "--allow-model-data", "--access", "lan")

        cert = self.repo.parent / "release.cer"
        cert.write_bytes(b"\x30\x82\x00\x50" + b"\x01" * 80)

        # 交互向导顺序：
        # 1. 项目：回车确认当前目录项目 (P0001)
        # 2. 包名：回车选自动检测到的 com.acme.demo
        # 3. 拒绝自动检查签名，输入 cert 路径
        # 4. 构建配方：选择 1（配置隔离构建命令）
        # 5. 构建命令：回车选第 1 项 (npm run build:android)
        # 6. APK 规则：回车选第 1 项 (app/build/outputs/apk/release/*.apk)
        # 7. 是否挂回被忽略路径：y
        # 8. 挂回多选：输入 1（勾选 local.properties）
        # 9. 自动构建触发范围：选 2 (filter)
        # 10. 监听多选：回车（保持预勾选的 workspace 子包 apps/client）
        # 11. 确认保存：y
        replies = "\n".join(
            ["", "", "n", str(cert), "1", "", "", "y", "1", "2", "", "y", ""]
        )
        output = io.StringIO()
        previous = os.umask(0o077)
        try:
            with (
                chdir(self.repo),
                patch.dict(os.environ, self.env),
                patch(
                    "bugpilot.cli.preview_wizards._recent_download_certs",
                    return_value=[],
                ),
                patch("sys.stdin", io.StringIO(replies)),
                patch("sys.stdin.isatty", return_value=True),
                redirect_stdout(output),
                redirect_stderr(output),
                patch.object(output, "isatty", return_value=True),
            ):
                code = main(["android", "set"])
        finally:
            os.umask(previous)
        self.assertEqual(code, 0, output.getvalue())
        self.assertIn("Android 安装包预览登记向导", output.getvalue())
        shown = self.cli("android", "show", "--plain")
        self.assertIn("包名 com.acme.demo", shown)
        self.assertIn("构建命令：npm run build:android", shown)
        self.assertIn("挂回路径：local.properties", shown)
        self.assertIn("产物规则：app/build/outputs/apk/release/*.apk", shown)
        self.assertIn("监听路径：apps/client", shown)


class StopTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.user = root / "user"
        self.user.mkdir()
        self.home = root / "data"
        self.env = dict(os.environ, HOME=str(self.user), BUGPILOT_HOME=str(self.home))

    def cli(self, *args, source=db.RELEASE):
        return subprocess.run(
            [sys.executable, "-P", "-m", "bugpilot", *args],
            env={
                **self.env,
                "PYTHONPATH": str(source / "src"),
            },
            capture_output=True,
            text=True,
            cwd=self.user,
        )

    def test_stop_reports_missing_managed_install_and_creates_no_data(self):
        result = self.cli("stop")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No managed installation", result.stderr)
        self.assertFalse(self.home.exists())

    def test_stop_delegates_to_installer_and_hints_the_tunnel(self):
        installer = (
            Path(bugpilot.__main__.__file__).resolve().parents[2] / "scripts/install.py"
        )
        previous = os.umask(0o077)
        try:
            with (
                patch.dict(os.environ, self.env),
                patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], 0)
                ) as run,
            ):
                self.assertEqual(main(["stop"]), 0, self.home)
                run.assert_called_once_with(
                    [sys.executable, "-P", str(installer), "stop"]
                )
                # 安装器成功后：无历史数据库就不额外输出。
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["stop"]), 0)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(output.getvalue(), "")
                db.setup()
                with db.connect(write=True) as conn:
                    db.save_setting(
                        conn,
                        "cloudflare",
                        Cloudflare(
                            team="test",
                            hostname="example.test.workers.dev",
                            aud="a" * 32,
                            admin_email="admin@example.org",
                        ).model_dump_json(),
                    )
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(main(["stop"]), 0)
                self.assertIn("Ctrl+C", output.getvalue())
                run.assert_called_with([sys.executable, "-P", str(installer), "stop"])
            # 安装器失败时退出码透传，且不再提示隧道。
            with (
                patch.dict(os.environ, self.env),
                patch.object(
                    subprocess, "run", return_value=subprocess.CompletedProcess([], 1)
                ),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(main(["stop"]), 1)
            self.assertNotIn("Ctrl+C", output.getvalue())
        finally:
            os.umask(previous)

    def test_stop_never_touches_launch_agents_of_another_installation(self):
        from scripts import install

        domain = f"gui/{os.getuid()}"
        probe = subprocess.run(
            ["/bin/launchctl", "print", domain], capture_output=True, text=True
        )
        if probe.returncode != 0:
            self.skipTest("requires a logged-in macOS GUI session")
        self.home.mkdir(mode=0o700)
        # A successful stop reads the installed database for tunnel hints.
        # Run the CLI from that same release, including on clean CI hosts.
        release = self.home / "versions" / f"{bugpilot.__version__}-test"
        (release / ".install").mkdir(parents=True)
        (self.home / ".installed-by-bugpilot").write_bytes(install.MARKER)
        (self.home / "current").symlink_to(Path("versions") / release.name)
        shutil.copytree(db.RELEASE / "src/bugpilot", release / "src/bugpilot")
        (release / "scripts").mkdir()
        shutil.copyfile(install.__file__, release / "scripts/install.py")
        (release / ".install/bugpilot").write_bytes(
            install.wrapper_data(self.home, "/usr/bin", "demo.local", "")
        )
        with patch.dict(os.environ, self.env), patch.object(db, "RELEASE", release):
            db.setup()
        plists = {
            label: self.user / "Library/LaunchAgents" / f"{label}.plist"
            for label in install.LABELS
        }
        for label, content in install.service_templates(
            self.home,
            self.user / ".local/bin/bugpilot",
            Path("/opt/homebrew/bin/caddy"),
            "/usr/bin",
        ):
            plists[label].parent.mkdir(parents=True, exist_ok=True)
            plists[label].write_bytes(content)
            (release / ".install" / label).write_bytes(content)
        result = self.cli("stop", source=release)
        loaded = any(
            subprocess.run(
                ["/bin/launchctl", "print", f"{domain}/{label}"], capture_output=True
            ).returncode
            == 0
            for label in install.LABELS
        )
        if loaded:
            # 本机已加载同标签服务，但 plist 属于真实安装：必须拒绝而不是停掉真实服务。
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Refusing to stop a service not owned", result.stderr)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("services stopped", result.stdout)
        for plist in plists.values():
            self.assertTrue(plist.is_file())

    def test_custom_port_env_vars_flow_to_lan_url_and_serve(self):
        from bugpilot.__main__ import main

        with patch.dict(
            os.environ,
            {
                "BUGPILOT_HOME": str(self.home),
                "BUGPILOT_LAN_URL": "",
                "BUGPILOT_LAN_IP": "192.168.9.6",
                "BUGPILOT_LAN_PORT": "9443",
                "BUGPILOT_API_PORT": "19761",
                "BUGPILOT_EXTERNAL_PORT": "19762",
            },
        ):
            self.assertEqual(db.lan_url(), "https://192.168.9.6:9443")
            with (
                patch("bugpilot.api.create_app", return_value="app"),
                patch("uvicorn.run") as serve,
            ):
                self.assertEqual(main(["serve", "--entry", "lan"]), 0)
                self.assertEqual(serve.call_args.kwargs["port"], 19761)
                self.assertEqual(main(["serve", "--entry", "external"]), 0)
                self.assertEqual(serve.call_args.kwargs["port"], 19762)


class OnboardingJsonCliTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "app-repo"
        self.extra_repo = root / "extra-repo"
        self.home = root / "data"
        stand_in_bin, agent_dir = pi_stub.standalone(root / "pi-stand-in")
        self.env = dict(
            os.environ,
            PATH=str(stand_in_bin) + os.pathsep + os.environ.get("PATH", ""),
            BUGPILOT_PI_AGENT_DIR=str(agent_dir),
            PYTHONPATH=str(Path(db.__file__).resolve().parents[1]),
            BUGPILOT_HOME=str(self.home),
            BUGPILOT_PREVIEWS=str(root / "previews"),
            BUGPILOT_CACHE=str(root / "cache"),
            BUGPILOT_WORKTREES=str(root / "worktrees"),
            BUGPILOT_LAN_HOST="demo.local",
            BUGPILOT_LAN_IP="192.168.9.6",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
        )
        for repo_dir in (self.repo, self.extra_repo):
            subprocess.run(
                ["git", "init", "-q", "-b", "main", repo_dir], env=self.env, check=True
            )
            (repo_dir / ".python-version").write_text("3.13.13\n", encoding="utf-8")
            subprocess.run(
                ["git", "-C", str(repo_dir), "add", "."], env=self.env, check=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo_dir),
                    "-c",
                    "user.name=Tester",
                    "-c",
                    "user.email=tester@example.invalid",
                    "commit",
                    "-qm",
                    "baseline",
                ],
                env=self.env,
                check=True,
            )
        subprocess.run(
            ["git", "-C", str(self.repo), "branch", "release"], env=self.env, check=True
        )

    def cli_proc(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-P", "-m", "bugpilot", *args],
            env=self.env,
            cwd=cwd or self.repo,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_check_commands_do_not_create_a_data_root(self):
        home = Path(self.env["BUGPILOT_HOME"])
        for flags in (
            ("inspect",),
            ("domain", "show"),
            ("cert", "show"),
            ("connect", "list"),
            ("doctor",),
        ):
            with self.subTest(flags=flags):
                proc = self.cli_proc(*flags, "--json")
                self.assertIsInstance(json.loads(proc.stdout), dict)
                self.assertFalse(home.exists())
        home.mkdir(mode=0o700)
        self.cli_proc("doctor", "--json")
        self.assertEqual(list(home.iterdir()), [])

    def test_explicit_default_branch_reset_is_atomic_and_retains_secondary_repos(self):
        for repo in (self.repo, self.extra_repo):
            if repo != self.repo:
                subprocess.run(
                    ["git", "-C", str(repo), "branch", "release"],
                    env=self.env,
                    check=True,
                )
        args = (
            "init",
            "--json",
            "--branch",
            "release",
            "--allow-model-data",
            "--repo",
            str(self.extra_repo),
        )
        first = json.loads(self.cli_proc(*args).stdout)
        self.assertTrue(first["ok"], first)
        self.cli_proc("pause")
        for flags in ((), ("--branch", "release")):
            result = json.loads(self.cli_proc("init", "--json", *flags).stdout)
            self.assertEqual(
                [repo["branch"] for repo in result["repos"]], ["release", "release"]
            )
            self.assertFalse(result["enabled"])
        conflicting = self.cli_proc(*args, "--default-branch")
        self.assertEqual(conflicting.returncode, 2)
        self.assertFalse(json.loads(conflicting.stdout)["ok"])
        result = json.loads(self.cli_proc("init", "--json", "--default-branch").stdout)
        self.assertTrue(result["ok"], result)
        self.assertTrue(all(repo["branch"] != "release" for repo in result["repos"]))
        self.assertEqual(len(result["repos"]), 2)
        self.assertFalse(result["enabled"])
        with patch.dict(os.environ, self.env), db.connect() as conn:
            self.assertEqual(projects.find(conn, "P0001")["main_branch"], "")

    def test_inspect_init_and_doctor_json_support_non_interactive_agent_onboarding(
        self,
    ):
        inspected = self.cli_proc("inspect", "--json")
        self.assertEqual(inspected.returncode, 0, inspected.stderr)
        inspect_data = json.loads(inspected.stdout)
        self.assertTrue(inspect_data["git"]["is_repo"])
        self.assertIn("release", inspect_data["git"]["branches"])
        self.assertEqual(inspect_data["stacks"][0]["recommended_manager"], "pyenv")

        registered = self.cli_proc(
            "init",
            "--allow-model-data",
            "--access",
            "lan",
            "--branch",
            "release",
            "--auto-merge",
            "--no-input",
            "--json",
        )
        self.assertEqual(registered.returncode, 0, registered.stderr)
        init_data = json.loads(registered.stdout)
        self.assertEqual(init_data["id"], "P0001")
        self.assertEqual(init_data["main_branch"], "release")
        self.assertTrue(init_data["auto_merge"])
        self.assertFalse(init_data["admin_initialized"])
        self.assertTrue(Path(init_data["qr_path"]).is_file())

        # Create an admin code and confirm neither init --json nor doctor --json ever leaks it.
        secret_code = self.cli_proc("admin-code").stdout.strip()
        self.assertTrue(secret_code)

        doc = self.cli_proc("doctor", "--json")
        doc_data = json.loads(doc.stdout)
        self.assertNotIn(secret_code, doc.stdout)
        self.assertTrue(doc_data["admin_initialized"])
        self.assertEqual(doc_data["projects"][0]["id"], "P0001")
        self.assertTrue(doc_data["projects"][0]["auto_merge"])
        self.assertNotIn("name", doc_data["projects"][0])
        self.assertNotIn("blockers", doc_data["projects"][0])
        for key in (
            "services_ready",
            "project_ready",
            "repair_ready",
            "verification_ready",
            "previews",
        ):
            self.assertEqual(
                doc_data["projects"][0]["readiness"][key], init_data["readiness"][key]
            )
        self.assertFalse(doc_data["lan"]["loopback_only"])
        self.env["BUGPILOT_LAN_IP"] = ""
        local = json.loads(self.cli_proc("doctor", "--json").stdout)
        self.assertTrue(local["lan"]["loopback_only"])
        self.assertIn("--lan-ip", local["lan"]["hint"])
        self.assertIn("--lan-ip", self.cli_proc("init", "--plain").stdout)
        self.assertIn("host", doc_data)

        reinit = self.cli_proc("init", "--json")
        self.assertEqual(reinit.returncode, 0, reinit.stderr)
        self.assertNotIn(secret_code, reinit.stdout)
        reinit_data = json.loads(reinit.stdout)
        self.assertTrue(reinit_data["admin_initialized"])
        self.assertEqual(reinit_data["main_branch"], "release")
        self.assertTrue(reinit_data["auto_merge"])

    def test_unattended_new_or_added_repository_needs_consent(self):
        for flags in (
            (),
            ("--plain",),
            ("--access", "lan"),
            ("--no-input",),
            ("--json",),
        ):
            proc = self.cli_proc("init", *flags)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--allow-model-data", proc.stderr + proc.stdout)
        self.assertFalse(self.cli_proc("projects").stdout)
        self.assertNotEqual(
            self.cli_proc("init", "--allow-model", "--json").returncode, 0
        )
        first = self.cli_proc("init", "--json", "--allow-model-data")
        self.assertEqual(first.returncode, 0, first.stdout)
        failed = self.cli_proc("init", "--json", "--repo", str(self.extra_repo))
        self.assertIn("--allow-model-data", json.loads(failed.stdout)["error"])
        self.assertEqual(
            len(json.loads(self.cli_proc("init", "--json").stdout)["repos"]), 1
        )

    def test_secondary_repo_is_not_silently_registered_as_a_new_project(self):
        args = ("init", "--json", "--allow-model-data")
        self.assertEqual(
            self.cli_proc(*args, "--repo", str(self.extra_repo)).returncode, 0
        )
        self.cli_proc("pause")
        sub = self.extra_repo / "sub"
        sub.mkdir()
        report = json.loads(self.cli_proc("inspect", "--json", cwd=sub).stdout)
        self.assertEqual(report["registration"]["role"], "linked")
        self.assertTrue(report["registration"]["paused"])
        self.assertEqual(report["registration"]["id"], "P0001")
        self.assertFalse(report["recommendations"]["auto_merge_eligible"])
        self.assertFalse(report["recommendations"]["agent_repair_eligible"])
        self.assertIn("P0001", self.cli_proc("status", cwd=sub).stdout)
        refused = self.cli_proc(*args, cwd=sub)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("P0001", json.loads(refused.stdout)["error"])
        self.assertNotIn("P0002", self.cli_proc("projects").stdout)
        allowed = self.cli_proc(*args, "--allow-shared-repo", cwd=sub)
        self.assertEqual(json.loads(allowed.stdout)["id"], "P0002")
        report = json.loads(self.cli_proc("inspect", "--json", cwd=sub).stdout)
        self.assertEqual(report["registration"]["role"], "primary")
        self.assertEqual([r["id"] for r in report["registrations"]], ["P0002", "P0001"])
        self.assertIn("P0002", self.cli_proc("status", cwd=sub).stdout)
        self.assertIn("暂停", self.cli_proc("status", cwd=self.repo).stdout)

    def test_ambiguous_links_disable_recommendations_and_require_project_id(self):
        other = self.repo.parent / "another"
        subprocess.run(["git", "init", "-q", other], env=self.env, check=True)
        args = ("init", "--json", "--allow-model-data", "--repo", str(self.extra_repo))
        self.assertEqual(self.cli_proc(*args).returncode, 0)
        self.assertNotEqual(self.cli_proc(*args, cwd=other).returncode, 0)
        self.assertEqual(
            self.cli_proc(*args, "--allow-shared-repo", cwd=other).returncode, 0
        )
        report = json.loads(
            self.cli_proc("inspect", "--json", cwd=self.extra_repo).stdout
        )
        self.assertIsNone(report["registration"])
        self.assertEqual([r["id"] for r in report["registrations"]], ["P0001", "P0002"])
        self.assertFalse(report["recommendations"]["auto_merge_eligible"])
        self.assertFalse(report["recommendations"]["agent_repair_eligible"])
        self.assertEqual(report["recommendations"]["preview_candidates"], [])
        self.assertNotEqual(self.cli_proc("status", cwd=self.extra_repo).returncode, 0)
        self.assertIn(
            "P0001",
            self.cli_proc("status", "--project", "P0001", cwd=self.extra_repo).stdout,
        )
        self.assertNotEqual(
            self.cli_proc(
                "init", "--allow-shared-repo", "--json", cwd=self.extra_repo
            ).returncode,
            0,
        )

    def test_registration_success_is_separate_from_sdk_and_pi_readiness(self):
        (self.repo / ".python-version").write_text("3.99.99\n")
        (Path(self.env["BUGPILOT_PI_AGENT_DIR"]) / "not-ready").write_text(
            "\n".join(
                line.split()[0]
                for line in pi_stub.CATALOGUE.splitlines()[1:]
                if line.strip()
            )
            + "\n"
        )
        refresh = self.cli_proc("agents", "refresh")
        self.assertEqual(refresh.returncode, 1)
        self.assertIn("当前模型未就绪", refresh.stdout)
        proc = self.cli_proc("init", "--json", "--allow-model-data")
        registered = json.loads(proc.stdout)
        self.assertTrue(registered["ok"])
        self.assertTrue(registered["enabled"])
        check = registered["readiness"]
        self.assertFalse(check["repair_ready"])
        self.assertFalse(check["verification_ready"])
        self.assertEqual(check["previews"]["static"]["enabled"], False)
        self.assertFalse(check["pi_ready"])
        self.assertFalse(check["all_sdks_ready"])
        self.assertFalse(check["services_ready"])
        self.assertIn("python", check["repositories"][0]["pending_stacks"])
        text = self.cli_proc("init", "--plain").stdout
        self.assertIn("接入检查", text)
        self.assertIn("python", text)
        self.assertIn("待核对", text)

    def test_inspected_scope_tracks_subdirectory_and_registration_changes(self):
        target = self.repo / "web"
        target.mkdir()
        (target / "AGENTS.md").write_text("test instructions")

        def snapshot():
            return json.loads(self.cli_proc("inspect", "--json", cwd=target).stdout)[
                "registration_snapshot"
            ]

        initial = snapshot()
        args = (
            "init",
            "--json",
            "--allow-model-data",
            "--expect-registration",
            initial,
        )
        self.assertEqual(self.cli_proc(*args).returncode, 1)
        saved = json.loads(self.cli_proc(*args, cwd=target).stdout)
        self.assertEqual(saved["repos"][0]["guides"], ["web/AGENTS.md"])
        self.assertNotEqual(initial, snapshot())
        self.assertEqual(self.cli_proc(*args, cwd=target).returncode, 1)
        updated = json.loads(self.cli_proc("init", "--json").stdout)
        self.assertEqual(updated["repos"][0]["guides"], ["web/AGENTS.md"])
        self.assertEqual(updated["repos"][0]["guide_dir"], "web")
        with patch.dict(os.environ, self.env):
            self.assertEqual(
                projects.refreshed(updated["repos"])[0]["guides"], ["web/AGENTS.md"]
            )
            del updated["repos"][0]["guide_dir"]
            self.assertEqual(
                projects.refreshed(updated["repos"])[0]["guides"], ["web/AGENTS.md"]
            )

    def test_linked_worktree_blocked_before_registration(self):
        linked = self.repo.parent / "linked"
        subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "worktree",
                "add",
                "-qb",
                "side",
                str(linked),
            ],
            env=self.env,
            check=True,
        )
        result = json.loads(self.cli_proc("inspect", "--json", cwd=linked).stdout)
        self.assertIn("独立", str(result["git"]["blockers"]))
        self.assertFalse(result["recommendations"]["auto_merge_eligible"])
        self.assertFalse(result["recommendations"]["agent_repair_eligible"])
        self.assertEqual(
            self.cli_proc(
                "init", "--allow-model-data", "--json", cwd=linked
            ).returncode,
            1,
        )
        self.assertEqual(self.cli_proc("projects").stdout, "")

    def test_multirepo_init_rejects_explicit_auto_merge(self):
        proc = self.cli_proc(
            "init",
            "--allow-model-data",
            "--access",
            "lan",
            "--repo",
            str(self.extra_repo),
            "--auto-merge",
            "--no-input",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("多仓库项目不支持确认后自动合入", proc.stderr + proc.stdout)

    def test_json_failures_are_machine_readable(self):
        for args in [
            ("init", "--allow-model-data", "--branch", "missing"),
            ("init", "--allow-model-data", "--branch", "  "),
            ("inspect", "missing"),
            ("init", "--access", "invalid"),
            ("static-preview", "show", "--unknown"),
        ]:
            proc = self.cli_proc(*args, "--json")
            self.assertNotEqual(proc.returncode, 0)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ok"])
            self.assertTrue(data["error"])
            self.assertIn(data["error_kind"], ("argument", "operation"))

    def test_inspect_registered_settings_and_repeat_init_preserves_them(self):
        with patch.dict(os.environ, self.env, clear=True):
            db.setup()
            with db.connect(write=True) as conn:
                db.save_setting(
                    conn,
                    "cloudflare",
                    Cloudflare(
                        hostname="demo.example.org",
                        team="demo",
                        aud="a" * 24,
                        admin_email="test@example.org",
                    ).model_dump_json(),
                )
        initial = json.loads(
            self.cli_proc(
                "init",
                "--allow-model-data",
                "--access",
                "both",
                "--branch",
                "release",
                "--no-auto-merge",
                "--json",
            ).stdout
        )
        self.assertTrue(initial["ok"])
        self.cli_proc("pause")
        report = json.loads(self.cli_proc("inspect", "--json").stdout)
        registration = report["registration"]
        self.assertEqual(registration["main_branch"], "release")
        self.assertEqual(registration["access"], "both")
        self.assertFalse(registration["enabled"])
        self.assertFalse(report["recommendations"]["agent_repair_eligible"])
        repeated = json.loads(self.cli_proc("init", "--json").stdout)
        for key in ("access", "enabled", "auto_merge", "main_branch"):
            self.assertEqual(repeated[key], registration[key])
        failed = self.cli_proc(
            "init", "--allow-model-data", "--repo", str(self.extra_repo), "--json"
        )
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("release", json.loads(failed.stdout)["error"])
        subprocess.run(
            ["git", "-C", str(self.extra_repo), "branch", "release"],
            env=self.env,
            check=True,
        )
        added = self.cli_proc(
            "init", "--allow-model-data", "--repo", str(self.extra_repo), "--json"
        )
        self.assertEqual(added.returncode, 0, added.stderr)
        report = json.loads(self.cli_proc("inspect", "--json").stdout)
        self.assertEqual(report["registration"]["repo_count"], 2)
        self.assertFalse(report["recommendations"]["auto_merge_eligible"])
        shared = self.cli_proc(
            "init",
            "--json",
            "--allow-shared-repo",
            "--allow-model-data",
            cwd=self.extra_repo,
        )
        self.assertNotEqual(shared.returncode, 0)
        self.assertIn("外网项目不能", json.loads(shared.stdout)["error"])

    def test_doctor_handles_bad_http_and_missing_fd(self):
        good = {"service": "bugpilot", "version": bugpilot.__version__}
        with (
            patch.dict(os.environ, {**self.env, "BUGPILOT_LAN_IP": ""}, clear=True),
            patch("ssl.create_default_context"),
            patch("bugpilot.host._macos_desktop_session", return_value=True),
            patch(
                "bugpilot.__main__.shutil.which",
                side_effect=lambda name: (
                    None
                    if name == "fd"
                    else str(Path(self.env["PATH"].split(":")[0]) / name)
                ),
            ),
        ):
            for status, body, healthy in [
                (200, good, True),
                (503, good, False),
                (200, [], False),
            ]:
                out = io.StringIO()
                with (
                    patch("httpx.get", return_value=httpx.Response(status, json=body)),
                    redirect_stdout(out),
                ):
                    self.assertEqual(main(["doctor", "--json"]), 1)
                doc = json.loads(out.getvalue())
                self.assertFalse(doc["ok"])
                self.assertTrue(doc["agent"]["pi_ready"])
                self.assertIsNone(doc["tools"]["fd"])
                self.assertEqual(doc["services"]["api"]["healthy"], healthy)

    def test_cert_cli_show_export_and_non_interactive_trust_guard(self):
        missing = self.cli_proc("cert", "--json")
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(json.loads(missing.stdout)["available"])

        self.assertFalse(self.home.exists())
        self.home.mkdir(mode=0o700)
        pki = self.home / "caddy/data/caddy/pki/authorities/local"
        pki.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "/usr/bin/openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-keyout",
                str(pki / "root.key"),
                "-out",
                str(pki / "root.crt"),
                "-days",
                "7",
                "-subj",
                "/CN=BugPilot CLI Test CA",
            ],
            check=True,
            capture_output=True,
        )
        shown = self.cli_proc("cert", "--json")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        payload = json.loads(shown.stdout)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["available"])
        self.assertEqual(payload["subject"], "BugPilot CLI Test CA")
        self.assertTrue(payload["setup_url"].endswith("/cert"))
        self.assertIn(payload["sha256"], payload["mac_command"])
        self.assertIn(payload["sha256"], payload["windows_command"])

        export_dir = self.home / "out-cert"
        exported = self.cli_proc("cert", "export", str(export_dir), "--json")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        exp_data = json.loads(exported.stdout)
        self.assertTrue(exp_data["ok"])
        self.assertEqual(len(exp_data["files"]), 4)
        self.assertFalse((export_dir / "root.key").exists())

        trust = self.cli_proc("cert", "trust-mac", "--no-input")
        self.assertNotEqual(trust.returncode, 0)
