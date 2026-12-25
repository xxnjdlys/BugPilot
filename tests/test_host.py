import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bugpilot import host


class HostCapabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bugpilot-host-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()

    def test_default_data_home_separates_macos_and_xdg_layouts(self):
        self.assertEqual(
            host.default_data_home(self.home, platform_name="darwin"),
            self.home / "Library/Application Support/BugPilot",
        )
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                host.default_data_home(self.home, platform_name="linux"),
                self.home / ".local/share/bugpilot",
            )
        with patch.dict(os.environ, {"XDG_DATA_HOME": "/var/lib/xdg"}, clear=True):
            self.assertEqual(
                host.default_data_home(self.home, platform_name="linux"),
                Path("/var/lib/xdg/bugpilot"),
            )

    def test_probe_host_reports_macos_linux_and_missing_sandbox_cleanly(self):
        fake_sandbox = self.base / "sandbox-exec"
        fake_sandbox.write_text("#!/bin/sh\n")
        fake_sandbox.chmod(0o755)

        with (
            patch.object(host.os, "getuid", return_value=501),
            patch.object(host, "_macos_desktop_session", return_value=True),
        ):
            ok = host.probe_host(
                sandbox_path=fake_sandbox, check_desktop=True, platform_name="darwin"
            )
            self.assertTrue(ok.supported)
            self.assertTrue(ok.desktop_session)
            self.assertEqual(ok.service_manager, "launchd")
            self.assertEqual(ok.sandbox_kind, "seatbelt")
            self.assertTrue(ok.sandbox_ready)
            self.assertEqual(ok.reason, "")

            missing = host.probe_host(
                sandbox_path=self.base / "missing",
                check_desktop=False,
                platform_name="darwin",
            )
            self.assertFalse(missing.supported)
            self.assertFalse(missing.sandbox_ready)
            self.assertIn("sandbox-exec", missing.reason)

        with (
            patch.object(host.os, "getuid", return_value=501),
            patch.object(host, "_macos_desktop_session", return_value=False),
        ):
            headless = host.probe_host(
                sandbox_path=fake_sandbox, check_desktop=True, platform_name="darwin"
            )
            self.assertFalse(headless.supported)
            self.assertFalse(headless.desktop_session)
            self.assertIn("桌面 GUI", headless.reason)

        with patch.object(host.os, "getuid", return_value=0):
            as_root = host.probe_host(
                sandbox_path=fake_sandbox, check_desktop=False, platform_name="darwin"
            )
            self.assertFalse(as_root.supported)
            self.assertTrue(as_root.is_root)

        linux = host.probe_host(platform_name="linux")
        self.assertFalse(linux.supported)
        self.assertEqual(linux.service_manager, "systemd")
        self.assertEqual(linux.sandbox_kind, "bubblewrap")
        self.assertIn("Linux", linux.reason)

        win = host.probe_host(platform_name="win32")
        self.assertFalse(win.supported)
        self.assertEqual(win.sandbox_kind, "none")

    def test_pi_uses_service_node_when_global_node_changes(self):
        from bugpilot import agents
        from pi_stub import standalone

        folder, _ = standalone(self.home / ".n")
        stable = self.home / ".n/n/versions/node/24.20.0/bin/node"
        stable.parent.mkdir(parents=True)
        stable.touch(mode=0o755)
        with patch.dict(
            os.environ, {"HOME": str(self.home), "PATH": str(folder)}, clear=True
        ):
            self.assertEqual(agents._program()[0], stable)
            stable.unlink()
            stable.symlink_to(folder / "node")
            self.assertNotEqual(host.service_node(self.home), stable)

    def test_gvm_and_all_five_version_managers_resolve_in_trusted_order(self):
        for rel in (
            ".gvm/gos/go1.22.5/bin",
            ".gvm/gos/go1.24.2/bin",
            "sdk/go1.23.1/bin",
            "sdk/go1.24.2/bin",
        ):
            (self.home / rel).mkdir(parents=True)

        outside = self.base / "outside-go/bin"
        outside.mkdir(parents=True)
        (self.home / ".gvm/gos/go1.99.0").symlink_to(outside.parent)

        gvm_bins = host.gvm_go_bins(self.home)
        self.assertEqual(
            gvm_bins,
            [
                self.home / ".gvm/gos/go1.24.2/bin",
                self.home / "sdk/go1.24.2/bin",
                self.home / "sdk/go1.23.1/bin",
                self.home / ".gvm/gos/go1.22.5/bin",
            ],
        )

        all_bins = host.version_manager_bins(self.home, include_host_bins=True)
        for expected in (
            self.home / ".local/bin",
            self.home / ".n/bin",
            self.home / ".pyenv/shims",
            self.home / ".sdkman/candidates/java/current/bin",
            self.home / ".sdkman/candidates/gradle/current/bin",
            self.home / "fvm/default/bin",
            self.home / ".fvm/default/bin",
            self.home / ".gvm/bin",
            self.home / ".gvm/gos/go1.24.2/bin",
        ):
            self.assertIn(str(expected), all_bins)


if __name__ == "__main__":
    unittest.main()
