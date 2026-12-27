"""自有局域网域名真证书：阿里云 Alidns / Cloudflare DNS、ACME v2 DNS-01、Caddy 双块与自动续期。

全部在临时 BUGPILOT_HOME 内用本地 Mock Transport 与本地临时 CA 运行，不访问真实公网、不消耗
Let's Encrypt 额度。"""

from __future__ import annotations

import base64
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

from bugpilot import db, domain, preview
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
        self.authz_status = "pending"
        self.order_host = ""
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
            self.order_host = data["identifiers"][0]["value"]
            headers["Location"] = f"{self.base}/order/1"
            return httpx.Response(
                201,
                headers=headers,
                json={
                    "status": "pending",
                    "authorizations": [f"{self.base}/authz/1"],
                    "finalize": f"{self.base}/order/1/finalize",
                },
            )
        if path == "/authz/1":
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "status": self.authz_status,
                    "challenges": [
                        {
                            "type": "dns-01",
                            "token": self.challenge_token,
                            "url": f"{self.base}/chall/1",
                        }
                    ],
                },
            )
        if path == "/chall/1":
            self.authz_status = "valid"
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
                    x509.SubjectAlternativeName([x509.DNSName(self.order_host)]),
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
        self.txt_records: dict[str, tuple[str, str]] = {}
        self.created_txt: list[tuple[str, str]] = []
        self.deleted_txt: list[str] = []
        self._seq = 0

    def resolve_zone(self, hostname: str) -> tuple[str, str]:
        return self.zone_name, "z1"

    def upsert_a_record(
        self, zone_name: str, zone_id: str, hostname: str, ip: str
    ) -> None:
        self.a_records[hostname] = ip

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
            done = subprocess.run(
                [caddy_bin, "validate", "--config", str(cf), "--adapter", "caddyfile"],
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


if __name__ == "__main__":
    unittest.main()
