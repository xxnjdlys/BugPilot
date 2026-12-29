from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, call, patch

from scripts import install, package


# Stock macOS directories; narrowing install.SYSTEM_PATH keeps the machine's own
# Caddy (for example Homebrew's) out of the lookup.
SYSTEM_PATH = ("/usr/bin", "/bin")


def exported_path(wrapper):
    """PATH exported by a wrapper script the installer wrote."""
    (line,) = [
        line
        for line in wrapper.read_text().splitlines()
        if line.startswith("export PATH=")
    ]
    return shlex.split(line.removeprefix("export PATH="))[0]


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bugpilot install ")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()

    def release_source(self):
        source = self.base / "source"
        for name in install.REQUIRED:
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        shutil.copyfile(
            install.SOURCE / "src/bugpilot/host.py", source / "src/bugpilot/host.py"
        )
        # validate_payload reads __version__ from src/bugpilot/__init__.py.
        (source / "src/bugpilot/__init__.py").write_text('__version__ = "0.1.1"\n')
        return source

    def terminal_bin(self, name):
        """A directory only one terminal has on PATH, holding a stand-in Caddy."""
        directory = self.base / name / "bin"
        directory.mkdir(parents=True)
        (directory / "caddy").write_text("#!/bin/sh\n")
        (directory / "caddy").chmod(0o755)
        return str(directory)

    def run_installer(self, source, path, *arguments, auto_ip=False, extra_env=None):
        """Install without services or subprocesses; return (wrapper, data root)."""
        if (
            sys.platform != "darwin"
            or sys.version_info[:2] != (3, 13)
            or os.getuid() == 0
        ):
            self.skipTest("requires non-root macOS and Python 3.13")
        user = self.base / "user"
        root = user / "BugPilot data"
        with (
            patch.dict(
                os.environ,
                {
                    "HOME": str(user),
                    "BUGPILOT_HOME": str(root),
                    "PATH": path,
                    **(extra_env or {}),
                },
                clear=True,
            ),
            patch.object(install, "SOURCE", source),
            patch.object(
                install,
                "checked",
                return_value="--json --branch --auto-merge --no-auto-merge --allow-model-data --allow-shared-repo --expect-registration [path]",
            ),
            patch.object(install, "SYSTEM_PATH", SYSTEM_PATH),
            redirect_stdout(StringIO()),
        ):
            install.main(
                [
                    "--no-services",
                    "--lan-host",
                    "demo.local",
                    *([] if auto_ip else ["--lan-ip", "192.168.9.6"]),
                    *arguments,
                ]
            )
        return user / ".local/bin/bugpilot", root

    def test_service_stop_waits_for_label_before_upgrade_or_rollback(self):
        with patch.object(install, "checked") as command:
            agents = install.LaunchAgents({})
            agents.stop("local.bugpilot.lan")
            command.assert_called_with(
                [
                    "/bin/launchctl",
                    "bootout",
                    "--wait",
                    f"gui/{os.getuid()}/local.bugpilot.lan",
                ],
                "Could not stop local.bugpilot.lan",
                timeout=30,
            )

    def test_start_services_loads_only_missing_in_label_order(self):
        agents = Mock()
        cert = self.base / "root.crt"
        ip = "192.168.9.6"
        ports = {"lan_port": 9443, "api_port": 19761, "external_port": 19762}
        loaded = [install.LABELS[0], install.LABELS[3]]
        events = []
        agents.start.side_effect = lambda label: events.append(("start", label))
        with (
            patch.object(
                install,
                "check_free_ports",
                side_effect=lambda *args, **kwargs: events.append(("check",)),
            ) as check,
            patch.object(
                install,
                "wait_for_services",
                side_effect=lambda *args, **kwargs: events.append(("wait",)),
            ) as wait,
        ):
            install.start_services(agents, loaded, cert, ip, restart=False, **ports)
        check.assert_called_once_with(ip, loaded, **ports)
        wait.assert_called_once_with(cert, ip, **ports)
        agents.stop.assert_not_called()
        self.assertEqual(
            events,
            [
                ("check",),
                ("start", install.LABELS[1]),
                ("start", install.LABELS[2]),
                ("wait",),
            ],
        )

    def test_restart_services_keeps_loaded_scheduler(self):
        agents = Mock()
        cert = self.base / "root.crt"
        loaded = list(install.LABELS)
        with (
            patch.object(install, "check_free_ports") as check,
            patch.object(install, "wait_for_services") as wait,
        ):
            install.start_services(agents, loaded, cert, "192.168.9.6", restart=True)
        check.assert_called_once_with("192.168.9.6", loaded)
        wait.assert_called_once_with(cert, "192.168.9.6")
        self.assertEqual(
            agents.stop.call_args_list,
            [call(install.LABELS[3]), call(install.LABELS[1]), call(install.LABELS[0])],
        )
        self.assertEqual(
            agents.start.call_args_list,
            [call(install.LABELS[0]), call(install.LABELS[1]), call(install.LABELS[3])],
        )

    def test_start_services_precheck_failure_does_not_touch_launch_agents(self):
        cert = self.base / "root.crt"
        for restart in (False, True):
            agents = Mock()
            with self.subTest(restart=restart):
                with (
                    patch.object(
                        install,
                        "check_free_ports",
                        side_effect=install.InstallError("port unavailable"),
                    ),
                    patch.object(install, "wait_for_services") as wait,
                ):
                    with self.assertRaisesRegex(install.InstallError, "unavailable"):
                        install.start_services(
                            agents,
                            list(install.LABELS),
                            cert,
                            "192.168.9.6",
                            restart=restart,
                        )
                self.assertEqual(agents.mock_calls, [])
                wait.assert_not_called()

    def test_start_services_rolls_back_partial_restart_on_start_failure(self):
        agents = Mock()
        cert = self.base / "root.crt"
        loaded = [install.LABELS[1]]
        events = []
        attempts = []

        def start(label):
            events.append(("start", label))
            attempts.append(label)
            if attempts == [install.LABELS[0], install.LABELS[1]]:
                raise install.InstallError("bootstrap failed")

        agents.start.side_effect = start
        agents.stop.side_effect = lambda label: events.append(("stop", label))
        with (
            patch.object(
                install,
                "check_free_ports",
                side_effect=lambda *args, **kwargs: events.append(("check",)),
            ),
            patch.object(install, "wait_for_services") as wait,
        ):
            with self.assertRaisesRegex(install.InstallError, "bootstrap failed"):
                install.start_services(
                    agents, loaded, cert, "192.168.9.6", restart=True
                )
        wait.assert_not_called()
        self.assertEqual(
            events[:4],
            [
                ("check",),
                ("stop", install.LABELS[1]),
                ("start", install.LABELS[0]),
                ("start", install.LABELS[1]),
            ],
        )
        self.assertEqual(len(events), 6)
        self.assertEqual(
            set(events[4:]),
            {
                ("start", install.LABELS[1]),
                ("stop", install.LABELS[0]),
            },
        )

    def test_start_services_rolls_back_new_services_on_health_failure(self):
        agents = Mock()
        cert = self.base / "root.crt"
        loaded = [install.LABELS[0]]
        with (
            patch.object(install, "check_free_ports"),
            patch.object(
                install,
                "wait_for_services",
                side_effect=install.InstallError("health checks failed"),
            ),
        ):
            with self.assertRaisesRegex(install.InstallError, "health checks failed"):
                install.start_services(
                    agents, loaded, cert, "192.168.9.6", restart=True
                )
        self.assertEqual(
            [args for args, _ in agents.start.call_args_list],
            [(label,) for label in install.LABELS],
        )
        rolled_back = agents.stop.call_args_list[1:]
        self.assertEqual(
            {args[0] for args, _ in rolled_back},
            {install.LABELS[1], install.LABELS[2], install.LABELS[3]},
        )

    def test_package_contains_only_release_payload_and_does_not_overwrite(self):
        source = self.release_source()
        (source / "secret.db").write_text("not for distribution")
        (source / "src/bugpilot/__pycache__").mkdir()
        (source / "src/bugpilot/__pycache__/test.pyc").write_text(
            "not for distribution"
        )
        archive = package.build(source, self.base / "package.tar.gz")
        with tarfile.open(archive) as tar:
            entries = tar.getmembers()
            paths = {entry.name.split("/", 1)[1] for entry in entries}
            # release_source() adds src/bugpilot/__init__.py for validate_payload.
            self.assertEqual(
                paths, set(install.REQUIRED) | {"src/bugpilot/__init__.py"}
            )
            self.assertTrue(all(entry.isfile() for entry in entries))
        before = archive.read_bytes()
        with self.assertRaisesRegex(install.InstallError, "already exists"):
            package.build(source, archive)
        self.assertEqual(archive.read_bytes(), before)

    def test_onboarding_release_example_checks_the_download_before_extraction(self):
        # Exercise the shipped example offline against a real package layout.
        guide = (install.SOURCE / "get-started.md").read_text()
        code = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
        source = self.release_source()
        (source / "src/bugpilot/__main__.py").write_text("--expect-registration")
        archive = package.build(source)
        name = archive.name
        payload = archive.read_bytes()
        assets = [{"name": name}, {"name": name + ".sha256"}]
        checksum = hashlib.sha256(payload).hexdigest()
        for case in ("missing", "mismatch", "wrong-name", "downgrade", "valid"):
            with self.subTest(case):
                dest = self.base / case
                dest.mkdir()
                manifest = {
                    "tag_name": "v0.1.1",
                    "assets": assets[:1] if case == "missing" else assets,
                }
                target = "other.tar.gz" if case == "wrong-name" else name
                responses = [
                    BytesIO(json.dumps(manifest).encode()),
                    BytesIO(f"{checksum}  {target}\n".encode()),
                    BytesIO(payload + b"x" if case == "mismatch" else payload),
                ]
                with (
                    patch.object(
                        sys, "argv", ["-", "0.2.0" if case == "downgrade" else ""]
                    ),
                    patch("urllib.request.urlopen", side_effect=responses) as opened,
                    patch("tempfile.mkdtemp", return_value=str(dest)),
                    redirect_stdout(StringIO()),
                ):
                    if case == "valid":
                        exec(code, {})
                        self.assertEqual(
                            install.validate_payload(
                                dest / name.removesuffix(".tar.gz")
                            ),
                            "0.1.1",
                        )
                        self.assertIn(
                            "/releases/download/v0.1.1/" + name,
                            opened.call_args.args[0],
                        )
                    else:
                        with self.assertRaises(SystemExit):
                            exec(code, {})
                        self.assertFalse((dest / name.removesuffix(".tar.gz")).exists())

    def test_install_rejects_redirected_host_before_loading_it(self):
        source = self.release_source()
        host = source / "src/bugpilot/host.py"
        elsewhere = self.base / "host.py"
        host.rename(elsewhere)
        host.symlink_to(elsewhere)
        with self.assertRaisesRegex(install.InstallError, "Symlinks"):
            install.validate_payload(source)

    def test_package_rejects_symlinked_inputs_and_missing_build(self):
        source = self.release_source()
        (source / "web/dist/file.js").symlink_to(self.base / "unrelated")
        with self.assertRaisesRegex(install.InstallError, "Symlinks"):
            package.build(source)
        (source / "web/dist/index.html").unlink()
        with self.assertRaisesRegex(install.InstallError, "web/dist/index.html"):
            package.build(source)

    def test_install_does_not_claim_foreign_data_root(self):
        root = self.base / "foreign"
        root.mkdir(mode=0o700)
        sentinel = root / "private.db"
        sentinel.write_text("keep this")
        with self.assertRaisesRegex(install.InstallError, "nonempty"):
            with install.installation_lock(root):
                self.fail("claimed a foreign root")
        self.assertEqual(list(root.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_text(), "keep this")

    def test_install_root_is_private_and_refuses_foreign_or_edited_wrapper(self):
        root = self.base / "data"
        with install.installation_lock(root):
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        wrapper = self.base / "bugpilot"
        wrapper.write_bytes(b"my file")
        with self.assertRaisesRegex(install.InstallError, "foreign"):
            install.owned_files(None, {"bugpilot": wrapper})
        release = root / "versions/ver"
        (release / ".install").mkdir(parents=True)
        (release / ".install/bugpilot").write_bytes(b"managed wrapper")
        with self.assertRaisesRegex(install.InstallError, "modified"):
            install.owned_files(release, {"bugpilot": wrapper})
        self.assertEqual(wrapper.read_bytes(), b"my file")

    def test_templates_use_four_jobs_and_isolate_caddy(self):
        root = self.base / "Application Support/BugPilot"
        wrapper = self.base / ".local/bin/bugpilot"
        caddy = Path("/opt/homebrew/bin/caddy")
        jobs = [
            plistlib.loads(data)
            for _, data in install.service_templates(root, wrapper, caddy, "/usr/bin")
        ]
        self.assertEqual(
            [job["ProgramArguments"] for job in jobs[:3]],
            [
                [str(root / "bin/bugpilot-lan"), "serve", "--entry", "lan"],
                [str(root / "bin/bugpilot-external"), "serve", "--entry", "external"],
                [str(root / "bin/bugpilot-scheduler"), "run", "--scheduled"],
            ],
        )
        self.assertEqual(
            jobs[2]["StartCalendarInterval"],
            [{"Minute": minute} for minute in range(60)],
        )
        self.assertNotIn("RunAtLoad", jobs[2])
        self.assertEqual(
            jobs[3]["ProgramArguments"],
            [
                str(root / "bin/bugpilot-caddy"),
                "run",
                "--config",
                str(root / "caddy/Caddyfile"),
                "--adapter",
                "caddyfile",
            ],
        )
        wrappers = install.service_wrappers(wrapper, caddy)
        self.assertEqual(
            set(wrappers),
            {
                "bugpilot-lan",
                "bugpilot-external",
                "bugpilot-scheduler",
                "bugpilot-caddy",
            },
        )
        for name in ("bugpilot-lan", "bugpilot-external", "bugpilot-scheduler"):
            self.assertIn(
                f'exec {shlex.quote(str(wrapper))} "$@"\n', wrappers[name].decode()
            )
        self.assertIn(
            f'exec {shlex.quote(str(caddy))} "$@"\n',
            wrappers["bugpilot-caddy"].decode(),
        )
        self.assertEqual(
            jobs[3]["EnvironmentVariables"]["XDG_DATA_HOME"], str(root / "caddy/data")
        )
        config = install.caddy_config("bugpilot-test.local", "192.168.9.6")
        for expected in (
            "admin off",
            "skip_install_trust",
            "auto_https disable_redirects",
            "private_ranges",
            "https://bugpilot-test.local:8443",
            "https://192.168.9.6:8443",
            "bind 127.0.0.1 192.168.9.6",
            "reverse_proxy 127.0.0.1:18761",
            "respond 403",
        ):
            self.assertIn(expected, config)
        self.assertNotIn("8080", config)
        for host, ip in (
            ("http://public.example", "192.168.9.6"),
            ("demo.local", "8.8.8.8"),
        ):
            with self.assertRaises(install.InstallError):
                install.lan_endpoints(host, ip)

    def test_activation_probe_requires_external_origin_to_deny_unauthenticated_access(
        self,
    ):
        cert = self.base / "root.crt"
        external = {install.LABELS[1]: [("127.0.0.1", 18762)]}
        with (
            patch.object(install, "service_addresses", return_value=external),
            patch.object(install.time, "monotonic", side_effect=[0, 0, 30, 0, 0]),
            patch.object(install.time, "sleep"),
            patch.object(install, "HTTPConnection") as connection,
        ):
            response = connection.return_value.getresponse.return_value
            response.status = 200
            with self.assertRaisesRegex(install.InstallError, "18762"):
                install.wait_for_services(cert, None)
            response.status = 403
            install.wait_for_services(cert, None)
            connection.return_value.request.assert_called_with("GET", "/healthz")

    def test_wrapper_loads_the_release_not_module_from_working_directory(self):
        root = self.base / "user's data"
        release = root / "versions/current-test"
        (release / ".venv/bin").mkdir(parents=True)
        (release / ".venv/bin/python").symlink_to(sys.executable)
        (release / "src/bugpilot").mkdir(parents=True)
        (release / "src/bugpilot/__init__.py").touch()
        (release / "src/bugpilot/__main__.py").write_text(
            'import json, os, sys\nprint(json.dumps([os.environ["BUGPILOT_HOME"], os.environ["BUGPILOT_WEB"], '
            'os.environ["BUGPILOT_LAN_HOST"], '
            'os.environ["BUGPILOT_LAN_IP"], sys.argv[1:]]))\n'
        )
        (root / "current").symlink_to(release.relative_to(root))
        (self.base / "bugpilot.py").write_text(
            'raise RuntimeError("wrong module loaded")\n'
        )
        wrapper = self.base / "bugpilot"
        install.atomic_write(
            wrapper,
            install.wrapper_data(root, "/usr/bin:/bin", "demo.local", "192.168.9.6"),
            0o700,
        )
        output = subprocess.check_output(
            [wrapper, "open", "--project", "with space"], cwd=self.base, text=True
        )
        self.assertEqual(
            json.loads(output),
            [
                str(root),
                str(release / "web/dist"),
                "demo.local",
                "192.168.9.6",
                ["open", "--project", "with space"],
            ],
        )

    def test_failed_activation_restores_release_launch_agents_and_data(self):
        root = self.base / "BugPilot"
        with install.installation_lock(root):
            previous = root / "versions/v1"
            release = root / "versions/v2"
            (previous / ".install").mkdir(parents=True)
            (release / ".install").mkdir(parents=True)
            (root / "current").symlink_to(previous.relative_to(root))
            (release / "Caddyfile").write_bytes(b"new caddy config")
            live = root / install.CADDYFILE
            live.parent.mkdir(parents=True)
            live.write_bytes(b"old caddy config")
            data = root / "state.sqlite"
            data.write_bytes(b"persistent")
            label = install.LABELS[0]
            targets = {
                "bugpilot": self.base / "wrapper",
                label: self.base / f"{label}.plist",
            }
            for key, target in targets.items():
                target.write_bytes(f"old {key}".encode())
                (previous / ".install" / key).write_bytes(target.read_bytes())
            snapshots = install.owned_files(previous, targets)
            agents = Mock()
            agents.start.side_effect = [install.InstallError("bootstrap failed"), None]
            with self.assertRaisesRegex(install.InstallError, "bootstrap failed"):
                install.activate(
                    root,
                    previous,
                    release,
                    {"bugpilot": b"new", label: b"new"},
                    targets,
                    snapshots,
                    agents,
                    [label],
                    None,
                )
            self.assertEqual(install.current_release(root), previous)
            self.assertEqual(
                {key: path.read_bytes() for key, path in targets.items()},
                {key: snapshot[0] for key, snapshot in snapshots.items()},
            )
            # The live Caddy config follows the release too, so it is restored with it.
            self.assertEqual(live.read_bytes(), b"old caddy config")
            self.assertEqual(data.read_bytes(), b"persistent")
            self.assertFalse(release.exists())
            agents.stop.assert_called_once_with(label)
            self.assertEqual(agents.start.call_count, 2)

    def test_activation_publishes_the_staged_caddy_config_in_the_data_root(self):
        root = self.base / "BugPilot"
        with install.installation_lock(root):
            release = root / "versions/v1"
            (release / ".install").mkdir(parents=True)
            (release / "Caddyfile").write_bytes(b"staged caddy config")
            live = root / install.CADDYFILE
            live.parent.mkdir(parents=True)
            label = install.LABELS[3]
            targets = {
                "bugpilot": self.base / "wrapper",
                label: self.base / f"{label}.plist",
            }
            refreshed = []
            with (
                patch.object(install, "wait_for_services"),
                patch.object(install, "refresh_qr", side_effect=refreshed.append),
            ):
                install.activate(
                    root,
                    None,
                    release,
                    {key: f"new {key}".encode() for key in targets},
                    targets,
                    {},
                    Mock(),
                    [],
                    None,
                )
            self.assertEqual(live.read_bytes(), b"staged caddy config")
            self.assertEqual(install.current_release(root), release)
            self.assertEqual(refreshed, [targets["bugpilot"]])

    def test_dry_run_does_not_create_managed_files(self):
        if (
            sys.platform != "darwin"
            or sys.version_info[:2] != (3, 13)
            or os.getuid() == 0
            or shutil.which("caddy") is None
        ):
            self.skipTest("requires non-root macOS, Python 3.13 and Caddy on PATH")
        source = self.release_source()
        shutil.copyfile(
            install.SOURCE / "scripts/install.py", source / "scripts/install.py"
        )
        user = self.base / "dry-run-user"
        user.mkdir()
        env = {
            **os.environ,
            "HOME": str(user),
            "BUGPILOT_HOME": str(user / "bugpilot data"),
        }
        result = subprocess.run(
            [
                sys.executable,
                source / "scripts/install.py",
                "--dry-run",
                "--lan-host",
                "demo.local",
                "--lan-ip",
                "192.168.9.6",
            ],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertIn("LAN: https://192.168.9.6:8443", result.stdout)
        self.assertIn("https://demo.local:8443", result.stdout)
        self.assertEqual(list(user.iterdir()), [])

    def test_dry_run_supports_custom_ports(self):
        if (
            sys.platform != "darwin"
            or sys.version_info[:2] != (3, 13)
            or os.getuid() == 0
            or shutil.which("caddy") is None
        ):
            self.skipTest("requires non-root macOS, Python 3.13 and Caddy on PATH")
        source = self.release_source()
        shutil.copyfile(
            install.SOURCE / "scripts/install.py", source / "scripts/install.py"
        )
        user = self.base / "custom-ports-user"
        user.mkdir()
        caddy = Path(shutil.which("caddy"))
        clean_bin = self.base / "clean-bin"
        clean_bin.mkdir()
        (clean_bin / "caddy").symlink_to(caddy)
        env = {
            "HOME": str(user),
            "BUGPILOT_HOME": str(user / "bugpilot-data"),
            "PATH": f"{clean_bin}:/usr/bin:/bin:/usr/sbin:/sbin",
        }
        result = subprocess.run(
            [
                sys.executable,
                source / "scripts/install.py",
                "--dry-run",
                "--lan-host",
                "demo.local",
                "--lan-ip",
                "192.168.9.6",
                "--lan-port",
                "9443",
                "--api-port",
                "19761",
                "--external-port",
                "19762",
            ],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertIn("LAN: https://192.168.9.6:9443", result.stdout)
        self.assertIn("https://demo.local:9443", result.stdout)
        self.assertEqual(list(user.iterdir()), [])

    def test_custom_ports_flow_into_templates_and_wrapper(self):
        self.assertEqual(
            install.validated_ports(9443, 19761, 19762), (9443, 19761, 19762)
        )
        for bad in ((80, 18761, 18762), (8443, 8443, 18762), (70000, 18761, 18762)):
            with self.assertRaises(install.InstallError):
                install.validated_ports(*bad)
        config = install.caddy_config(
            "demo.local", "192.168.9.6", lan_port=9443, api_port=19761
        )
        self.assertIn("https://demo.local:9443", config)
        self.assertIn("reverse_proxy 127.0.0.1:19761", config)
        jobs = [
            plistlib.loads(data)
            for _, data in install.service_templates(
                self.base / "BugPilot",
                self.base / "bugpilot",
                Path("/opt/homebrew/bin/caddy"),
                "/usr/bin",
                api_port=19761,
                external_port=19762,
            )
        ]
        self.assertEqual(
            jobs[0]["ProgramArguments"],
            [
                str(self.base / "BugPilot/bin/bugpilot-lan"),
                "serve",
                "--entry",
                "lan",
                "--port",
                "19761",
            ],
        )
        self.assertEqual(
            jobs[1]["ProgramArguments"],
            [
                str(self.base / "BugPilot/bin/bugpilot-external"),
                "serve",
                "--entry",
                "external",
                "--port",
                "19762",
            ],
        )
        wrapper = install.wrapper_data(
            self.base / "BugPilot",
            "/usr/bin",
            "demo.local",
            "192.168.9.6",
            lan_port=9443,
            api_port=19761,
            external_port=19762,
        ).decode()
        self.assertIn("export BUGPILOT_LAN_PORT=9443", wrapper)
        self.assertIn("export BUGPILOT_API_PORT=19761", wrapper)
        self.assertIn("export BUGPILOT_EXTERNAL_PORT=19762", wrapper)

    def test_installer_accepts_any_python_3_13_patch_and_rejects_other_minors(self):
        with patch.object(install.sys, "platform", "darwin"):
            for version in ((3, 12, 9, "final", 0), (3, 14, 0, "final", 0)):
                with patch.object(install.sys, "version_info", version):
                    with self.assertRaisesRegex(install.InstallError, "Python 3.13"):
                        install.main(["--dry-run"])
            with (
                patch.object(install.sys, "version_info", (3, 13, 14, "final", 0)),
                patch.object(install, "validate_payload", return_value="0.1.1"),
                patch.object(
                    install.shutil, "which", return_value="/opt/homebrew/bin/caddy"
                ),
                patch.object(
                    install, "lan_endpoints", return_value=("demo.local", "192.168.9.6")
                ),
            ):
                install.main(["--dry-run"])

    def test_reject_incomplete_cli_and_prevent_downgrade(self):
        source = self.release_source()
        tools = self.terminal_bin("terminal")
        _, root = self.run_installer(source, tools, "install")
        previous = install.current_release(root)
        with patch.object(
            install,
            "checked",
            return_value="--json --branch --auto-merge --no-auto-merge",
        ):
            with self.assertRaisesRegex(install.InstallError, "--expect-registration"):
                install.check_cli("python", source, root)
        with patch.object(
            install,
            "checked",
            return_value="--json --branch --auto-merge --no-auto-merge --allow-model-data --allow-shared-repo --expect-registration",
        ):
            with self.assertRaisesRegex(install.InstallError, "path"):
                install.check_cli("python", source, root)
        (source / "src/bugpilot/__init__.py").write_text('__version__ = "0.1.0"')
        with self.assertRaisesRegex(install.InstallError, "downgrade"):
            self.run_installer(source, tools, "upgrade")
        self.assertEqual(install.current_release(root), previous)

    def test_offline_install_requires_explicit_lan_upgrade(self):
        source = self.release_source()
        tools = self.terminal_bin("terminal")
        with patch.object(install, "lan_endpoints", return_value=("demo.local", None)):
            _, root = self.run_installer(source, tools, "install")
        with patch.object(
            install, "lan_endpoints", return_value=("demo.local", "192.168.9.6")
        ):
            self.run_installer(source, tools, "upgrade", auto_ip=True)
            self.assertEqual(
                install.exported(install.current_release(root), "BUGPILOT_LAN_IP"), ""
            )
            self.run_installer(
                source, tools, "upgrade", "--lan-ip", "192.168.9.6", auto_ip=True
            )
            self.assertEqual(
                install.exported(install.current_release(root), "BUGPILOT_LAN_IP"),
                "192.168.9.6",
            )

    def test_upgrade_refuses_active_worker_and_rechecks_before_switch(self):
        source = self.release_source()
        tools = self.terminal_bin("terminal")
        _, root = self.run_installer(source, tools, "install")
        previous = install.current_release(root)
        with (root / "worker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(install.InstallError, "worker.lock"):
                self.run_installer(source, tools, "upgrade")
        with (root / "merge.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(install.InstallError, "merge.lock"):
                self.run_installer(source, tools, "upgrade")
        for check in ("web_preview_busy", "wechat_busy", "android_busy"):
            with patch.object(install, check, side_effect=[[], [123]]):
                with self.assertRaisesRegex(install.InstallError, "123"):
                    self.run_installer(source, tools, "upgrade")
            self.assertEqual(install.current_release(root), previous)
        self.run_installer(source, tools, "upgrade")
        self.assertNotEqual(install.current_release(root), previous)

    def test_upgrade_keeps_the_installed_path_whatever_the_terminal(self):
        source = self.release_source()
        first, second = self.terminal_bin("first"), self.terminal_bin("second")
        wrapper, _ = self.run_installer(source, first, "install")
        installed = wrapper.read_bytes()
        self.assertIn(first, exported_path(wrapper).split(os.pathsep))
        wrapper, root = self.run_installer(source, second, "upgrade")
        self.assertEqual(wrapper.read_bytes(), installed)
        self.assertNotIn(second, exported_path(wrapper))
        caddy = plistlib.loads(
            (
                install.current_release(root) / ".install" / install.LABELS[3]
            ).read_bytes()
        )
        self.assertEqual(caddy["EnvironmentVariables"]["PATH"], exported_path(wrapper))

    def test_upgrade_refresh_preserves_ports_and_explicit_override(self):
        source = self.release_source()
        path = self.terminal_bin("first")
        self.run_installer(
            source,
            path,
            "install",
            "--lan-port",
            "9443",
            "--api-port",
            "19761",
            "--external-port",
            "19762",
        )
        _, root = self.run_installer(
            source, path, "upgrade", "--refresh-path", "--api-port", "20761"
        )
        current = install.current_release(root)
        self.assertEqual(
            [
                install.exported(current, "BUGPILOT_" + k + "_PORT")
                for k in ("LAN", "API", "EXTERNAL")
            ],
            ["9443", "20761", "19762"],
        )

    def test_redirected_gvm_parent_not_in_installer_path(self):
        user = self.base / "user"
        user.mkdir()
        outside = self.base / "external"
        (outside / "gos/go1.24.2/bin").mkdir(parents=True)
        (user / ".gvm").symlink_to(outside)
        self.assertNotIn("go1.24.2", install.runtime_path(user, ""))

    def test_upgrade_with_refresh_path_collects_the_terminal_path(self):
        source = self.release_source()
        first, second = self.terminal_bin("first"), self.terminal_bin("second")
        self.run_installer(source, first, "install")
        wrapper, _ = self.run_installer(
            source, f"{second}:/usr/bin", "upgrade", "--refresh-path"
        )
        entries = exported_path(wrapper).split(os.pathsep)
        self.assertIn(second, entries)
        self.assertNotIn(first, entries)
        self.assertEqual(entries[0], str(wrapper.parent))
        self.assertEqual(entries[-len(SYSTEM_PATH) :], list(SYSTEM_PATH))
        self.assertEqual(len(entries), len(set(entries)))

    def test_upgrade_without_caddy_on_the_kept_path_points_to_refresh_path(self):
        source = self.release_source()
        first, second = self.terminal_bin("first"), self.terminal_bin("second")
        wrapper, _ = self.run_installer(source, first, "install")
        installed = wrapper.read_bytes()
        (Path(first) / "caddy").unlink()
        with self.assertRaisesRegex(install.InstallError, "--refresh-path"):
            self.run_installer(source, second, "upgrade")
        self.assertEqual(wrapper.read_bytes(), installed)
        wrapper, _ = self.run_installer(source, second, "upgrade", "--refresh-path")
        self.assertIn(second, exported_path(wrapper).split(os.pathsep))

    def test_first_install_without_caddy_does_not_suggest_refresh_path(self):
        empty = self.base / "empty"
        empty.mkdir()
        with self.assertRaisesRegex(
            install.InstallError, r"^Caddy is missing\..*PATH\.$"
        ):
            self.run_installer(self.release_source(), str(empty), "install")
        self.assertFalse((self.base / "user").exists())

    def test_first_install_collects_the_terminal_path(self):
        source = self.release_source()
        terminal = self.terminal_bin("terminal")
        wrapper, _ = self.run_installer(source, terminal, "install")
        self.assertIn(terminal, exported_path(wrapper).split(os.pathsep))

    def test_saved_path_needs_one_well_formed_wrapper_copy(self):
        self.assertIsNone(install.saved_path(None))
        release = self.base / "versions/v1"
        (release / ".install").mkdir(parents=True)
        self.assertIsNone(install.saved_path(release))
        wrapper = install.wrapper_data(
            self.base, "/opt/tools bin:/usr/bin", "demo.local", None
        )
        (release / ".install/bugpilot").write_bytes(wrapper)
        self.assertEqual(install.saved_path(release), "/opt/tools bin:/usr/bin")
        self.assertEqual(install.exported(release, "BUGPILOT_LAN_HOST"), "demo.local")
        # A loopback-only install exports an empty address, never a missing line.
        self.assertEqual(install.exported(release, "BUGPILOT_LAN_IP"), "")
        (release / ".install/bugpilot").write_bytes(b"#!/bin/sh\nexport PATH='open\n")
        self.assertIsNone(install.saved_path(release))

    def bound_install(self, address, index):
        """A managed data root whose wrapper, snapshot and Caddy config bind ``address``."""
        user = self.base / f"user{index}"
        root = user / "BugPilot data"
        release = root / "versions/v1"
        (release / ".install").mkdir(parents=True)
        tools = self.terminal_bin(f"tools{index}")
        original = install.wrapper_data(root, tools, "demo.local", address)
        (release / ".install/bugpilot").write_bytes(original)
        wrapper = user / ".local/bin/bugpilot"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_bytes(original)
        (root / install.CADDYFILE).parent.mkdir(parents=True)
        (root / install.CADDYFILE).write_text("bind 127.0.0.1 192.168.9.6")
        return user, root, release, wrapper, tools

    def test_address_assigned_detects_an_address_that_left_the_mac(self):
        self.assertTrue(install.address_assigned("127.0.0.1"))
        self.assertFalse(install.address_assigned("192.0.2.1"))

    def test_rebind_moves_a_binding_whose_address_left_the_mac(self):
        _, root, release, wrapper, tools = self.bound_install("192.168.9.6", 0)
        with (
            patch.object(install, "address_assigned", return_value=False) as assigned,
            patch.object(
                install, "lan_endpoints", return_value=("demo.local", "192.168.10.7")
            ),
            patch.object(install, "checked", return_value="") as validate,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(
                install.rebind(root, release, wrapper, tools), "192.168.10.7"
            )
        assigned.assert_called_once_with("192.168.9.6")
        # The candidate is validated before it replaces the live config.
        self.assertIn(root / "caddy/.Caddyfile.rebind", validate.call_args.args[0])
        config = (root / install.CADDYFILE).read_text()
        self.assertIn("bind 127.0.0.1 192.168.10.7", config)
        self.assertNotIn("192.168.9.6", config)
        for path in (wrapper, release / ".install/bugpilot"):
            content = path.read_bytes()
            self.assertIn(b"export BUGPILOT_LAN_IP=192.168.10.7\n", content)
            self.assertIn(f"export PATH={shlex.quote(tools)}".encode(), content)
        self.assertEqual(wrapper.stat().st_mode & 0o777, 0o700)
        self.assertFalse((root / "caddy/.Caddyfile.rebind").exists())

    def test_rebind_leaves_valid_loopback_only_and_offline_bindings_alone(self):
        # A still-owned address may be an explicit --lan-ip choice; without a private
        # IPv4 there is nothing to bind to yet, so both wait for the next start.
        for index, (address, owned, detected) in enumerate(
            (
                ("192.168.9.6", True, ("demo.local", "192.168.10.7")),
                (None, False, ("demo.local", "192.168.10.7")),
                ("192.168.9.6", False, ("demo.local", None)),
            )
        ):
            with self.subTest(address=address, owned=owned, detected=detected):
                _, root, release, wrapper, tools = self.bound_install(address, index)
                files = (
                    wrapper,
                    release / ".install/bugpilot",
                    root / install.CADDYFILE,
                )
                before = [path.read_bytes() for path in files]
                with (
                    patch.object(install, "address_assigned", return_value=owned),
                    patch.object(install, "lan_endpoints", return_value=detected),
                    patch.object(
                        install, "checked", side_effect=AssertionError
                    ) as check,
                ):
                    self.assertIsNone(install.rebind(root, release, wrapper, tools))
                check.assert_not_called()
                self.assertEqual([path.read_bytes() for path in files], before)

    def managed_services(self):
        """(env, wrapper) of an installation with every managed file in place."""
        user = self.base / "user"
        root = user / "BugPilot data"
        root.mkdir(mode=0o700, parents=True)
        release = root / "versions/v1"
        (release / ".install").mkdir(parents=True)
        (root / ".installed-by-bugpilot").write_bytes(install.MARKER)
        (root / "current").symlink_to(Path("versions") / "v1")
        wrapper = user / ".local/bin/bugpilot"
        (wrapper.parent).mkdir(parents=True)
        content = install.wrapper_data(root, "/usr/bin", "demo.local", "192.168.9.6")
        (release / ".install/bugpilot").write_bytes(content)
        install.atomic_write(wrapper, content, 0o700)
        (root / "bin").mkdir(mode=0o700, parents=True)
        for name, data in install.service_wrappers(
            wrapper, Path("/opt/homebrew/bin/caddy")
        ).items():
            install.atomic_write(root / "bin" / name, data, 0o700)
            (release / ".install" / name).write_bytes(data)
        plists = {
            label: user / f"Library/LaunchAgents/{label}.plist"
            for label in install.LABELS
        }
        for label, data in install.service_templates(
            root, wrapper, Path("/opt/homebrew/bin/caddy"), "/usr/bin"
        ):
            plists[label].parent.mkdir(parents=True, exist_ok=True)
            plists[label].write_bytes(data)
            (release / ".install" / label).write_bytes(data)
        return {
            "HOME": str(user),
            "BUGPILOT_HOME": str(root),
            "PATH": "/usr/bin",
        }, wrapper

    def test_start_restarts_serving_agents_after_a_rebind(self):
        env, wrapper = self.managed_services()
        output = StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value="192.168.10.7") as rebind,
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services") as start,
            patch.object(install, "refresh_qr") as refresh,
            redirect_stdout(output),
        ):
            agents.return_value.loaded.return_value = [install.LABELS[3]]
            install.main(["start"])
        rebind.assert_called_once()
        refresh.assert_called_once_with(wrapper)
        # start only loads missing agents, but a moved binding needs the old ones restarted.
        start.assert_called_once()
        self.assertEqual(start.call_args.args[3], "192.168.10.7")
        self.assertTrue(start.call_args.kwargs["restart"])
        self.assertIn(
            "LAN binding moved to https://192.168.10.7:8443", output.getvalue()
        )

    def test_rebind_alone_touches_no_agent_when_the_binding_is_fine(self):
        env, _ = self.managed_services()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services") as start,
            redirect_stdout(StringIO()) as output,
        ):
            self.assertIsNone(install.main(["rebind"]))
        agents.assert_not_called()
        start.assert_not_called()
        self.assertEqual(output.getvalue(), "")

    def test_start_names_a_binding_that_left_while_offline(self):
        env, _ = self.managed_services()
        output = StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=False),
            patch.object(install, "LaunchAgents"),
            patch.object(install, "start_services"),
            redirect_stdout(output),
        ):
            install.main(["start"])
        self.assertIn(
            "LAN address 192.168.9.6 left this Mac and no private IPv4 is available yet",
            output.getvalue(),
        )

    def test_uninstall_services_removes_service_wrappers_and_plists(self):
        env, wrapper = self.managed_services()
        root = Path(env["BUGPILOT_HOME"])
        user = Path(env["HOME"])
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "LaunchAgents") as agents,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["uninstall-services"])
        self.assertTrue(wrapper.is_file())
        for name in install.SERVICE_WRAPPERS.values():
            self.assertFalse((root / "bin" / name).exists())
        for label in install.LABELS:
            self.assertFalse((user / f"Library/LaunchAgents/{label}.plist").exists())

    def test_release_payload_ships_get_started_and_runtime_path_discovers_gvm(self):
        self.assertIn("get-started.md", install.PAYLOAD)
        self.assertIn("get-started.md", install.REQUIRED)
        user = self.base / "gvm-user"
        go_new = user / ".gvm/gos/go1.24.2/bin"
        go_old = user / ".gvm/gos/go1.22.1/bin"
        for folder in (go_new, go_old):
            folder.mkdir(parents=True)
        entries = install.runtime_path(user, "/usr/bin").split(os.pathsep)
        self.assertEqual(entries[0], str(user / ".local/bin"))
        self.assertIn(str(go_new), entries)
        self.assertIn(str(go_old), entries)
        self.assertLess(entries.index(str(go_new)), entries.index(str(go_old)))
        self.assertIn(str(user / ".sdkman/candidates/gradle/current/bin"), entries)
        self.assertIn(str(user / ".fvm/default/bin"), entries)

    def test_direct_restart_and_rebind_preserve_custom_ports_and_lan_ip(self):
        env, wrapper = self.managed_services()
        root = Path(env["BUGPILOT_HOME"])
        user = Path(env["HOME"])
        release = install.current_release(root)
        custom = install.wrapper_data(
            root,
            "/usr/bin",
            "demo.local",
            "192.168.9.6",
            lan_port=9443,
            api_port=19761,
            external_port=19762,
        )
        (release / ".install/bugpilot").write_bytes(custom)
        install.atomic_write(wrapper, custom, 0o700)
        for label, data in install.service_templates(
            root,
            wrapper,
            Path("/opt/homebrew/bin/caddy"),
            "/usr/bin",
            api_port=19761,
            external_port=19762,
        ):
            (user / f"Library/LaunchAgents/{label}.plist").write_bytes(data)
            (release / ".install" / label).write_bytes(data)

        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None) as rebind,
            patch.object(install, "address_assigned", return_value=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services") as start,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["restart"])
        rebind.assert_called_once()
        self.assertEqual(
            rebind.call_args.kwargs,
            {"lan_port": 9443, "api_port": 19761, "external_port": 19762},
        )
        start.assert_called_once()
        self.assertEqual(start.call_args.args[3], "192.168.9.6")
        self.assertEqual(
            {
                k: start.call_args.kwargs[k]
                for k in ("lan_port", "api_port", "external_port")
            },
            {"lan_port": 9443, "api_port": 19761, "external_port": 19762},
        )

    def test_upgrade_preserves_saved_tool_env_unless_refreshed(self):
        source = self.release_source()
        path = self.terminal_bin("first")
        sdk_dir = self.base / "android-sdk"
        jdk_dir = self.base / "jdk-home"
        sdk_dir.mkdir()
        jdk_dir.mkdir()
        self.run_installer(
            source,
            path,
            "install",
            extra_env={"ANDROID_HOME": str(sdk_dir), "JAVA_HOME": str(jdk_dir)},
        )
        # Upgrade in a clean non-login environment (no ANDROID_HOME / JAVA_HOME).
        _, root = self.run_installer(source, path, "upgrade")
        lan_plist = plistlib.loads(
            (
                install.current_release(root) / ".install" / install.LABELS[0]
            ).read_bytes()
        )
        self.assertEqual(
            lan_plist.get("EnvironmentVariables"),
            {"ANDROID_HOME": str(sdk_dir), "JAVA_HOME": str(jdk_dir)},
        )
        # A different terminal must not silently change the service toolchain.
        _, root = self.run_installer(
            source,
            path,
            "upgrade",
            extra_env={
                "JAVA_HOME": str(self.base),
                "PUB_HOSTED_URL": "https://pub.dev",
            },
        )
        self.assertEqual(
            install.saved_tool_env(install.current_release(root)),
            lan_plist["EnvironmentVariables"],
        )
        # Explicit --refresh-path re-samples from the clean environment.
        _, root = self.run_installer(source, path, "upgrade", "--refresh-path")
        refreshed = plistlib.loads(
            (
                install.current_release(root) / ".install" / install.LABELS[0]
            ).read_bytes()
        )
        self.assertNotIn("EnvironmentVariables", refreshed)

    def test_install_preserves_flutter_developer_and_whitelisted_pub_urls_and_prints_checklist(
        self,
    ):
        if (
            sys.platform != "darwin"
            or sys.version_info[:2] != (3, 13)
            or os.getuid() == 0
        ):
            self.skipTest("requires non-root macOS and Python 3.13")
        source = self.release_source()
        path = self.terminal_bin("first")
        flutter_dir = self.base / "flutter-sdk"
        dev_dir = self.base / "Xcode.app/Contents/Developer"
        flutter_dir.mkdir(parents=True)
        dev_dir.mkdir(parents=True)
        user = self.base / "user"
        root = user / "BugPilot data"
        buf = StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "HOME": str(user),
                    "BUGPILOT_HOME": str(root),
                    "PATH": path,
                    "FLUTTER_ROOT": str(flutter_dir),
                    "DEVELOPER_DIR": str(dev_dir),
                    "PUB_HOSTED_URL": "https://pub.flutter-io.cn",
                    "FLUTTER_STORAGE_BASE_URL": "https://evil.example.invalid",
                },
                clear=True,
            ),
            patch.object(install, "SOURCE", source),
            patch.object(
                install,
                "checked",
                return_value="--json --branch --auto-merge --no-auto-merge --allow-model-data --allow-shared-repo --expect-registration [path]",
            ),
            patch.object(install, "SYSTEM_PATH", SYSTEM_PATH),
            redirect_stdout(buf),
        ):
            install.main(
                [
                    "--no-services",
                    "--lan-host",
                    "demo.local",
                    "--lan-ip",
                    "192.168.9.6",
                    "install",
                ]
            )

        lan_plist = plistlib.loads(
            (
                install.current_release(root) / ".install" / install.LABELS[0]
            ).read_bytes()
        )
        env_vars = lan_plist.get("EnvironmentVariables") or {}
        self.assertEqual(env_vars.get("FLUTTER_ROOT"), str(flutter_dir))
        # Untrusted DEVELOPER_DIR outside /Applications/Xcode or /Library/Developer is rejected.
        self.assertNotIn("DEVELOPER_DIR", env_vars)
        self.assertEqual(env_vars.get("PUB_HOSTED_URL"), "https://pub.flutter-io.cn")
        self.assertNotIn("FLUTTER_STORAGE_BASE_URL", env_vars)

        # Trusted DEVELOPER_DIR under /Library/Developer or /Applications/Xcode is preserved.
        trusted_dev = next(
            (
                p
                for p in (
                    Path("/Library/Developer/CommandLineTools"),
                    Path("/Applications/Xcode.app/Contents/Developer"),
                )
                if p.is_dir()
            ),
            None,
        )
        if trusted_dev is not None:
            with patch.dict(
                os.environ, {"DEVELOPER_DIR": str(trusted_dev)}, clear=True
            ):
                tpl = plistlib.loads(
                    list(
                        install.service_templates(
                            root,
                            user / ".local/bin/bugpilot",
                            Path("/opt/homebrew/bin/caddy"),
                            "/usr/bin",
                        )
                    )[0][1]
                )
            self.assertEqual(
                (tpl.get("EnvironmentVariables") or {}).get("DEVELOPER_DIR"),
                str(trusted_dev),
            )

        out = buf.getvalue()
        # PATH did not contain ~/.local/bin, so installer warns with PATH snippet and full-path 4-step checklist.
        self.assertIn(".local/bin", out)
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', out)
        self.assertIn("首次上手 4 步清单", out)
        self.assertIn(" admin-code", out)
        self.assertIn(" agents refresh", out)
        self.assertIn(" doctor", out)
        self.assertIn(" init", out)

    def _make_managed_venv_python(self, root):
        """Create a realistic macOS venv layout where .venv/bin/python is a symlink."""
        venv = root / "versions/v1/.venv"
        bindir = venv / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
        host_python = self.base / "host-python3.13"
        host_python.write_text("#!/bin/sh\n")
        host_python.chmod(0o700)
        python = bindir / "python"
        if python.exists() or python.is_symlink():
            python.unlink()
        python.symlink_to(host_python)
        return python

    def test_stop_invokes_preview_stop_via_managed_release_python(self):
        env, _wrapper = self.managed_services()
        user = Path(env["HOME"])
        root = Path(env["BUGPILOT_HOME"])
        python = self._make_managed_venv_python(root)
        self.assertTrue(python.is_symlink())
        state_path = user / ".bugpilot/previews/active/control/state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "run_id": 12,
                    "status": "ready",
                    "access": "lan",
                    "lan_ip": "192.168.1.10",
                }
            )
        )
        events = []
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(
                install,
                "checked",
                side_effect=lambda *a, **kw: events.append(("preview-stop", a, kw)),
            ) as checked,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            agents.return_value.stop.side_effect = lambda label: events.append(
                ("agent-stop", label)
            )
            install.main(["stop"])
        checked.assert_called_once()
        # LaunchAgents must all stop before preview-stop runs (prevents new previews racing in).
        self.assertEqual(
            [e[0] for e in events],
            ["agent-stop"] * len(install.LABELS) + ["preview-stop"],
        )
        args, kwargs = checked.call_args
        # Must keep the un-resolved venv symlink path so Python reads pyvenv.cfg.
        self.assertEqual(args[0], [python, "-P", "-m", "bugpilot", "preview-stop"])
        self.assertEqual(args[1], "Could not stop active web preview")
        self.assertEqual(kwargs["timeout"], 30)
        self.assertEqual(kwargs["env"]["BUGPILOT_HOME"], str(root))
        self.assertEqual(kwargs["env"]["PYTHONPATH"], str(root / "versions/v1/src"))

        # If LaunchAgents ownership check fails, stop_preview must NOT be invoked.
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "checked") as checked,
        ):
            agents.return_value.loaded.side_effect = install.InstallError("foreign")
            with self.assertRaisesRegex(install.InstallError, "foreign"):
                install.main(["stop"])
        checked.assert_not_called()

        # Best-effort: preview-stop failure logs to stderr without failing `stop`.
        err = StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(
                install,
                "checked",
                side_effect=install.InstallError(
                    "Could not stop active web preview (exit 1)."
                ),
            ),
            redirect_stdout(StringIO()),
            redirect_stderr(err),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["stop"])
        self.assertIn("Could not stop active web preview", err.getvalue())

        # `uninstall-services` also stops active preview after stopping LaunchAgents.
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["uninstall-services"])
        checked.assert_called_once()
        self.assertEqual(
            checked.call_args.args[0], [python, "-P", "-m", "bugpilot", "preview-stop"]
        )
        for label in install.LABELS:
            self.assertFalse((user / f"Library/LaunchAgents/{label}.plist").exists())

        # Symlinked pyvenv.cfg or .venv directory is refused.
        cfg = root / "versions/v1/.venv/pyvenv.cfg"
        foreign_cfg = self.base / "foreign-pyvenv.cfg"
        foreign_cfg.write_text("home = /usr/bin\n")
        cfg.unlink()
        cfg.symlink_to(foreign_cfg)
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "checked") as checked,
        ):
            install.stop_preview(root, root / "versions/v1", user)
        checked.assert_not_called()

    def test_preview_state_empty_env_and_symlink_hardening(self):
        env, _wrapper = self.managed_services()
        user = Path(env["HOME"])
        control = user / ".bugpilot/previews/active/control"
        control.mkdir(parents=True, exist_ok=True)
        state_path = control / "state.json"
        payload = json.dumps(
            {"run_id": 12, "status": "ready", "access": "lan", "lan_ip": "192.168.1.10"}
        )
        state_path.write_text(payload)
        caddy_path = control / "Caddyfile"
        caddy_path.write_text(
            "https://192.168.1.10:18443 {\n\tbind 127.0.0.1 192.168.1.10\n}\n"
        )

        # Empty BUGPILOT_PREVIEWS="" falls back to user/.bugpilot/previews (not CWD/active).
        with patch.dict(os.environ, {**env, "BUGPILOT_PREVIEWS": ""}, clear=True):
            self.assertEqual(
                install._preview_root(user), user / ".bugpilot/previews/active"
            )
            state = install._active_preview_state(user)
            self.assertIsNotNone(state)
            self.assertEqual(state["run_id"], 12)

        # Symlinked state.json is ignored rather than followed.
        foreign_state = self.base / "foreign-state.json"
        foreign_state.write_text(payload)
        state_path.unlink()
        state_path.symlink_to(foreign_state)
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(install._active_preview_state(user))
        state_path.unlink()
        state_path.write_text(payload)

        # Symlinked Caddyfile is ignored rather than followed.
        foreign_caddy = self.base / "foreign-Caddyfile"
        foreign_caddy.write_text(caddy_path.read_text())
        caddy_path.unlink()
        caddy_path.symlink_to(foreign_caddy)
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                install._active_preview_lan_ip(
                    user, {"status": "ready", "access": "lan"}
                ),
                "",
            )
        caddy_path.unlink()
        caddy_path.write_text(foreign_caddy.read_text())

        # Symlinked parent directory (`control` or `active`) is ignored.
        foreign_control = self.base / "foreign-control"
        foreign_control.mkdir()
        (foreign_control / "state.json").write_text(payload)
        shutil.rmtree(control)
        control.symlink_to(foreign_control)
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(install._active_preview_state(user))
        control.unlink()
        active_dir = user / ".bugpilot/previews/active"
        foreign_active = self.base / "foreign-active"
        (foreign_active / "control").mkdir(parents=True)
        (foreign_active / "control/state.json").write_text(payload)
        shutil.rmtree(active_dir)
        active_dir.symlink_to(foreign_active)
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(install._active_preview_state(user))

    def test_rebind_and_restart_rebind_stale_lan_preview(self):
        env, wrapper = self.managed_services()
        user = Path(env["HOME"])
        control = user / ".bugpilot/previews/active/control"
        control.mkdir(parents=True, exist_ok=True)
        # Legacy state.json without lan_ip: installer falls back to Caddyfile bind line.
        (control / "state.json").write_text(
            json.dumps({"run_id": 12, "status": "ready", "access": "lan"})
        )
        (control / "Caddyfile").write_text(
            "https://192.168.1.10:18443 {\n\tbind 127.0.0.1 192.168.1.10\n}\n"
        )

        # Offline scheduled `rebind` (bound address no longer on NIC) stays quiet.
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=False),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            install.main(["rebind"])
        agents.assert_not_called()
        checked.assert_not_called()

        # Scheduled `rebind` when main service is online on 192.168.9.6 heals stale preview.
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            install.main(["rebind"])
        agents.assert_not_called()
        checked.assert_called_once_with(
            [wrapper, "preview-rebind", "--ip", "192.168.9.6"],
            "Could not rebind active web preview",
            timeout=30,
        )

        # `start` (not moved) heals a stale LAN preview whose IP differs from managed bound IP.
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=True),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services"),
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["start"])
        checked.assert_called_once_with(
            [wrapper, "preview-rebind", "--ip", "192.168.9.6"],
            "Could not rebind active web preview",
            timeout=30,
        )

        # `restart` prefers managed bound IP over stray terminal BUGPILOT_LAN_IP.
        with (
            patch.dict(os.environ, {**env, "BUGPILOT_LAN_IP": "10.0.0.99"}, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=True),
            patch.object(install, "sync_caddy_config"),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services") as start_services,
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["restart"])
        self.assertEqual(start_services.call_args.args[3], "192.168.9.6")
        checked.assert_called_once_with(
            [wrapper, "preview-rebind", "--ip", "192.168.9.6"],
            "Could not rebind active web preview",
            timeout=30,
        )

        # Best-effort: rebind_preview failure logs to stderr without failing `restart`.
        err = StringIO()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=True),
            patch.object(install, "sync_caddy_config"),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services"),
            patch.object(
                install,
                "checked",
                side_effect=install.InstallError(
                    "Could not rebind active web preview (exit 1)."
                ),
            ),
            redirect_stdout(StringIO()),
            redirect_stderr(err),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["restart"])
        self.assertIn("Could not rebind active web preview", err.getvalue())

        # `rebind` after an IP move invokes preview-rebind with the moved IP.
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value="192.168.10.7"),
            patch.object(install, "sync_domain_dns"),
            patch.object(install, "refresh_qr"),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services"),
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["rebind"])
        checked.assert_called_once_with(
            [wrapper, "preview-rebind", "--ip", "192.168.10.7"],
            "Could not rebind active web preview",
            timeout=30,
        )

        # `restart` skips spawning preview-rebind when the active preview is loopback-only.
        (control / "state.json").write_text(
            json.dumps({"run_id": 13, "status": "ready", "access": "loopback"})
        )
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind", return_value=None),
            patch.object(install, "address_assigned", return_value=True),
            patch.object(install, "sync_caddy_config"),
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services"),
            patch.object(install, "checked") as checked,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["restart"])
        checked.assert_not_called()

    def test_cli_preview_errors_and_scheduled_stale_preview_rebind(self):
        from bugpilot import __main__ as cli_main
        from bugpilot import preview as preview_mod
        from bugpilot.previews.shared import PreviewError

        home = self.base / "cli-home"
        home.mkdir(mode=0o700)
        cli_env = {
            "HOME": str(self.base / "user"),
            "BUGPILOT_HOME": str(home),
            "BUGPILOT_LAN_IP": "127.0.0.1",
            "PATH": "/usr/bin:/bin",
        }

        # preview-stop and preview-rebind convert PreviewError to clean CLI error exit 1.
        for argv, target in (
            (["preview-stop"], "stop"),
            (["preview-rebind", "--ip", "192.168.9.6"], "rebind_lan"),
        ):
            err = StringIO()
            with (
                patch.dict(os.environ, cli_env, clear=True),
                patch.object(
                    preview_mod, target, side_effect=PreviewError("预览进程身份异常")
                ),
                redirect_stderr(err),
            ):
                code = cli_main.main(argv)
            self.assertEqual(code, 1)
            self.assertIn("预览进程身份异常", err.getvalue())

        # Scheduled run heals stale LAN preview via real preview.lan_binding_stale()
        # even when the main service binding is healthy.
        previews_dir = self.base / "cli-previews"
        control = previews_dir / "active/control"
        control.mkdir(parents=True)
        (control / "state.json").write_text(
            json.dumps(
                {
                    "run_id": 15,
                    "status": "ready",
                    "access": "lan",
                    "lan_ip": "192.168.1.10",
                    "url": "https://192.168.1.10:18443",
                }
            )
        )
        live_env = {
            **cli_env,
            "BUGPILOT_LAN_IP": "192.168.9.6",
            "BUGPILOT_PREVIEWS": str(previews_dir),
        }
        with (
            patch.dict(os.environ, live_env, clear=True),
            patch.object(cli_main, "binding_stale", return_value=False),
            patch.object(preview_mod, "rebind_lan", return_value=True) as rebind_lan,
            patch("bugpilot.worker.run", return_value=[]) as scan,
            redirect_stdout(StringIO()),
        ):
            code = cli_main.main(["run", "--scheduled"])
        self.assertEqual(code, 0)
        rebind_lan.assert_called_once_with()
        scan.assert_called_once_with(None, True)

        # Best-effort: failure in preview rebind never aborts the scheduled worker scan.
        err = StringIO()
        with (
            patch.dict(os.environ, cli_env, clear=True),
            patch.object(cli_main, "binding_stale", return_value=False),
            patch.object(preview_mod, "lan_binding_stale", return_value=True),
            patch.object(
                preview_mod, "rebind_lan", side_effect=PreviewError("重绑临时失败")
            ),
            patch("bugpilot.worker.run", return_value=[]) as scan,
            redirect_stdout(StringIO()),
            redirect_stderr(err),
        ):
            code = cli_main.main(["run", "--scheduled"])
        self.assertEqual(code, 0)
        self.assertIn("重绑临时失败", err.getvalue())
        scan.assert_called_once_with(None, True)


if __name__ == "__main__":
    unittest.main()
