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

        with patch.object(host, "linux_sandbox_ready", return_value=False):
            linux = host.probe_host(platform_name="linux")
        self.assertFalse(linux.supported)
        self.assertEqual(linux.service_manager, "systemd")
        self.assertEqual(linux.sandbox_kind, "bubblewrap")
        self.assertIn("Linux", linux.reason)

        win = host.probe_host(platform_name="win32")
        self.assertFalse(win.supported)
        self.assertEqual(win.sandbox_kind, "none")

    def test_linux_requires_nonroot_user_manager_and_working_sandbox(self):
        with (
            patch.object(host.os, "getuid", return_value=501),
            patch.object(host.os, "access", return_value=True),
            patch.object(host, "_linux_user_manager", return_value=True) as manager,
            patch.object(host, "linux_sandbox_ready", return_value=True) as sandbox,
        ):
            self.assertTrue(host.probe_host(platform_name="linux").supported)
            manager.return_value = False
            self.assertFalse(host.probe_host(platform_name="linux").supported)
            manager.return_value = True
            sandbox.return_value = False
            self.assertFalse(host.probe_host(platform_name="linux").supported)
            sandbox.return_value = True
            with patch.object(host.os, "getuid", return_value=0):
                self.assertFalse(host.probe_host(platform_name="linux").supported)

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

    def test_homebrew_cpu_order_and_versioned_node_candidates(self):
        for arch, first in (("arm64", "/opt/homebrew"), ("x86_64", "/usr/local")):
            with self.subTest(arch=arch), patch("platform.machine", return_value=arch):
                self.assertEqual(host.homebrew_roots()[0], Path(first))
                self.assertEqual(
                    set(host.homebrew_roots()),
                    {Path("/opt/homebrew"), Path("/usr/local")},
                )
        intel = self.home / "intel"
        apple = self.home / "apple"
        for root in (intel, apple):
            exe = root / "Cellar/node@24/24.20.0_1/bin/node"
            exe.parent.mkdir(parents=True)
            exe.touch(mode=0o700)
        with patch.object(host, "homebrew_roots", return_value=(intel, apple)):
            candidate = host.service_node(self.home)
            self.assertEqual(candidate, intel / "Cellar/node@24/24.20.0_1/bin/node")
            candidate.unlink()
            self.assertEqual(
                host.service_node(self.home),
                apple / "Cellar/node@24/24.20.0_1/bin/node",
            )

    def test_pi_installed_under_older_nvm_uses_service_node(self):
        from bugpilot import agents
        from pi_stub import standalone

        folder, _ = standalone(self.home / ".nvm/versions/node/v20.19.0")
        stable = self.home / ".nvm/versions/node/v24.20.0/bin/node"
        stable.parent.mkdir(parents=True)
        stable.touch(mode=0o755)
        with patch.dict(
            os.environ, {"HOME": str(self.home), "PATH": str(folder)}, clear=True
        ):
            self.assertEqual(agents._program()[0], stable)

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
            self.home / ".pub-cache/bin",
            self.home / ".gvm/bin",
            self.home / ".gvm/gos/go1.24.2/bin",
        ):
            self.assertIn(str(expected), all_bins)

    def test_fvm_cache_root_and_pub_url_allowlist_fallback(self):
        self.assertIsNone(host.fvm_cache_root(self.home))
        (self.home / "fvm/versions/3.41.7").mkdir(parents=True)
        self.assertEqual(host.fvm_cache_root(self.home), (self.home / "fvm").resolve())
        symlink_fvm = self.base / " symlink-home"
        symlink_fvm.mkdir()
        (symlink_fvm / "fvm").symlink_to(self.home / "fvm")
        self.assertIsNone(host.fvm_cache_root(symlink_fvm))

        host.reset_pub_url_cache()
        self.addCleanup(host.reset_pub_url_cache)
        with patch.object(host, "_pub_official_reachable", return_value=True):
            host.reset_pub_url_cache()
            self.assertEqual(
                host.resolve_pub_urls(),
                ("https://pub.dev", "https://storage.googleapis.com"),
            )
        with patch.object(host, "_pub_official_reachable", return_value=False):
            host.reset_pub_url_cache()
            self.assertEqual(
                host.resolve_pub_urls(),
                ("https://pub.flutter-io.cn", "https://storage.flutter-io.cn"),
            )
        # Disallowed third-party PUB_HOSTED_URL is ignored; official mirror override is honored.
        with (
            patch.dict(
                os.environ,
                {"PUB_HOSTED_URL": "https://evil.example.com"},
                clear=False,
            ),
            patch.object(host, "_pub_official_reachable", return_value=True),
        ):
            host.reset_pub_url_cache()
            self.assertEqual(host.resolve_pub_urls()[0], "https://pub.dev")
        with patch.dict(
            os.environ,
            {
                "PUB_HOSTED_URL": "https://pub.flutter-io.cn/",
                "FLUTTER_STORAGE_BASE_URL": "https://storage.flutter-io.cn/",
            },
            clear=False,
        ):
            host.reset_pub_url_cache()
            self.assertEqual(
                host.resolve_pub_urls(),
                ("https://pub.flutter-io.cn", "https://storage.flutter-io.cn"),
            )

    def test_maven_mirror_probe_caches_and_resets(self):
        host.reset_maven_probe_cache()
        self.addCleanup(host.reset_maven_probe_cache)
        with patch.object(
            host, "_maven_official_reachable", return_value=True
        ) as probe:
            self.assertFalse(host.maven_mirror_recommended())
            self.assertFalse(host.maven_mirror_recommended())
            probe.assert_called_once()
        host.reset_maven_probe_cache()
        with patch.object(
            host, "_maven_official_reachable", return_value=False
        ) as probe:
            self.assertTrue(host.maven_mirror_recommended())
            probe.assert_called_once()

    def test_multi_manager_discovery_service_node_and_symlink_rejection(self):
        def make_exec(path: Path) -> Path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/bin/sh\n")
            path.chmod(0o755)
            return path

        # nvm: alias/default takes precedence over newer version
        nvm_22 = make_exec(self.home / ".nvm/versions/node/v22.14.0/bin/node")
        nvm_24 = make_exec(self.home / ".nvm/versions/node/v24.20.2/bin/node")
        alias = self.home / ".nvm/alias/default"
        alias.parent.mkdir(parents=True, exist_ok=True)
        alias.write_text("22\n")
        # Symlinked nvm version escaping outside must be ignored.
        outside = self.base / "outside-node"
        make_exec(outside / "bin/node")
        (self.home / ".nvm/versions/node/v24.99.0").symlink_to(outside)

        self.assertEqual(host.nvm_node_bins(self.home), [nvm_22.parent, nvm_24.parent])
        # Without n, service_node picks nvm Node 24.20+.
        self.assertEqual(host.service_node(self.home), nvm_24)

        # fnm / Volta / mise / asdf / uv discovery
        fnm_bin = make_exec(
            self.home
            / "Library/Application Support/fnm/node-versions/v20.19.0/installation/bin/node"
        ).parent
        volta_bin = make_exec(
            self.home / ".volta/tools/image/node/24.20.0/bin/node"
        ).parent
        mise_bin = make_exec(
            self.home / ".local/share/mise/installs/node/22.11.0/bin/node"
        ).parent
        asdf_bin = make_exec(
            self.home / ".asdf/installs/nodejs/20.18.0/bin/node"
        ).parent
        uv_bin = make_exec(
            self.home
            / ".local/share/uv/python/cpython-3.13.13-macos-aarch64-none/bin/python3"
        ).parent

        self.assertEqual(host.fnm_node_bins(self.home), [fnm_bin])
        self.assertEqual(host.volta_node_bins(self.home), [volta_bin])
        self.assertEqual(host.mise_tool_bins("node", self.home), [mise_bin])
        self.assertEqual(host.asdf_tool_bins("nodejs", self.home), [asdf_bin])
        self.assertEqual(host.uv_python_bins(self.home), [uv_bin])

        bins = host.version_manager_bins(self.home, include_host_bins=False)
        for expected in (
            nvm_22.parent,
            nvm_24.parent,
            fnm_bin,
            volta_bin,
            mise_bin,
            asdf_bin,
            uv_bin,
        ):
            self.assertIn(str(expected), bins)

        # Standalone Flutter SDK (without FVM) + FLUTTER_ROOT env + symlink rejection
        sdk = self.home / "development/flutter"
        make_exec(sdk / "bin/flutter")
        (sdk / "bin/cache").mkdir(parents=True, exist_ok=True)
        (sdk / "bin/cache/flutter.version.json").write_text(
            '{"flutterVersion":"3.29.2"}'
        )
        (sdk / "bin/cache/flutter_tools.snapshot").write_bytes(b"snap")

        linked_sdk = self.home / "flutter"
        linked_sdk.symlink_to(sdk)

        roots = host.flutter_sdk_roots(self.home)
        self.assertIn(sdk, roots)
        self.assertNotIn(linked_sdk, roots)

        # Playwright install hint uses a generic command when ~/.n is absent.
        hint = host.playwright_install_hint(self.home)
        self.assertIn("playwright install chromium", hint)
        self.assertNotIn("n exec", hint)


if __name__ == "__main__":
    unittest.main()
