import hashlib
import os
from pathlib import Path
import plistlib
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from bugpilot import cert


def _generate_test_ca(home: Path) -> tuple[Path, Path]:
    pki = home / "caddy/data/caddy/pki/authorities/local"
    pki.mkdir(parents=True, exist_ok=True)
    crt = pki / "root.crt"
    key = pki / "root.key"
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
            str(key),
            "-out",
            str(crt),
            "-days",
            "30",
            "-subj",
            "/CN=BugPilot Test Local CA",
        ],
        check=True,
        capture_output=True,
    )
    return crt, key


class CertTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.env = patch.dict(
            os.environ,
            {
                "BUGPILOT_HOME": str(self.home),
                "BUGPILOT_LAN_IP": "192.168.1.25",
                "BUGPILOT_LAN_PORT": "8443",
            },
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def test_missing_and_invalid_cert_return_none(self) -> None:
        self.assertIsNone(cert.load_root_cert())
        with self.assertRaises(cert.CertUnavailableError):
            cert.require_root_cert()

        crt_path = cert.cert_path()
        crt_path.parent.mkdir(parents=True, exist_ok=True)
        crt_path.write_text("not a pem", encoding="utf-8")
        self.assertIsNone(cert.load_root_cert())

        crt_path.write_bytes(b"A" * (cert.MAX_CERT_BYTES + 10))
        self.assertIsNone(cert.load_root_cert())

        target = self.home / "outside.crt"
        target.write_text("dummy", encoding="utf-8")
        crt_path.unlink()
        crt_path.symlink_to(target)
        self.assertIsNone(cert.load_root_cert())

    def test_load_mobileconfig_commands_and_export(self) -> None:
        _crt, _key = _generate_test_ca(self.home)
        item = cert.require_root_cert()

        self.assertEqual(item.subject, "BugPilot Test Local CA")
        self.assertEqual(
            item.sha256, hashlib.sha256(item.der_bytes).hexdigest().lower()
        )
        self.assertEqual(len(item.sha256), 64)
        self.assertEqual(len(item.fingerprint.split(":")), 32)
        self.assertEqual(
            item.short_code, f"{item.sha256[:4].upper()}·{item.sha256[4:8].upper()}"
        )

        profile_a = cert.build_mobileconfig(item, lan_label="192.168.1.25")
        profile_b = cert.build_mobileconfig(item, lan_label="192.168.1.25")
        self.assertEqual(profile_a, profile_b)
        parsed = plistlib.loads(profile_a)
        self.assertEqual(parsed["PayloadType"], "Configuration")
        self.assertEqual(len(parsed["PayloadContent"]), 1)
        root_payload = parsed["PayloadContent"][0]
        self.assertEqual(root_payload["PayloadType"], "com.apple.security.root")
        self.assertEqual(root_payload["PayloadContent"], item.der_bytes)
        self.assertIn(item.fingerprint, parsed["PayloadDescription"])

        mac_cmd = cert.mac_trust_command("https://192.168.1.25:8443", item.sha256)
        self.assertIn(item.sha256, mac_cmd)
        self.assertIn("security add-trusted-cert -r trustRoot -p ssl", mac_cmd)
        self.assertIn("https://192.168.1.25:8443/healthz", mac_cmd)
        self.assertNotIn("sudo", mac_cmd)

        win_cmd = cert.windows_trust_command("https://192.168.1.25:8443", item.sha256)
        self.assertIn(item.sha256, win_cmd)
        self.assertIn("certutil -user -addstore Root", win_cmd)
        self.assertIn("https://192.168.1.25:8443/healthz", win_cmd)

        linux_cmd = cert.linux_trust_command(
            "https://192.168.1.25:8443", item.pem_sha256
        )
        self.assertEqual(
            item.pem_sha256, hashlib.sha256(item.pem_bytes).hexdigest().lower()
        )
        self.assertNotEqual(item.pem_sha256, item.sha256)
        self.assertIn(item.pem_sha256, linux_cmd)
        self.assertIn("sql:$HOME/.pki/nssdb", linux_cmd)
        self.assertIn("https://192.168.1.25:8443/healthz", linux_cmd)
        self.assertNotIn("sudo", linux_cmd)

        out_dir = self.home / "exported"
        files = cert.export_bundle(item, out_dir, lan_label="192.168.1.25")
        names = {p.name for p in files}
        self.assertEqual(
            names,
            {
                "bugpilot-root-ca.crt",
                "bugpilot-root-ca.cer",
                "bugpilot-root-ca.mobileconfig",
                "FINGERPRINT.txt",
            },
        )
        for exported in files:
            self.assertNotIn(b"PRIVATE KEY", exported.read_bytes())

    def test_setup_html_and_js_have_no_inline_script(self) -> None:
        _generate_test_ca(self.home)
        item = cert.require_root_cert()
        page = cert.render_setup_html(item, base_url="https://192.168.1.25:8443")
        self.assertIn(item.short_code, page)
        self.assertIn(item.fingerprint, page)
        self.assertIn(item.pem_sha256, page)
        self.assertIn("/cert/bugpilot-root-ca.mobileconfig", page)
        self.assertIn('<script src="/cert/setup.js" defer></script>', page)
        # Ensure zero inline script blocks (strict CSP compatibility).
        self.assertIsNone(re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page, re.I))

        missing_page = cert.render_setup_html(
            None, base_url="https://192.168.1.25:8443"
        )
        self.assertIn("局域网根证书尚未就绪", missing_page)
        self.assertIn("MicroMessenger", cert.render_setup_js())
        self.assertIn("return 'linux';", cert.render_setup_js())

        trusted_page = cert.render_setup_html(
            item,
            base_url="https://bugpilotlan.example.com:8443",
            trusted_domain="bugpilotlan.example.com",
        )
        self.assertIn('data-tab="linux"', trusted_page)
        self.assertIn('data-panel="linux"', trusted_page)
        self.assertIn("已启用公共受信任证书", trusted_page)
        self.assertIn("bugpilotlan.example.com", trusted_page)


if __name__ == "__main__":
    unittest.main()
