"""自有局域网域名真证书：阿里云 Alidns / Cloudflare DNS、ACME v2 DNS-01、Caddy 双块与自动续期。

全部在临时 BUGPILOT_HOME 内用本地 Mock Transport 与本地临时 CA 运行，不访问真实公网、不消耗
Let's Encrypt 额度。"""

from __future__ import annotations

import base64
import io
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import httpx

from bugpilot import db, domain, preview, security
from bugpilot.previews import static as static_preview


def _load_install_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "install.py"
    spec = importlib.util.spec_from_file_location("bugpilot_install_mod", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _self_signed_cert(hostname: str, *, days: int = 90) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mock Let's Encrypt")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)]))
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(hours=1))
        .not_valid_after(now + timedelta(days=days))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return cert_pem, key_pem


class _MockAcmeServer:
    """In-memory RFC 8555 ACME v2 server backed by httpx.MockTransport."""

    def __init__(self, *, cert_days: int = 90, inject_bad_nonce_once: bool = True):
        self.base = "https://acme.mock.test"
        self.cert_days = cert_days
        self.bad_nonce_pending = inject_bad_nonce_once
        self.ca_key = ec.generate_private_key(ec.SECP256R1())
        self.nonces: set[str] = set()
        self.nonce_seq = 0
        self.challenge_token = "tok-dns01-0123456789abcdef"
        self.authz_statuses: dict[str, str] = {}
        self.order_hosts: list[str] = []
        self.issued_cert_pem = b""
        self.requests: list[tuple[str, str]] = []

    def _next_nonce(self) -> str:
        self.nonce_seq += 1
        n = f"nonce-{self.nonce_seq}"
        self.nonces.add(n)
        return n

    @staticmethod
    def _pad(s: str) -> str:
        return s + "=" * (-len(s) % 4)

    @classmethod
    def _decode_jws(cls, body: bytes) -> tuple[dict, bytes]:
        obj = json.loads(body.decode("utf-8"))
        protected = json.loads(base64.urlsafe_b64decode(cls._pad(obj["protected"])))
        payload = (
            base64.urlsafe_b64decode(cls._pad(obj["payload"]))
            if obj["payload"]
            else b""
        )
        sig = base64.urlsafe_b64decode(cls._pad(obj["signature"]))
        assert len(sig) == 64, "ES256 signature must be 64-byte raw r||s"
        return protected, payload

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if path == "/directory":
            return httpx.Response(
                200,
                json={
                    "newNonce": f"{self.base}/new-nonce",
                    "newAccount": f"{self.base}/new-acct",
                    "newOrder": f"{self.base}/new-order",
                },
            )
        if path == "/new-nonce":
            return httpx.Response(200, headers={"Replay-Nonce": self._next_nonce()})

        protected, payload = self._decode_jws(request.content)
        if self.bad_nonce_pending and path == "/new-order":
            self.bad_nonce_pending = False
            return httpx.Response(
                400,
                headers={"Replay-Nonce": self._next_nonce()},
                json={"type": "urn:ietf:params:acme:error:badNonce"},
            )
        nonce = protected.get("nonce", "")
        assert nonce in self.nonces
        self.nonces.discard(nonce)
        headers = {"Replay-Nonce": self._next_nonce()}

        if path == "/new-acct":
            headers["Location"] = f"{self.base}/acct/1"
            return httpx.Response(201, headers=headers, json={"status": "valid"})
        if path == "/new-order":
            data = json.loads(payload)
            self.order_hosts = [item["value"] for item in data["identifiers"]]
            self.authz_statuses = {
                str(idx + 1): "pending" for idx in range(len(self.order_hosts))
            }
            headers["Location"] = f"{self.base}/order/1"
            return httpx.Response(
                201,
                headers=headers,
                json={
                    "status": "pending",
                    "authorizations": [
                        f"{self.base}/authz/{idx + 1}"
                        for idx in range(len(self.order_hosts))
                    ],
                    "finalize": f"{self.base}/order/1/finalize",
                },
            )
        if path.startswith("/authz/"):
            aid = path.rsplit("/", 1)[-1]
            idx = int(aid) - 1
            ident_val = (
                self.order_hosts[idx] if 0 <= idx < len(self.order_hosts) else ""
            )
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "status": self.authz_statuses.get(aid, "pending"),
                    "identifier": {"type": "dns", "value": ident_val},
                    "challenges": [
                        {
                            "type": "dns-01",
                            "token": f"{self.challenge_token}-{aid}",
                            "url": f"{self.base}/chall/{aid}",
                        }
                    ],
                },
            )
        if path.startswith("/chall/"):
            aid = path.rsplit("/", 1)[-1]
            self.authz_statuses[aid] = "valid"
            return httpx.Response(200, headers=headers, json={"status": "valid"})
        if path == "/order/1/finalize":
            data = json.loads(payload)
            csr = x509.load_der_x509_csr(
                base64.urlsafe_b64decode(self._pad(data["csr"]))
            )
            now = datetime.now(UTC)
            cert = (
                x509.CertificateBuilder()
                .subject_name(csr.subject)
                .issuer_name(
                    x509.Name(
                        [x509.NameAttribute(NameOID.COMMON_NAME, "Mock Let's Encrypt")]
                    )
                )
                .public_key(csr.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(minutes=5))
                .not_valid_after(now + timedelta(days=self.cert_days))
                .add_extension(
                    x509.SubjectAlternativeName(
                        [x509.DNSName(h) for h in self.order_hosts]
                    ),
                    critical=False,
                )
                .sign(self.ca_key, hashes.SHA256())
            )
            self.issued_cert_pem = cert.public_bytes(serialization.Encoding.PEM)
            return httpx.Response(
                200,
                headers=headers,
                json={"status": "valid", "certificate": f"{self.base}/cert/1"},
            )
        if path == "/cert/1":
            return httpx.Response(
                200,
                headers=headers,
                content=self.issued_cert_pem,
            )
        return httpx.Response(404, headers=headers)


class _RecordingDnsProvider(domain.DnsProvider):
    name: domain.ProviderName = "aliyun"

    def __init__(self, zone_name: str = "example.com"):
        self.zone_name = zone_name
        self.a_records: dict[str, str] = {}
        self.deleted_a: list[str] = []
        self.txt_records: dict[str, tuple[str, str]] = {}
        self.created_txt: list[tuple[str, str]] = []
        self.deleted_txt: list[str] = []
        self._seq = 0

    def resolve_zone(self, hostname: str) -> tuple[str, str]:
        return self.zone_name, "z1"

    def upsert_a_record(
        self, zone_name: str, zone_id: str, hostname: str, ip: str
    ) -> str:
        prev = self.a_records.get(hostname, "")
        self.a_records[hostname] = ip
        return prev

    def delete_a_record(self, zone_name: str, zone_id: str, hostname: str) -> None:
        if hostname in self.a_records:
            del self.a_records[hostname]
            self.deleted_a.append(hostname)

    def create_txt_record(
        self, zone_name: str, zone_id: str, fqdn: str, value: str
    ) -> str:
        self._seq += 1
        rid = f"txt-{self._seq}"
        self.txt_records[rid] = (fqdn, value)
        self.created_txt.append((fqdn, value))
        return rid

    def delete_txt_record(self, zone_name: str, zone_id: str, record_id: str) -> None:
        self.txt_records.pop(record_id, None)
        self.deleted_txt.append(record_id)


class DomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="bugpilot-domain-test-")
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir(mode=0o700)
        self.env_patch = patch.dict(
            os.environ,
            {
                "BUGPILOT_HOME": str(self.home),
                "BUGPILOT_LAN_IP": "192.168.10.20",
                "BUGPILOT_LAN_PORT": "8443",
            },
            clear=False,
        )
        self.env_patch.start()
        db.setup()

    def tearDown(self) -> None:
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_non_interactive_dns_never_prompts_or_removes_without_consent(self):
        from bugpilot import __main__ as cli

        def run(*args):
            out = io.StringIO()
            previous = os.umask(0o077)
            try:
                with redirect_stdout(out), redirect_stderr(out):
                    status = cli.main(["domain", *args])
            finally:
                os.umask(previous)
            return status, out.getvalue()

        with (
            patch.dict(
                os.environ,
                BUGPILOT_CF_DNS_TOKEN="",
                BUGPILOT_ALIYUN_ACCESS_KEY_ID="",
                BUGPILOT_ALIYUN_ACCESS_KEY_SECRET="",
            ),
            patch.object(
                cli, "_prompt_secret", side_effect=AssertionError("unexpected prompt")
            ),
            patch.object(
                cli, "confirm", side_effect=AssertionError("unexpected confirmation")
            ),
            patch.object(domain, "remove_domain", return_value=False) as remove,
            patch.object(domain, "setup_domain") as setup,
        ):
            for flag in ("--no-input", "--json"):
                status, out = run("remove", flag)
                self.assertEqual(status, 1)
                self.assertIn("--yes", out)
                for provider, missing in (
                    ("cloudflare", "BUGPILOT_CF_DNS_TOKEN"),
                    ("aliyun", "BUGPILOT_ALIYUN_ACCESS_KEY_SECRET"),
                ):
                    status, out = run(
                        "set",
                        "--provider",
                        provider,
                        "--hostname",
                        "test.example.com",
                        flag,
                    )
                    self.assertEqual(status, 1)
                    self.assertIn(missing, out)
                    if flag == "--json":
                        self.assertFalse(json.loads(out)["ok"])
            remove.assert_not_called()
            setup.assert_not_called()
            status, out = run("remove", "--yes", "--json")
            self.assertEqual(status, 0)
            self.assertFalse(json.loads(out)["removed"])
            remove.assert_called_once_with(reload_caddy=True)

    def test_aliyun_v3_signing_and_crud_with_cname_protection(self) -> None:
        records: list[dict[str, str]] = []
        calls: list[tuple[str, dict[str, str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            action = request.headers["x-acs-action"]
            auth = request.headers["Authorization"]
            self.assertTrue(
                auth.startswith("ACS3-HMAC-SHA256 Credential=AKIDTEST1234,")
            )
            self.assertEqual(request.headers["x-acs-version"], "2015-01-09")
            params = dict(request.url.params)
            calls.append((action, params))
            if action == "DescribeDomainInfo":
                if params["DomainName"] == "example.com":
                    return httpx.Response(200, json={"DomainName": "example.com"})
                return httpx.Response(
                    404, json={"Code": "InvalidDomainName.NoExist", "Message": "no"}
                )
            if action == "DescribeDomainRecords":
                return httpx.Response(
                    200, json={"DomainRecords": {"Record": list(records)}}
                )
            if action == "AddDomainRecord":
                self.assertEqual(params["TTL"], "600")
                rid = f"rec-{len(records) + 1}"
                records.append(
                    {
                        "RecordId": rid,
                        "RR": params["RR"],
                        "Type": params["Type"],
                        "Value": params["Value"],
                    }
                )
                return httpx.Response(200, json={"RecordId": rid})
            if action == "UpdateDomainRecord":
                for rec in records:
                    if rec["RecordId"] == params["RecordId"]:
                        rec["Value"] = params["Value"]
                return httpx.Response(200, json={"RecordId": params["RecordId"]})
            if action == "DeleteDomainRecord":
                records[:] = [r for r in records if r["RecordId"] != params["RecordId"]]
                return httpx.Response(200, json={"RecordId": params["RecordId"]})
            return httpx.Response(400, json={"Code": "Unknown"})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        provider = domain.AliyunDnsProvider(
            "AKIDTEST1234", "SECRETKEY123456", client=client
        )
        zone_name, zone_id = provider.resolve_zone("bugpilotlan.example.com")
        self.assertEqual(zone_name, "example.com")
        self.assertEqual(zone_id, "")

        # Create then update A record
        provider.upsert_a_record(
            zone_name, zone_id, "bugpilotlan.example.com", "192.168.10.20"
        )
        self.assertEqual(records[0]["RR"], "bugpilotlan")
        self.assertEqual(records[0]["Value"], "192.168.10.20")

        provider.upsert_a_record(
            zone_name, zone_id, "bugpilotlan.example.com", "192.168.10.99"
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["Value"], "192.168.10.99")

        # TXT create & delete
        txt_id = provider.create_txt_record(
            zone_name, zone_id, "_acme-challenge.bugpilotlan.example.com", "digest-val"
        )
        self.assertTrue(any(r["RR"] == "_acme-challenge.bugpilotlan" for r in records))
        provider.delete_txt_record(zone_name, zone_id, txt_id)
        self.assertFalse(any(r["Type"] == "TXT" for r in records))

        # CNAME collision must be rejected
        records.append(
            {
                "RecordId": "rec-c",
                "RR": "ext",
                "Type": "CNAME",
                "Value": "t.cfargotunnel.com",
            }
        )
        with self.assertRaises(domain.DomainError):
            provider.upsert_a_record(
                zone_name, zone_id, "ext.example.com", "192.168.10.99"
            )

    def test_cloudflare_provider_gray_cloud_and_cname_protection(self) -> None:
        zone_id = "a" * 32
        records: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if request.method == "GET" and path.endswith("/zones"):
                name = request.url.params.get("name")
                res = (
                    [{"id": zone_id, "name": "example.com"}]
                    if name == "example.com"
                    else []
                )
                return httpx.Response(200, json={"success": True, "result": res})
            if request.method == "GET" and path.endswith("/dns_records"):
                return httpx.Response(
                    200, json={"success": True, "result": list(records)}
                )
            if request.method == "POST" and path.endswith("/dns_records"):
                body = json.loads(request.content)
                if body["type"] == "A":
                    self.assertIs(body["proxied"], False)
                rec = {"id": f"cf-{len(records) + 1}", **body}
                records.append(rec)
                return httpx.Response(200, json={"success": True, "result": rec})
            if request.method == "DELETE":
                rid = path.rsplit("/", 1)[-1]
                records[:] = [r for r in records if r["id"] != rid]
                return httpx.Response(
                    200, json={"success": True, "result": {"id": rid}}
                )
            return httpx.Response(404, json={"success": False})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        provider = domain.CloudflareDnsProvider("cf-token-12345678", client=client)
        zname, zid = provider.resolve_zone("lan.example.com")
        self.assertEqual((zname, zid), ("example.com", zone_id))
        provider.upsert_a_record(zname, zid, "lan.example.com", "192.168.10.20")
        self.assertEqual(records[0]["content"], "192.168.10.20")
        self.assertIs(records[0]["proxied"], False)

        records[:] = [
            {
                "id": "c1",
                "type": "CNAME",
                "name": "lan.example.com",
                "content": "x.test",
            }
        ]
        with self.assertRaises(domain.DomainError):
            provider.upsert_a_record(zname, zid, "lan.example.com", "192.168.10.20")

    def test_acme_setup_renewal_maintain_and_cleanup(self) -> None:
        acme_srv = _MockAcmeServer(cert_days=90, inject_bad_nonce_once=True)
        dns = _RecordingDnsProvider("example.com")
        mock_http = httpx.Client(transport=httpx.MockTransport(acme_srv.handle))
        real_acme_cls = domain.AcmeClient

        def make_acme(
            account_key, *, directory_url=domain.LETSENCRYPT_DIRECTORY, client=None
        ):
            return real_acme_cls(
                account_key,
                directory_url=f"{acme_srv.base}/directory",
                client=mock_http,
            )

        cfg = domain.DomainConfig(
            provider="aliyun",
            hostname="bugpilotlan.example.com",
            access_key_id="AKIDTEST1234",
            access_key_secret="SECRETKEY123456",
        )
        with patch.object(domain, "AcmeClient", side_effect=make_acme):
            info = domain.setup_domain(
                cfg,
                lan_ip="192.168.10.20",
                home=self.home,
                provider=dns,
                wait_dns=lambda _fqdn, _val: True,
                reload_caddy=False,
            )

        self.assertTrue(info.valid)
        self.assertEqual(info.hostname, "bugpilotlan.example.com")
        self.assertGreaterEqual(info.days_left, 88)
        self.assertEqual(dns.a_records["bugpilotlan.example.com"], "192.168.10.20")
        # Temporary TXT record must be cleaned up in finally
        self.assertEqual(len(dns.created_txt), 1)
        self.assertEqual(len(dns.deleted_txt), 1)
        self.assertEqual(dns.txt_records, {})
        # db.lan_url() & db.active_lan_domain() now use the custom trusted domain
        self.assertEqual(db.active_lan_domain(), "bugpilotlan.example.com")
        self.assertEqual(db.lan_url(), "https://bugpilotlan.example.com:8443")

        # Healthy cert (>30 days) with unchanged IP does nothing in maintain_if_needed
        res = domain.maintain_if_needed(
            home=self.home, provider=dns, reload_caddy=False
        )
        self.assertEqual(res, {"renewed": False, "dns_synced": False})

        # Simulate expiring cert (<=15 days) + drifted LAN IP -> auto sync & auto renew
        exp_cert, exp_key = _self_signed_cert("bugpilotlan.example.com", days=15)
        domain.fullchain_path(self.home).write_bytes(exp_cert)
        domain.privkey_path(self.home).write_bytes(exp_key)
        domain.save_state({"last_attempt_at": 0}, self.home)
        with (
            patch.dict(os.environ, {"BUGPILOT_LAN_IP": "192.168.10.88"}),
            patch.object(domain, "AcmeClient", side_effect=make_acme),
        ):
            res2 = domain.maintain_if_needed(
                home=self.home,
                provider=dns,
                wait_dns=lambda _fqdn, _val: True,
                reload_caddy=False,
            )
        self.assertEqual(res2, {"renewed": True, "dns_synced": True})
        self.assertEqual(dns.a_records["bugpilotlan.example.com"], "192.168.10.88")
        self.assertGreaterEqual(domain.inspect_cert(self.home).days_left, 88)

        # Removal restores IP-based LAN URL
        self.assertTrue(domain.remove_domain(home=self.home, reload_caddy=False))
        self.assertEqual(db.active_lan_domain(), "")
        self.assertEqual(db.lan_url(), "https://192.168.10.20:8443")

    def test_install_caddy_config_and_preview_wrap(self) -> None:
        cert_pem, key_pem = _self_signed_cert("bugpilotlan.example.com", days=60)
        domain.cert_dir(self.home).mkdir(mode=0o700, parents=True, exist_ok=True)
        domain.fullchain_path(self.home).write_bytes(cert_pem)
        domain.privkey_path(self.home).write_bytes(key_pem)
        domain.save_state({"hostname": "bugpilotlan.example.com"}, self.home)

        install_mod = _load_install_module()
        found = install_mod.managed_domain_cert(self.home)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "bugpilotlan.example.com")

        cfg = install_mod.caddy_config(
            "mac.local",
            "192.168.10.20",
            lan_port=8443,
            api_port=18761,
            domain_cert=found,
        )
        self.assertIn("https://bugpilotlan.example.com:8443 {", cfg)
        self.assertIn(f'tls "{found[1]}" "{found[2]}"', cfg)
        self.assertIn(
            "https://mac.local:8443, https://192.168.10.20:8443, https://127.0.0.1:8443 {",
            cfg,
        )
        self.assertIn("\ttls internal\n", cfg)

        # Validate generated Caddyfile with real caddy binary if installed locally
        caddy_bin = shutil.which("caddy")
        if caddy_bin:
            cf = self.home / "test.Caddyfile"
            cf.write_text(cfg)
            caddy_env = {
                **os.environ,
                "HOME": str(self.home),
                "XDG_DATA_HOME": str(self.home / "xdg-data"),
                "XDG_CONFIG_HOME": str(self.home / "xdg-config"),
                "XDG_CACHE_HOME": str(self.home / "xdg-cache"),
            }
            done = subprocess.run(
                [caddy_bin, "validate", "--config", str(cf), "--adapter", "caddyfile"],
                env=caddy_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)

        # Static preview Caddyfile wrap & LAN preview URL validation
        dist_dir = self.home / "dist"
        dist_dir.mkdir()
        static_cfg = static_preview.caddy_config(
            dist_dir,
            28443,
            "tok123456",
            "a" * 40,
            access="lan",
            lan_ip="192.168.10.20",
        )
        wrapped = domain.add_caddy_domain_block(
            static_cfg,
            domain_host="bugpilotlan.example.com",
            port=28443,
            lan_ip="192.168.10.20",
            cert_file=found[1],
            key_file=found[2],
        )
        self.assertIn("https://bugpilotlan.example.com:28443 {", wrapped)
        self.assertTrue(
            preview._is_lan_preview_url("https://bugpilotlan.example.com:28443")
        )
        self.assertFalse(preview._is_lan_preview_url("https://evil.example.com:28443"))

    def test_wildcard_aliases_ephemeral_lan_rotation_and_cleanup(self) -> None:
        acme_srv = _MockAcmeServer(cert_days=90, inject_bad_nonce_once=False)
        dns = _RecordingDnsProvider("example.com")
        mock_http = httpx.Client(transport=httpx.MockTransport(acme_srv.handle))
        real_acme_cls = domain.AcmeClient

        def make_acme(
            account_key, *, directory_url=domain.LETSENCRYPT_DIRECTORY, client=None
        ):
            return real_acme_cls(
                account_key,
                directory_url=f"{acme_srv.base}/directory",
                client=mock_http,
            )

        cfg = domain.DomainConfig(
            provider="aliyun",
            hostname="bugpilot.example.com",
            access_key_id="AKIDTEST1234",
            access_key_secret="SECRETKEY123456",
            wildcard=True,
            aliases=(
                ("192.168.202.0/24", "office"),
                ("192.168.31.0/24", "home"),
            ),
            fallback_prefix="lan",
        )
        with (
            patch.object(domain, "AcmeClient", side_effect=make_acme),
            patch.object(domain, "verify_dns_resolution") as mock_verify,
        ):
            info = domain.setup_domain(
                cfg,
                lan_ip="192.168.31.202",
                home=self.home,
                provider=dns,
                wait_dns=lambda _fqdn, _val: True,
                reload_caddy=False,
            )
        mock_verify.assert_not_called()

        self.assertTrue(info.valid)
        self.assertTrue(info.wildcard)
        # Apex + wildcard authz each create a TXT under _acme-challenge.bugpilot.example.com and clean up.
        self.assertEqual(len(dns.created_txt), 2)
        self.assertEqual(len(dns.deleted_txt), 2)
        self.assertEqual(dns.txt_records, {})
        self.assertEqual(
            dns.a_records.get("home.bugpilot.example.com"), "192.168.31.202"
        )
        self.assertNotIn("office.bugpilot.example.com", dns.a_records)
        self.assertEqual(domain.active_hostname(self.home), "home.bugpilot.example.com")

        # Security boundary: allow base + single-level subdomains, reject multi-level and foreign hosts.
        self.assertTrue(security.lan_hostname("bugpilot.example.com"))
        self.assertTrue(security.lan_hostname("home.bugpilot.example.com"))
        self.assertTrue(security.lan_hostname("office.bugpilot.example.com"))
        self.assertTrue(security.lan_hostname("lan1.bugpilot.example.com"))
        self.assertFalse(security.lan_hostname("a.b.bugpilot.example.com"))
        self.assertFalse(security.lan_hostname("evil.example.com"))

        # Switch to office Wi-Fi: updates office only, never touches home!
        with patch.object(domain, "verify_dns_resolution", return_value=(False, [])):
            res_office = domain.sync_dns_detail(
                "192.168.202.79", home=self.home, provider=dns
            )
        self.assertEqual(res_office.active_hostname, "office.bugpilot.example.com")
        self.assertFalse(res_office.used_ephemeral)
        self.assertEqual(dns.a_records["office.bugpilot.example.com"], "192.168.202.79")
        self.assertEqual(dns.a_records["home.bugpilot.example.com"], "192.168.31.202")

        # Same office Wi-Fi changes DHCP IP -> updates office AND allocates zero-cache lan1!
        with patch.object(
            domain,
            "verify_dns_resolution",
            return_value=(False, ["192.168.202.79"]),
        ):
            res_drift = domain.sync_dns_detail(
                "192.168.202.88", home=self.home, provider=dns
            )
        self.assertTrue(res_drift.used_ephemeral)
        self.assertEqual(res_drift.alias_hostname, "office.bugpilot.example.com")
        self.assertEqual(res_drift.active_hostname, "lan1.bugpilot.example.com")
        self.assertEqual(dns.a_records["office.bugpilot.example.com"], "192.168.202.88")
        self.assertEqual(dns.a_records["lan1.bugpilot.example.com"], "192.168.202.88")
        self.assertEqual(domain.active_hostname(self.home), "lan1.bugpilot.example.com")

        # Once office TTL expires locally, maintain_if_needed promotes active_hostname back to office.
        with (
            patch.dict(os.environ, {"BUGPILOT_LAN_IP": "192.168.202.88"}),
            patch.object(
                domain,
                "verify_dns_resolution",
                return_value=(True, ["192.168.202.88"]),
            ),
        ):
            domain.maintain_if_needed(home=self.home, provider=dns, reload_caddy=False)
        self.assertEqual(
            domain.active_hostname(self.home), "office.bugpilot.example.com"
        )

        # Unknown 3rd Wi-Fi allocates lan2 without touching office or home; re-sync reuses lan2.
        res_cafe = domain.sync_dns_detail("10.0.8.23", home=self.home, provider=dns)
        self.assertEqual(res_cafe.active_hostname, "lan2.bugpilot.example.com")
        self.assertEqual(dns.a_records["office.bugpilot.example.com"], "192.168.202.88")
        self.assertEqual(dns.a_records["home.bugpilot.example.com"], "192.168.31.202")
        res_cafe_again = domain.sync_dns_detail(
            "10.0.8.23", home=self.home, provider=dns
        )
        self.assertEqual(res_cafe_again.active_hostname, "lan2.bugpilot.example.com")

        # Exceeding EPHEMERAL_KEEP_COUNT cleans up oldest stale lanN A records.
        for ip in ("10.0.9.10", "10.0.10.10", "10.0.11.10"):
            domain.sync_dns_detail(ip, home=self.home, provider=dns)
        self.assertIn("lan1.bugpilot.example.com", dns.deleted_a)
        self.assertNotIn("lan1.bugpilot.example.com", dns.a_records)

        # Wildcard Caddyfile validates with real caddy binary if available.
        install_mod = _load_install_module()
        found = install_mod.managed_domain_cert(self.home)
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "bugpilot.example.com")
        self.assertTrue(found[3])
        cfg_text = install_mod.caddy_config(
            "mac.local",
            "192.168.31.202",
            lan_port=8443,
            api_port=18761,
            domain_cert=found,
        )
        self.assertIn(
            "https://bugpilot.example.com:8443, https://*.bugpilot.example.com:8443 {",
            cfg_text,
        )
        caddy_bin = shutil.which("caddy")
        if caddy_bin:
            cf = self.home / "wildcard.Caddyfile"
            cf.write_text(cfg_text)
            caddy_env = {
                **os.environ,
                "HOME": str(self.home),
                "XDG_DATA_HOME": str(self.home / "xdg-data"),
                "XDG_CONFIG_HOME": str(self.home / "xdg-config"),
                "XDG_CACHE_HOME": str(self.home / "xdg-cache"),
            }
            done = subprocess.run(
                [caddy_bin, "validate", "--config", str(cf), "--adapter", "caddyfile"],
                env=caddy_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(done.returncode, 0, done.stderr)

    def test_diagnose_dns_distinguishes_local_cache_vs_remote_stale(self) -> None:
        with (
            patch.object(
                domain,
                "verify_dns_resolution",
                return_value=(False, ["192.168.31.174"]),
            ),
            patch.object(
                domain,
                "query_doh_a_records",
                return_value=(["192.168.31.202"], 600),
            ),
        ):
            diag = domain.diagnose_dns("home.bugpilot.example.com", "192.168.31.202")
        self.assertFalse(diag["ok"])
        self.assertEqual(diag["status"], "local_cache_stale")

        with (
            patch.object(
                domain,
                "verify_dns_resolution",
                return_value=(False, ["192.168.31.174"]),
            ),
            patch.object(
                domain,
                "query_doh_a_records",
                return_value=(["192.168.31.174"], 240),
            ),
        ):
            diag2 = domain.diagnose_dns("home.bugpilot.example.com", "192.168.31.202")
        self.assertFalse(diag2["ok"])
        self.assertEqual(diag2["status"], "remote_stale")
        self.assertIn("240", str(diag2["detail"]))

        with (
            patch.object(
                domain,
                "verify_dns_resolution",
                return_value=(True, ["192.168.31.202"]),
            ),
            patch.object(domain, "query_doh_a_records") as mock_doh,
        ):
            diag3 = domain.diagnose_dns("home.bugpilot.example.com", "192.168.31.202")
        self.assertTrue(diag3["ok"])
        self.assertEqual(diag3["status"], "ok")
        mock_doh.assert_not_called()

    def test_set_and_remove_alias_rejects_reserved_lan_prefix(self) -> None:
        cert_pem, key_pem = _self_signed_cert("bugpilot.example.com", days=60)
        # Re-sign with wildcard SAN
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(UTC)
        wcert = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name(
                    [x509.NameAttribute(NameOID.COMMON_NAME, "bugpilot.example.com")]
                )
            )
            .issuer_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mock LE")])
            )
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=60))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.DNSName("bugpilot.example.com"),
                        x509.DNSName("*.bugpilot.example.com"),
                    ]
                ),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        del cert_pem, key_pem
        domain.cert_dir(self.home).mkdir(mode=0o700, parents=True, exist_ok=True)
        domain.fullchain_path(self.home).write_bytes(
            wcert.public_bytes(serialization.Encoding.PEM)
        )
        domain.privkey_path(self.home).write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        domain.save_config(
            domain.DomainConfig(
                provider="aliyun",
                hostname="bugpilot.example.com",
                zone_name="example.com",
                access_key_id="AKIDTEST1234",
                access_key_secret="SECRETKEY123456",
                wildcard=True,
                fallback_prefix="lan",
            ),
            self.home,
        )
        domain.save_state(
            {"hostname": "bugpilot.example.com", "wildcard": True}, self.home
        )

        dns = _RecordingDnsProvider("example.com")
        with self.assertRaises(domain.DomainError):
            domain.set_alias("lan1", "192.168.31.0/24", home=self.home, provider=dns)

        cidr, fqdn, sync_res = domain.set_alias(
            "home", "192.168.31.202", home=self.home, provider=dns, sync_now=False
        )
        self.assertEqual(cidr, "192.168.31.0/24")
        self.assertEqual(fqdn, "home.bugpilot.example.com")
        self.assertIsNone(sync_res)
        loaded = domain.load_config(self.home)
        assert loaded is not None
        self.assertEqual(loaded.alias_map(), {"192.168.31.0/24": "home"})
        removed = domain.remove_alias("home", home=self.home)
        self.assertEqual(removed, ("192.168.31.0/24", "home"))
        loaded2 = domain.load_config(self.home)
        assert loaded2 is not None
        self.assertEqual(loaded2.alias_map(), {})

    def test_gateway_mac_distinguishes_same_subnet_routers_and_restart_wizard(
        self,
    ) -> None:
        from bugpilot import __main__ as cli_main

        # Provision a wildcard cert + config with two routers sharing 192.168.31.0/24.
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(UTC)
        wcert = (
            x509.CertificateBuilder()
            .subject_name(
                x509.Name(
                    [x509.NameAttribute(NameOID.COMMON_NAME, "bugpilot.example.com")]
                )
            )
            .issuer_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Mock LE")])
            )
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=60))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.DNSName("bugpilot.example.com"),
                        x509.DNSName("*.bugpilot.example.com"),
                    ]
                ),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        domain.cert_dir(self.home).mkdir(mode=0o700, parents=True, exist_ok=True)
        domain.fullchain_path(self.home).write_bytes(
            wcert.public_bytes(serialization.Encoding.PEM)
        )
        domain.privkey_path(self.home).write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        home_gw = "gw:a4:39:b3:bd:4c:25"
        office_gw = "gw:08:55:31:0a:bc:de"
        domain.save_config(
            domain.DomainConfig(
                provider="aliyun",
                hostname="bugpilot.example.com",
                zone_name="example.com",
                access_key_id="AKIDTEST1234",
                access_key_secret="SECRETKEY123456",
                wildcard=True,
                aliases=((home_gw, "home"),),
                fallback_prefix="lan",
            ),
            self.home,
        )
        domain.save_state(
            {"hostname": "bugpilot.example.com", "wildcard": True}, self.home
        )

        # Normalization pads single-digit octets from macOS `arp -n` output (e.g. `8:55:31:a:bc:de`).
        self.assertEqual(
            domain.normalize_gateway_mac("8:55:31:a:bc:de"),
            office_gw,
        )

        # Restart on an unknown Xiaomi router in the SAME 192.168.31.* subnet prompts and binds `office`.
        class _StubUI:
            interactive = True

            def __init__(self, picked: str):
                self.picked = picked
                self.select_calls = 0
                self.messages: list[str] = []

            def select(self, _title, _opts, **_kw):
                self.select_calls += 1
                return self.picked

            def ok(self, msg: str) -> None:
                self.messages.append(msg)

            def warn(self, msg: str) -> None:
                self.messages.append(msg)

        office_ident = domain.NetworkIdentity(
            ip="192.168.31.202",
            interface="en0",
            gateway_ip="192.168.31.1",
            gateway_mac=office_gw,
        )
        ui = _StubUI("office")
        with patch.object(domain, "detect_live_network", return_value=office_ident):
            cli_main._maybe_bind_network_alias_on_restart(ui)
        self.assertEqual(ui.select_calls, 1)
        loaded = domain.load_config(self.home)
        assert loaded is not None
        self.assertEqual(loaded.alias_map()[office_gw], "office")
        self.assertEqual(loaded.alias_map()[home_gw], "home")

        # Subsequent restart on the now-known office router does NOT prompt again.
        ui2 = _StubUI("ephemeral")
        with patch.object(domain, "detect_live_network", return_value=office_ident):
            cli_main._maybe_bind_network_alias_on_restart(ui2)
        self.assertEqual(ui2.select_calls, 0)

        # Both routers assign the EXACT SAME IP 192.168.31.202 -> still routes cleanly to home vs office!
        dns = _RecordingDnsProvider("example.com")
        res_home = domain.sync_dns_detail(
            "192.168.31.202", gateway_mac=home_gw, home=self.home, provider=dns
        )
        self.assertEqual(res_home.active_hostname, "home.bugpilot.example.com")
        res_office = domain.sync_dns_detail(
            "192.168.31.202", gateway_mac=office_gw, home=self.home, provider=dns
        )
        self.assertEqual(res_office.active_hostname, "office.bugpilot.example.com")
        self.assertEqual(dns.a_records["home.bugpilot.example.com"], "192.168.31.202")
        self.assertEqual(dns.a_records["office.bugpilot.example.com"], "192.168.31.202")


if __name__ == "__main__":
    unittest.main()
