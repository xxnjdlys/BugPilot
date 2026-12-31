import io
import json
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx

from bugpilot import db, site
from bugpilot.__main__ import main


class _TTYStdin(io.StringIO):
    def isatty(self) -> bool:
        return True


class SiteTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BUGPILOT_HOME=str(self.root)))
        db.setup()
        with db.connect(write=True) as conn:
            conn.execute(
                "INSERT INTO projects(id,name,access,root,repos) VALUES('A','A','lan','/A','[]')"
            )
        self.token = self.root / "site.token"
        self.account = "a" * 32
        self.apply = [
            "--apply",
            "--account-id",
            self.account,
            "--admin-email",
            "admin@example.org",
        ]
        self.calls = []
        self.results = {
            "workers/subdomain": {"subdomain": "example"},
            "access/organizations": {"auth_domain": "test.cloudflareaccess.com"},
            "access/identity_providers": [{"type": "onetimepin", "id": "otp"}],
            "cfd_tunnel": {"id": "tunnel"},
            "cfd_tunnel/tunnel/token": "private-tunnel-fixture",
            "connectivity/directory/services": {"service_id": "service"},
            "workers/workers": {"id": "worker"},
            "access/policies": {"id": "policy", "reusable": True},
            "access/apps": {"id": "app", "aud": "a" * 64},
            "workers/workers/worker/versions": {"id": "version"},
            "workers/scripts/bugpilot-123456/deployments": {},
            "workers/workers/worker": {},
        }
        self.login = httpx.Response(
            302,
            headers={
                "location": "https://test.cloudflareaccess.com/cdn-cgi/access/login/bugpilot-123456.example.workers.dev"
            },
        )
        client = httpx.Client
        self.enterContext(
            patch.object(
                site.httpx,
                "Client",
                side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(self.handle), **kw
                ),
            )
        )
        self.enterContext(
            patch.object(site.secrets, "token_hex", return_value="123456")
        )
        self.enterContext(patch.object(site.time, "sleep"))
        self.enterContext(patch("sys.stdin", _TTYStdin()))
        self.connector = self.enterContext(
            patch.object(site, "connector", return_value="/usr/bin/cloudflared")
        )
        self.prompt = self.enterContext(
            patch.object(site.getpass, "getpass", return_value="private-api-fixture")
        )
        self.execve = self.enterContext(
            patch.object(site.os, "execve", side_effect=SystemExit(0))
        )

    def handle(self, request):
        if request.url.host == "127.0.0.1":
            self.assertEqual(str(request.url), "http://127.0.0.1:18762/healthz")
            self.assertNotIn("authorization", request.headers)
            return httpx.Response(self.results.get("local", 403))
        if request.url.host != "api.cloudflare.com":
            self.assertEqual(
                str(request.url), "https://bugpilot-123456.example.workers.dev/healthz"
            )
            self.assertNotIn("authorization", request.headers)
            return self.login
        self.assertEqual(request.headers["authorization"], "Bearer private-api-fixture")
        prefix = f"/client/v4/accounts/{self.account}/"
        self.assertTrue(request.url.path.startswith(prefix))
        path = request.url.path.removeprefix(prefix)
        self.calls.append(
            (request.method, path, json.loads(request.content or b"null"))
        )
        if request.method == "DELETE":
            return httpx.Response(204)
        result = self.results[path]
        if isinstance(result, Exception):
            raise result
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json={"success": True, "result": result})

    def cli(self, *args, code=0):
        out = io.StringIO()
        previous = os.umask(0o077)
        try:
            with redirect_stdout(out), redirect_stderr(out):
                result = main(["site", *args])
        finally:
            os.umask(previous)
        self.assertNotIn("private-api-fixture", out.getvalue())
        self.assertNotIn("private-tunnel-fixture", out.getvalue())
        self.assertEqual(result, code, out.getvalue())
        return out.getvalue()

    def test_local_check_invalid_input_and_missing_connector_never_contact_cloudflare(
        self,
    ):
        self.assertIn("本机检查", self.cli())
        self.cli("--connect", code=1)
        self.cli("--apply", code=1)
        self.cli(*self.apply, "--allow-email", "*@example.org", code=1)
        self.results["local"] = 200
        self.assertIn("拒绝匿名请求", self.cli(*self.apply, code=1))
        self.connector.side_effect = RuntimeError("缺少 cloudflared")
        self.assertIn("缺少 cloudflared", self.cli(*self.apply, code=1))
        self.prompt.assert_not_called()
        self.execve.assert_not_called()
        self.assertEqual(self.calls, [])
        self.assertFalse(self.token.exists())

    def test_provisions_private_binding_and_access_before_enabling_the_site(self):
        self.cli(*self.apply, "--allow-email", "test@example.org")
        self.execve.assert_not_called()
        self.assertEqual(self.token.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.token.read_text(), "private-tunnel-fixture")
        with db.connect() as conn:
            profile = db.cloud(conn)
            self.assertEqual(profile.hostname, "bugpilot-123456.example.workers.dev")
            self.assertEqual((profile.team, profile.aud), ("test", "a" * 64))
            self.assertEqual(
                conn.execute("SELECT access FROM projects").fetchone()[0], "lan"
            )
            self.assertNotIn("private-", "".join(conn.iterdump()))
        bodies = {path: body for method, path, body in self.calls if method == "POST"}
        service = bodies["connectivity/directory/services"]
        self.assertEqual(
            service["host"], {"ipv4": "127.0.0.1", "network": {"tunnel_id": "tunnel"}}
        )
        self.assertEqual(service["http_port"], 18762)
        self.assertFalse(bodies["workers/workers"]["subdomain"]["enabled"])
        access = bodies["access/apps"]
        self.assertEqual(
            access["destinations"], [{"type": "worker", "worker_id": "worker"}]
        )
        self.assertEqual(access["allowed_idps"], ["otp"])
        self.assertEqual(access["policies"], [{"id": "policy", "precedence": 1}])
        self.assertEqual(bodies["access/policies"]["decision"], "allow")
        self.assertEqual(
            bodies["access/policies"]["include"],
            [
                {"email": {"email": email}}
                for email in ("admin@example.org", "test@example.org")
            ],
        )
        self.assertEqual(list(bodies)[-3], "access/apps")
        self.assertEqual(
            self.calls[-1],
            (
                "PATCH",
                "workers/workers/worker",
                {"subdomain": {"enabled": True, "previews_enabled": False}},
            ),
        )
        self.assertIn("拒绝覆盖", self.cli(*self.apply, code=1))
        self.prompt.assert_called_once()
        self.token.chmod(0o644)
        self.cli("--connect", code=1)
        self.execve.assert_not_called()
        self.token.chmod(0o600)
        with self.assertRaises(SystemExit):
            self.cli("--connect")
        _, argv, env = self.execve.call_args.args
        self.assertEqual(argv[-2:], ["--token-file", str(self.token)])
        self.assertNotIn("private-", repr((argv, env)))

    def test_template_is_private_and_never_overwrites_an_edited_config(self):
        self.cli("--init-config")
        path = self.root / "site.toml"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertIn("account_id", self.cli(code=1))
        path.write_text('api_token = "private-api-fixture"\n')
        self.cli("--init-config", code=1)
        self.assertIn("private-api-fixture", path.read_text())
        self.assertFalse(self.calls)

    def test_update_redeploys_gateway_script_preserving_access_and_vpc_binding(self):
        # Refuse --update before any managed site exists.
        self.assertIn(
            "受管站点", self.cli("--update", "--account-id", self.account, code=1)
        )

        # Provision managed site first.
        self.cli(*self.apply)
        self.calls.clear()
        self.results["access/apps"] = [{"id": "app", "aud": "a" * 64}]
        self.results["access/apps/app"] = {
            "id": "app",
            "aud": "a" * 64,
            "name": "bugpilot-123456",
            "type": "self_hosted",
            "destinations": [{"type": "worker", "worker_id": "worker"}],
            "policies": [{"id": "policy"}],
        }
        self.results["connectivity/directory/services"] = {
            "items": [{"name": "bugpilot-123456", "service_id": "service"}]
        }

        out = self.cli("--update", "--account-id", self.account)
        self.assertIn("已更新外网网关", out)
        methods_paths = [(m, p) for m, p, _ in self.calls]
        self.assertIn(("POST", "workers/workers/worker/versions"), methods_paths)
        self.assertIn(
            ("POST", "workers/scripts/bugpilot-123456/deployments"), methods_paths
        )
        # Never creates a new tunnel or overwrites Access policies during --update.
        self.assertNotIn(("POST", "cfd_tunnel"), methods_paths)
        self.assertNotIn(("POST", "access/policies"), methods_paths)

    def test_no_input_never_prompts_or_provisions_without_a_token(self):
        self.assertIn("api_token", self.cli(*self.apply, "--no-input", code=1))
        self.prompt.assert_not_called()
        self.assertFalse(self.calls)
        self.cli(*self.apply)
        self.calls.clear()
        self.prompt.reset_mock()
        self.assertIn(
            "api_token",
            self.cli("--update", "--account-id", self.account, "--no-input", code=1),
        )
        self.prompt.assert_not_called()
        self.assertFalse(self.calls)

    def test_file_provisioning_does_not_prompt_or_log_the_token(self):
        self.cli("--init-config")
        path = self.root / "site.toml"
        path.write_text(
            f'account_id = "{self.account}"\n'
            'admin_email = "admin@example.org"\n'
            'api_token = "private-api-fixture"\n'
            'allow_emails = ["other@example.org"]\n'
            'workers_subdomain = "example.workers.dev"\n'
            'team = "test.cloudflareaccess.com"\n'
        )
        self.assertIn("本地格式检查通过", self.cli())
        self.assertFalse(self.calls)
        self.cli("--apply")
        self.prompt.assert_not_called()
        policy = next(
            body for _, route, body in self.calls if route == "access/policies"
        )
        self.assertEqual(
            policy["include"][1], {"email": {"email": "other@example.org"}}
        )
        with db.connect() as conn:
            self.assertEqual(db.cloud(conn).admin_email, "admin@example.org")
            self.assertNotIn("private-api-fixture", "".join(conn.iterdump()))

    def test_invalid_or_public_config_is_rejected_without_echoing_its_contents(self):
        self.cli("--init-config")
        path = self.root / "site.toml"
        for invalid in (
            'api_token = "private-api-fixture',
            'api_token = ["private-api-fixture"]',
            'bad_key = "private-api-fixture"',
        ):
            path.write_text(invalid)
            self.assertIn("site.toml 格式错误", self.cli("--apply", code=1))
        path.chmod(0o644)
        self.assertIn("0600", self.cli("--apply", code=1))
        path.rename(self.root / "other")
        path.symlink_to(self.root / "other")
        self.cli("--apply", code=1)
        self.prompt.assert_not_called()
        self.assertFalse(self.calls)

    def test_wrong_account_labels_stop_before_cloud_writes_and_cli_never_merges(self):
        self.cli("--init-config")
        path = self.root / "site.toml"
        for field in ("team", "workers_subdomain"):
            path.write_text(
                f'account_id = "{self.account}"\nadmin_email = "admin@example.org"\n{field} = "wrong"\n'
            )
            self.assertIn("不一致", self.cli("--apply", code=1))
            self.assertTrue(all(method == "GET" for method, _, _ in self.calls))
        path.write_text(
            'api_token = "private-api-fixture"\nallow_emails = ["unrelated@example.org"]\n'
        )
        self.prompt.reset_mock()
        self.cli(*self.apply)
        self.prompt.assert_called_once()
        policy = next(
            body for _, route, body in self.calls if route == "access/policies"
        )
        self.assertEqual(len(policy["include"]), 1)

    def test_echo_fallback_stops_before_reading_a_token(self):
        import warnings

        def unsafe_prompt(prompt):
            warnings.warn("echo enabled", site.getpass.GetPassWarning)
            self.fail("continued with visible token input")

        self.prompt.side_effect = unsafe_prompt
        self.assertIn("无法隐藏", self.cli(*self.apply, code=1))
        self.assertFalse(self.calls)

    def test_lost_create_response_records_name_and_blocks_duplicate_apply(self):
        self.results["access/apps"] = httpx.ReadTimeout("private-api-fixture")
        self.assertIn("结果不明", self.cli(*self.apply, code=1))
        self.assertFalse(self.token.exists())
        self.assertEqual(
            (self.root / "site.pending").read_text().strip(), "bugpilot-123456"
        )
        self.assertIn("不要重复创建", self.cli(*self.apply, code=1))
        self.prompt.assert_called_once()
        self.assertEqual(sum(method == "DELETE" for method, _, _ in self.calls), 4)

    def test_interruption_after_commit_does_not_destroy_saved_credentials(self):
        with self.assertRaises(KeyboardInterrupt):
            with site.attempt("bugpilot-test") as undo:
                undo.callback(self.fail, "rolled back a committed site")
                with db.connect(write=True) as conn:
                    db.save_setting(
                        conn, "site_host", "bugpilot-test.example.workers.dev"
                    )
                raise KeyboardInterrupt
        self.assertFalse((self.root / "site.pending").exists())

    def test_missing_pin_does_not_create_resources(self):
        self.results["access/identity_providers"] = []
        self.assertIn("One-time PIN", self.cli(*self.apply, code=1))
        self.assertTrue(all(method == "GET" for method, _, _ in self.calls))
        self.assertFalse(self.token.exists())

    def test_api_failure_does_not_disclose_tokens_or_leave_partial_configuration(self):
        self.results["access/apps"] = httpx.Response(403, text="private-api-fixture")
        self.assertIn("HTTP 403", self.cli(*self.apply, code=1))
        self.assertNotIn("PATCH", [call[0] for call in self.calls])
        self.assertEqual(
            [p for method, p, _ in self.calls if method == "DELETE"],
            [
                "access/policies/policy",
                "workers/workers/worker",
                "connectivity/directory/services/service",
                "cfd_tunnel/tunnel",
            ],
        )
        with db.connect() as conn:
            self.assertIsNone(db.cloud(conn))
        self.assertFalse(self.token.exists())

    def test_public_success_or_wrong_login_domain_rolls_back_and_keeps_lan_only(self):
        for response in (
            httpx.Response(200),
            httpx.Response(
                302,
                headers={
                    "location": "https://wrong.cloudflareaccess.com/cdn-cgi/access/login/site"
                },
            ),
        ):
            self.login = response
            self.calls.clear()
            self.assertIn("拒绝启用", self.cli(*self.apply, code=1))
            self.assertEqual(sum(method == "DELETE" for method, _, _ in self.calls), 5)
            with db.connect() as conn:
                self.assertIsNone(db.cloud(conn))
            self.assertFalse(self.token.exists())


class MemberAccessTest(unittest.TestCase):
    hostname = "bugpilot-0123456789ab.example.workers.dev"
    name = hostname.split(".")[0]
    admin = "admin@example.org"
    member = "new.member+bugpilot@example.org"
    app_path = "access/apps/app-id"
    policy_path = "access/policies/policy-id"
    prefix = f"https://api.cloudflare.com/client/v4/accounts/{'a' * 32}/"
    secret = "private-test-token"

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BUGPILOT_HOME=str(self.root)))
        self.path = self.root / "site.toml"
        self.settings = f'account_id = "{"a" * 32}"\napi_token = "{self.secret}"\n'
        self.path.write_text(self.settings)
        self.path.chmod(0o600)
        self.config = site.Cloudflare(
            hostname=self.hostname, aud="a" * 64, team="test", admin_email=self.admin
        )
        self.app = {
            "id": "app-id",
            "aud": self.config.aud,
            "name": self.name,
            "type": "self_hosted",
            "destinations": [{"type": "worker", "worker_id": "worker-id"}],
            "policies": [{"id": "policy-id", "precedence": 1}],
        }
        self.policy = {
            "id": "policy-id",
            "name": self.name,
            "decision": "allow",
            "reusable": True,
            "app_count": 1,
            "include": self.include(self.admin.upper(), "prior@example.org"),
            "require": [],
            "exclude": [],
            "created_at": "fixture",
            "updated_at": "fixture",
            "uid": "policy-uid",
            "purpose_justification_required": False,
            "approval_groups": None,
        }
        self.apps = [
            {"id": "unrelated-id", "aud": "unrelated-audience"},
            {"id": self.app["id"], "aud": self.config.aud},
        ]
        self.calls = []
        self.responses = {}
        self.apply_put = True
        client = httpx.Client
        self.enterContext(
            patch.object(
                site.httpx,
                "Client",
                side_effect=lambda **kw: client(
                    transport=httpx.MockTransport(self.handle), **kw
                ),
            )
        )

    @staticmethod
    def include(*emails):
        return [{"email": {"email": email}} for email in emails]

    def handle(self, request):
        self.assertEqual(request.headers["authorization"], f"Bearer {self.secret}")
        url = str(request.url)
        self.assertTrue(url.startswith(self.prefix), url)
        path = url.removeprefix(self.prefix).split("?", 1)[0]
        method = request.method
        body = json.loads(request.content or b"null")
        self.calls.append((method, path, body))
        self.assertLessEqual(max(request.extensions["timeout"].values()), 3)
        if path == "access/apps":
            self.assertEqual(request.url.params.get("aud"), self.config.aud)
        result = self.responses.get((method, path))
        if isinstance(result, Exception):
            raise result
        if isinstance(result, httpx.Response):
            return result
        if method == "PUT":
            self.assertEqual(path, self.policy_path)
            if self.apply_put:
                self.policy.update(body)
            # A successful PUT response alone is not evidence the update persisted.
            result = body
        else:
            self.assertEqual(method, "GET")
            result = {
                "access/apps": self.apps,
                self.app_path: self.app,
                self.policy_path: self.policy,
            }[path]
        return httpx.Response(200, json={"success": True, "result": result})

    def assert_rejected(self, email=None):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(out),
            self.assertRaises(RuntimeError) as raised,
        ):
            site.allow_member(self.config, self.member if email is None else email)
        visible = out.getvalue() + "".join(traceback.format_exception(raised.exception))
        for private in (self.secret, "remote-secret", self.member, self.admin):
            self.assertNotIn(private, visible)
        self.assertIsNone(raised.exception.__cause__)

    def test_adds_email_and_reads_policy_back_without_changing_local_config(self):
        original = self.policy["include"].copy()
        self.assertIsNone(site.allow_member(self.config, self.member))
        self.assertEqual(
            self.calls,
            [
                ("GET", "access/apps", None),
                ("GET", self.app_path, None),
                ("GET", self.policy_path, None),
                (
                    "PUT",
                    self.policy_path,
                    {
                        "name": self.name,
                        "decision": "allow",
                        "include": original + self.include(self.member),
                        "require": [],
                        "exclude": [],
                    },
                ),
                ("GET", self.policy_path, None),
            ],
        )
        self.assertEqual(self.path.read_text(), self.settings)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.root / "site.token").exists())

    def test_existing_email_is_idempotent_case_insensitively(self):
        self.assertIsNone(site.allow_member(self.config, "PRIOR@EXAMPLE.ORG"))
        self.assertEqual([method for method, _, _ in self.calls], ["GET", "GET", "GET"])

    def test_rejects_invalid_addresses_and_unmanaged_hostnames_before_http(self):
        for email in (
            "*@example.org",
            "name?@example.org",
            "ü@example.org",
            "name..last@example.org",
            "name@-example.org",
            "name@example.org\n",
            "a" * 65 + "@example.org",
        ):
            with self.subTest(email=email):
                self.assert_rejected(email)
        for hostname in ("example.org", "bugpilot-not-random.example.workers.dev"):
            with self.subTest(hostname=hostname):
                self.config.hostname = hostname
                self.assert_rejected()
        self.assertEqual(self.calls, [])

    def test_rejects_missing_invalid_or_insecure_config_without_http(self):
        self.path.unlink()
        self.assert_rejected()
        for text in (
            'account_id = "bad-id"\n',
            self.settings + 'team = "unterminated',
            self.settings.replace(self.secret, ""),
        ):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.path.chmod(0o600)
                self.assert_rejected()
        self.path.write_text(self.settings)
        self.path.chmod(0o644)
        self.assert_rejected()
        self.assertEqual(self.calls, [])

    def test_rejects_missing_duplicate_or_unexpected_application(self):
        initial = self.apps.copy()
        for apps in (
            [],
            initial + [{"id": "copy", "aud": self.config.aud}],
            [{"id": "../policy-id", "aud": self.config.aud}],
        ):
            with self.subTest(apps=apps):
                self.apps = apps
                self.assert_rejected()
        self.apps = initial
        for field, value in (
            ("id", "other-app"),
            ("aud", "other-aud"),
            ("name", "other-app"),
            ("destinations", [{"type": "public", "uri": self.hostname}]),
            ("destinations", self.app["destinations"] * 2),
            ("destinations", [{"type": "worker", "worker_id": ""}]),
            ("policies", self.app["policies"] * 2),
            ("policies", [{"id": "../policy-id"}]),
        ):
            with self.subTest(field=field, value=value):
                with patch.dict(self.app, {field: value}):
                    self.assert_rejected()
        self.assertTrue(all(method == "GET" for method, _, _ in self.calls))
        self.assertNotIn(self.policy_path, [route for _, route, _ in self.calls])

    def test_rejects_shared_mismatched_or_complex_policy_without_put(self):
        for field, value in (
            ("id", "other-policy"),
            ("name", "other-site"),
            ("app_count", 2),
            ("app_count", True),
            ("reusable", False),
            ("decision", "bypass"),
            ("include", self.include(self.member)),
            ("include", self.include(self.admin, "*@example.org")),
            ("include", self.include(self.admin) + [{"everyone": {}}]),
            ("include", self.include(self.admin) + [{"email": {"email": 1}}]),
            ("require", [{"device_posture": {"integration_uid": "other"}}]),
            ("exclude", self.include("blocked@example.org")),
            ("purpose_justification_required", True),
            ("unknown_option", "remote-secret"),
        ):
            with self.subTest(field=field, value=value):
                with patch.dict(self.policy, {field: value}):
                    self.assert_rejected()
        self.assertTrue(all(method == "GET" for method, _, _ in self.calls))

    def test_permission_and_transport_failures_have_no_sensitive_output(self):
        for request, response in (
            (("GET", "access/apps"), httpx.Response(403, text=self.secret)),
            (("GET", self.app_path), httpx.ReadTimeout(f"remote-secret {self.member}")),
            (("GET", self.policy_path), httpx.Response(200, json=["remote-secret"])),
            (("PUT", self.policy_path), httpx.Response(403, text=self.member)),
            (
                ("PUT", self.policy_path),
                httpx.Response(302, headers={"location": "https://example.org/"}),
            ),
        ):
            with self.subTest(request=request, response=response):
                self.responses = {request: response}
                self.calls.clear()
                self.assert_rejected()
                self.assertEqual(self.calls[-1][:2], request)

    def test_rejects_readback_that_loses_the_new_or_an_existing_address(self):
        self.apply_put = False
        self.assert_rejected()
        self.assertEqual(self.calls[-1], ("GET", self.policy_path, None))
        handle = self.handle

        def lose_existing(request):
            response = handle(request)
            if request.method == "PUT":
                self.policy["include"] = self.include(self.admin, self.member)
            return response

        with patch.object(self, "handle", side_effect=lose_existing):
            self.assert_rejected()
        self.assertEqual(self.calls[-1], ("GET", self.policy_path, None))

    def test_busy_lock_prevents_http_and_retry_preserves_prior_invite(self):
        site.allow_member(self.config, self.member)
        self.calls.clear()
        lock = self.root / "site-members.lock"
        self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
        hold_lock = (
            "import fcntl, sys\n"
            "with open(sys.argv[1], 'rb') as lock:\n"
            "    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.read()\n"
        )
        with subprocess.Popen(
            [sys.executable, "-I", "-c", hold_lock, str(lock)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as holder:
            self.assertEqual(holder.stdout.readline(), "locked\n")
            self.assert_rejected("second@example.org")
            self.assertEqual(self.calls, [])
            holder.communicate(timeout=2)
            self.assertEqual(holder.returncode, 0)
        site.allow_member(self.config, "second@example.org")
        self.assertEqual(
            self.policy["include"][-2:], self.include(self.member, "second@example.org")
        )


class CustomExternalPortSiteTest(unittest.TestCase):
    def test_check_origin_uses_configured_external_port(self):
        seen = []

        def handle(request):
            seen.append(str(request.url))
            return httpx.Response(403)

        real_client = httpx.Client

        def fake_client(*args, **kwargs):
            return real_client(*args, transport=httpx.MockTransport(handle), **kwargs)

        with (
            patch.dict(os.environ, {"BUGPILOT_EXTERNAL_PORT": "19762"}),
            patch.object(site.httpx, "Client", fake_client),
        ):
            site.check_origin()
        self.assertEqual(seen, ["http://127.0.0.1:19762/healthz"])
