from contextlib import closing, redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import sqlite3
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
        (source / "src/bugpilot/__init__.py").write_text(
            f"__version__ = {__import__('bugpilot').__version__!r}\n"
        )
        bundle = source / "web/dist/assets/index-fixture1.js"
        bundle.parent.mkdir(parents=True, exist_ok=True)
        bundle.write_text("export {}")
        (source / "web/dist/index.html").write_text(
            '<script type="module" src="/assets/index-fixture1.js"></script>'
        )
        (source / "web/dist/manifest.json").write_text(
            json.dumps(
                {
                    "index.html": {"file": "assets/index-fixture1.js", "isEntry": True},
                }
            )
        )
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
            self.assertIn("src/bugpilot/__init__.py", paths)
            self.assertEqual(
                paths,
                set(install.REQUIRED) | {"web/dist/assets/index-fixture1.js"},
            )
            self.assertTrue(all(entry.isfile() for entry in entries))
        before = archive.read_bytes()
        os.utime(source / "src/bugpilot/__init__.py", (120, 120))
        rebuilt = package.build(source, self.base / "rebuilt.tar.gz")
        self.assertEqual(rebuilt.read_bytes(), before)
        with self.assertRaisesRegex(install.InstallError, "already exists"):
            package.build(source, archive)
        self.assertEqual(archive.read_bytes(), before)

    def test_package_includes_hashed_webp_referenced_by_the_entry(self):
        source = self.release_source()
        dist = source / "web/dist"
        inventory = dist / "manifest.json"
        manifest = json.loads(inventory.read_bytes())
        avatar = "assets/admin-female-fixture1.webp"
        (dist / avatar).write_bytes(b"avatar")
        manifest["src/assets/admin-female.webp"] = {"file": avatar}
        inventory.write_text(json.dumps(manifest))
        with self.assertRaisesRegex(install.InstallError, "manifest"):
            package.build(source)

        manifest["index.html"]["assets"] = [avatar]
        inventory.write_text(json.dumps(manifest))
        with tarfile.open(package.build(source)) as tar:
            system = "linux" if sys.platform == "linux" else "macos"
            name = (
                f"bugpilot-{install.release_version(source)}-{system}/web/dist/{avatar}"
            )
            self.assertEqual(tar.extractfile(name).read(), b"avatar")

    def test_package_verifiable_digest_and_no_overwrite_even_on_second_publish_failure(
        self,
    ):
        source = self.release_source()
        archive = package.build(source, self.base / "demo.tar.gz")
        sidecar = archive.with_name(archive.name + ".sha256")
        self.assertEqual(
            sidecar.read_text(),
            f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  demo.tar.gz\n",
        )
        archive.unlink()
        sidecar.write_bytes(b"keep")
        with self.assertRaisesRegex(install.InstallError, "already exists"):
            package.build(source, archive)
        self.assertFalse(archive.exists())
        self.assertEqual(sidecar.read_bytes(), b"keep")
        sidecar.unlink()
        link = os.link

        def publish(src, dest):
            if Path(dest) == sidecar:
                Path(dest).write_bytes(b"another publisher")
            link(src, dest)

        with patch("os.link", side_effect=publish), self.assertRaises(FileExistsError):
            package.build(source, archive)
        self.assertFalse(archive.exists())
        self.assertEqual(sidecar.read_bytes(), b"another publisher")

    def test_release_rejects_surplus_files_missing_licenses_and_unsafe_asset_inventory(
        self,
    ):
        source = self.release_source()
        for rel in (
            "src/bugpilot/untracked.py",
            "src/bugpilot/.env",
            "web/dist/assets/debug-private1.js",
            "web/dist/assets/unlisted-fixture1.webp",
            "web/dist/extra.json",
        ):
            path = source / rel
            with self.subTest(rel=rel):
                path.write_text("not a release file")
                with self.assertRaisesRegex(install.InstallError, "Unexpected"):
                    package.build(source)
                path.unlink()
        for rel in (
            "LICENSE",
            "CONTRIBUTING.md",
            "SECURITY.md",
            "web/dist/licenses/THIRD-PARTY.md",
            "web/dist/licenses/LICENSE-NotoSansSC.txt",
            "requirements.lock",
            "web/dist/assets/index-fixture1.js",
        ):
            with self.subTest(rel=rel):
                path = source / rel
                original = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(install.InstallError, rel):
                    install.validate_payload(source)
                path.write_bytes(original)
        inventory = source / "web/dist/manifest.json"
        manifest = json.loads(inventory.read_bytes())
        for asset in (
            "assets/admin-male.webp",
            "assets/../admin-male-fixture1.webp",
            "assets/admin-male-fixture1.webp.exe",
        ):
            with self.subTest(asset=asset):
                manifest["index.html"]["assets"] = [asset]
                inventory.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(install.InstallError, "manifest"):
                    install.validate_payload(source)
        for data in (
            "[]",
            "{}",
            "{",
            '{"index.html": {"isEntry": true, "file":"../secret.js"}}',
            '{"index.html":{"file":"assets/.env","isEntry":true}}',
        ):
            with self.subTest(data=data):
                inventory.write_text(data)
                with self.assertRaisesRegex(install.InstallError, "manifest"):
                    install.validate_payload(source)

    def test_release_rejects_stale_web_entry_and_hardlinked_inputs(self):
        source = self.release_source()
        entry = source / "web/dist/index.html"
        html = entry.read_text()
        for invalid in (
            html.replace("fixture1", "obsolete"),
            html + '<link rel="stylesheet" href="/assets/index-obsolete.css">',
        ):
            with self.subTest(html=invalid):
                entry.write_text(invalid)
                with self.assertRaisesRegex(install.InstallError, "index.html"):
                    install.validate_payload(source)
        entry.write_text(html)
        path = self.base / "unrelated"
        path.write_text("private")
        asset = source / "web/dist/assets/index-fixture1.js"
        asset.unlink()
        asset.hardlink_to(path)
        with self.assertRaisesRegex(install.InstallError, "index-fixture1.js"):
            package.build(source)

    def test_onboarding_release_example_checks_the_download_before_extraction(self):
        # Exercise the shipped example offline against a real package layout.
        guide = (install.SOURCE / "get-started.md").read_text()
        code = guide.split("```python\n", 1)[1].split("\n```", 1)[0]
        source = self.release_source()
        ver = install.release_version(source)
        (source / "src/bugpilot/__main__.py").write_text("--expect-registration")
        archive = package.build(source)
        name = archive.name
        payload = archive.read_bytes()
        assets = [{"name": name}, {"name": name + ".sha256"}]
        other_os = (
            name.replace("-linux.", "-macos.")
            if "-linux." in name
            else name.replace("-macos.", "-linux.")
        )
        assets.extend([{"name": other_os}, {"name": other_os + ".sha256"}])
        (source / "src/bugpilot/__main__.py").write_text(
            "from .cli.parser import parser"
        )
        absent = package.build(source, self.base / "absent.tar.gz").read_bytes()
        (source / "src/bugpilot/cli/parser.py").write_text("--expect-registration")
        split = package.build(source, self.base / "split.tar.gz").read_bytes()
        # An archive can have a valid digest and name but a different internal version.
        (source / "src/bugpilot/__init__.py").write_text('__version__ = "0.1.2"\n')
        other = package.build(source, self.base / "other.tar.gz").read_bytes()
        for case in (
            "missing",
            "mismatch",
            "wrong-name",
            "wrong-platform",
            "downgrade",
            "wrong-version",
            "valid",
            "split",
            "no-registration",
        ):
            with self.subTest(case):
                dest = self.base / case
                dest.mkdir()
                manifest = {
                    "tag_name": f"v{ver}",
                    "assets": assets[:1]
                    if case == "missing"
                    else assets[2:]
                    if case == "wrong-platform"
                    else assets,
                }
                body = {
                    "wrong-version": other,
                    "split": split,
                    "no-registration": absent,
                }.get(case, payload)
                checksum = hashlib.sha256(body).hexdigest()
                target = "other.tar.gz" if case == "wrong-name" else name
                responses = [
                    BytesIO(json.dumps(manifest).encode()),
                    BytesIO(f"{checksum}  {target}\n".encode()),
                    BytesIO(body + b"x" if case == "mismatch" else body),
                ]
                with (
                    patch.object(
                        sys, "argv", ["-", "9.9.9" if case == "downgrade" else ""]
                    ),
                    patch("urllib.request.urlopen", side_effect=responses) as opened,
                    patch("tempfile.mkdtemp", return_value=str(dest)),
                    redirect_stdout(StringIO()),
                ):
                    if case in {"valid", "split"}:
                        exec(code, {})
                        self.assertEqual(
                            install.validate_payload(
                                dest / name.removesuffix(".tar.gz")
                            ),
                            ver,
                        )
                        self.assertIn(
                            f"/releases/download/v{ver}/" + name,
                            opened.call_args.args[0],
                        )
                    elif case == "no-registration":
                        with self.assertRaisesRegex(SystemExit, "缺少接入能力"):
                            exec(code, {})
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

    def test_linux_units_keep_arguments_and_environment_separate(self):
        root = self.base / "fixture %n $HOME"
        with patch.object(install, "LINUX", True):
            templates = dict(
                install.service_templates(
                    root,
                    self.base / "cli",
                    "/usr/bin/caddy",
                    "/usr/bin:/bin",
                    api_port=18001,
                    external_port=18002,
                    saved_env={},
                )
            )
            self.assertEqual(install.lan_endpoints(None, None), ("127.0.0.1", None))
        self.assertEqual(set(templates), set(install.LABELS))
        lan, external, scheduled, caddy = (
            templates[key].decode() for key in install.LABELS
        )
        self.assertIn('ExecStart=:"', lan)
        self.assertIn('fixture %%n $HOME/bin/bugpilot-lan"', lan)
        self.assertIn('"--port" "18001"', lan)
        self.assertIn('"--port" "18002"', external)
        self.assertIn("RestartSec=60", scheduled)
        self.assertIn("XDG_DATA_HOME=", caddy)
        self.assertNotIn("XDG_DATA_HOME=", lan)
        with self.assertRaises(install.InstallError):
            install.systemd_unit(
                {"ProgramArguments": ["/bin/true\nExecStart=/bin/false"]}
            )

    def test_systemd_rejects_foreign_units_overrides_and_changed_definitions(self):
        label = install.LABELS[0]
        unit_dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        path = unit_dir / (label + ".service")
        props = (
            f"LoadState=loaded\nActiveState=active\nFragmentPath={path}\n"
            "DropInPaths=\nNeedDaemonReload=no"
        )
        with patch.object(
            install.SystemdUser, "_run", return_value=str(unit_dir)
        ) as run:
            manager = install.SystemdUser({label: path})
            run.return_value = props
            self.assertEqual(manager.loaded({label: True}), [label])
            with self.assertRaises(install.InstallError):
                manager.loaded({})
            for key, other in (
                ("DropInPaths=", "DropInPaths=/foreign"),
                (str(path), "/foreign"),
                ("Reload=no", "Reload=yes"),
            ):
                run.return_value = props.replace(key, other)
                with self.assertRaises(install.InstallError):
                    manager.stop(label)
                self.assertEqual(run.call_args.args[0], "show")

    @patch.object(install, "LINUX", False)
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

    def test_first_boot_failure_keeps_the_program_bound_to_the_new_database(self):
        from bugpilot import db

        root = self.base / "fresh"
        self.enterContext(install.installation_lock(root))
        release = (
            root / "versions" / (install.release_version(install.SOURCE) + "-fresh")
        )
        (release / ".install").mkdir(parents=True)
        (release / "src/bugpilot").mkdir(parents=True)
        for name in ("__init__.py", "db.py"):
            shutil.copyfile(
                install.SOURCE / "src/bugpilot" / name, release / "src/bugpilot" / name
            )
        wrapper = install.wrapper_data(root, "/usr/bin", "demo.local", None)
        (release / ".install/bugpilot").write_bytes(wrapper)
        (release / "Caddyfile").write_text("fresh")
        (root / "caddy").mkdir()

        def fail_after_setup(*args, **kwargs):
            db.setup()
            raise install.InstallError("health")

        agents = Mock()
        with (
            patch.dict(os.environ, {"BUGPILOT_HOME": str(root)}),
            patch.object(db, "RELEASE", release),
            patch.object(install, "wait_for_services", side_effect=fail_after_setup),
            self.assertRaisesRegex(install.InstallError, "已保留 current"),
        ):
            install.activate(
                root,
                None,
                release,
                {"bugpilot": wrapper},
                {"bugpilot": self.base / "cli"},
                {},
                agents,
                [],
                None,
            )
        self.assertEqual(agents.stop.call_count, len(install.LABELS))
        self.assertEqual(install.current_release(root), release)
        self.assertTrue((root / "bugpilot.sqlite3").is_file())
        install.check_existing_database(root, release)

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

    @patch.object(install, "LINUX", False)
    def test_dry_run_reports_conflicting_ports_and_path_source_without_writes(self):
        source = self.release_source()
        path = self.terminal_bin("preflight")
        user = self.base / "user"
        root = user / "dry"
        out = StringIO()
        with (
            patch.dict(
                os.environ,
                {"HOME": str(user), "PATH": path, "BUGPILOT_HOME": str(root)},
                clear=True,
            ),
            patch.object(install, "SOURCE", source),
            patch.object(
                install,
                "check_free_ports",
                side_effect=install.InstallError("port 29555 busy"),
            ) as precheck,
            patch.object(install, "stage") as stage,
            redirect_stdout(out),
        ):
            install.main(
                [
                    "--dry-run",
                    "--lan-host",
                    "demo.local",
                    "--lan-ip",
                    "192.168.9.6",
                    "--api-port",
                    "29555",
                ]
            )
        stage.assert_not_called()
        self.assertEqual(precheck.call_args.kwargs["api_port"], 29555)
        self.assertIn("port 29555 busy", out.getvalue())
        self.assertIn("PATH", out.getvalue())
        self.assertIn("3.13", out.getvalue())
        self.assertFalse(root.exists())

    def test_loaded_agent_does_not_exempt_a_new_port(self):
        with (
            patch.object(install, "exported", return_value=None),
            patch("socket.socket") as sock,
        ):
            sock.return_value.__enter__.return_value.bind.side_effect = OSError("busy")
            install.check_free_ports(None, install.LABELS, previous=self.base)
            with self.assertRaisesRegex(install.InstallError, "29555"):
                install.check_free_ports(
                    None, install.LABELS, previous=self.base, api_port=29555
                )

    @patch.object(install, "LINUX", False)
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

    @patch.object(install, "LINUX", False)
    def test_installer_accepts_any_python_3_13_patch_and_rejects_other_minors(self):
        with (
            patch.object(install.sys, "platform", "darwin"),
            patch.dict(os.environ, {"BUGPILOT_HOME": str(self.base / "test-home")}),
        ):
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
        with self.assertRaisesRegex(install.InstallError, "downgrade"):
            self.run_installer(source, tools, "install")
        self.assertEqual(install.current_release(root), previous)

    def test_existing_install_requires_consistent_release_identity(self):
        source = self.release_source()
        tools = self.terminal_bin("terminal")
        _, root = self.run_installer(source, tools, "install")
        old = install.current_release(root)
        (old / "src/bugpilot/__init__.py").write_text('__version__ = "9.9.9"')
        for action in ("install", "upgrade"):
            with self.assertRaises(install.InstallError):
                self.run_installer(source, tools, action)
        self.assertEqual(install.current_release(root), old)

    def test_database_rejects_future_schema_and_blocks_writes_in_maintenance(self):
        from bugpilot import db
        from bugpilot.api import create_app
        from fastapi.testclient import TestClient

        self.enterContext(patch.dict(os.environ, {"BUGPILOT_HOME": str(self.base)}))
        db.setup()
        database = self.base / "bugpilot.sqlite3"
        with closing(sqlite3.connect(database)) as conn:
            current = conn.execute("PRAGMA user_version").fetchone()[0]
            self.assertGreater(current, 0)
            conn.execute("PRAGMA user_version=999")
            with self.assertRaisesRegex(ValueError, "版本"):
                db.setup()
            with self.assertRaisesRegex(ValueError, "版本"), db.connect(write=True):
                self.fail("a future database was opened for writing")
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 999)
            conn.execute(f"PRAGMA user_version={current}")
        marker = self.base / ".upgrade.json"
        marker.write_text("{}")
        with self.assertRaisesRegex(ValueError, "维护"):
            db.setup()
        with self.assertRaisesRegex(ValueError, "维护"), db.connect(write=True):
            self.fail("CLI/worker opened a maintenance database")
        with (
            patch("bugpilot.agents.start_background_refresh") as refresh,
            TestClient(
                create_app(warm_agents=True), base_url="http://localhost"
            ) as api,
            TestClient(create_app("external")) as external,
        ):
            self.assertEqual(api.get("/healthz").status_code, 200)
            self.assertEqual(external.get("/healthz").status_code, 403)
            self.assertEqual(api.get("/api/me").status_code, 503)
            self.assertEqual(
                api.post("/api/login", json={"code": "x"}).status_code, 503
            )
            refresh.assert_not_called()
            marker.unlink()
            self.assertNotEqual(api.get("/api/me").status_code, 503)

    def test_api_recovers_interrupted_attachments_after_maintenance(self):
        from threading import Event

        from bugpilot import agents, db
        from bugpilot.api import create_app
        from fastapi.testclient import TestClient

        self.enterContext(patch.dict(os.environ, BUGPILOT_HOME=str(self.base)))
        db.setup()
        marker = self.base / ".upgrade.json"
        marker.write_text("{}")
        image = self.base / "attachments" / ("a" * 40 + ".png")
        image.touch(mode=0o600)
        pending = image.with_name(f".{image.name}.pending")
        pending.hardlink_to(image)
        ready = Event()
        with (
            patch.object(agents, "start_background_refresh", side_effect=ready.set),
            TestClient(create_app(warm_agents=True)),
        ):
            self.assertTrue(pending.exists())
            self.assertTrue(image.exists())
            marker.unlink()
            self.assertTrue(ready.wait(5))
            self.assertFalse(pending.exists())
            self.assertFalse(image.exists())

    def legacy_upgrade(self, *, services=False):
        """Real pre-versioned schema and staged migration code, no launchctl or pip."""
        source = self.release_source()
        tools = self.terminal_bin("terminal")
        wrapper, root = self.run_installer(source, tools, "install")
        self.enterContext(
            patch.dict(
                os.environ,
                {"BUGPILOT_HOME": str(root), "HOME": str(root.parent), "PATH": tools},
            )
        )
        old = install.current_release(root)
        release = (
            root / "versions" / (install.release_version(install.SOURCE) + "-test")
        )
        shutil.copytree(old / ".install", release / ".install")
        shutil.copytree(
            install.SOURCE / "src/bugpilot",
            release / "src/bugpilot",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        (release / "scripts").mkdir()
        shutil.copyfile(
            install.SOURCE / "scripts/install.py", release / "scripts/install.py"
        )
        (release / ".venv/bin").mkdir(parents=True)
        install.atomic_write(
            release / ".venv/bin/python",
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n'.encode(),
            0o700,
        )
        (release / "Caddyfile").write_text("new")
        (root / install.CADDYFILE).write_text("old")
        for name in ("attachments/keep", "wechat/key", "certs/key", "caddy/data/keep"):
            path = root / name
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.write_bytes(b"keep")
        conn = self.enterContext(closing(sqlite3.connect(root / "bugpilot.sqlite3")))
        conn.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT NOT NULL,
              email TEXT NOT NULL DEFAULT '', admin INTEGER NOT NULL DEFAULT 0,
              code_hash TEXT NOT NULL UNIQUE);
            INSERT INTO users VALUES(1,'old','','1','sample');
            INSERT INTO users VALUES(2,'visitor','tester@example.invalid',0,'visitor-hash');
            CREATE TABLE projects(id TEXT PRIMARY KEY, name TEXT, root TEXT,
              access TEXT, enabled INTEGER, repos TEXT, fault TEXT, round INTEGER);
            INSERT INTO projects VALUES('P0001','old','/unused','lan',0,'[]','',0);
            CREATE TABLE members(project_id TEXT REFERENCES projects(id),
              user_id INTEGER REFERENCES users(id), PRIMARY KEY(project_id,user_id));
            INSERT INTO members VALUES('P0001',2);
            CREATE TABLE bugs(project_id TEXT NOT NULL REFERENCES projects(id), number INTEGER NOT NULL,
              reporter_id INTEGER NOT NULL REFERENCES users(id), reporter TEXT NOT NULL,
              description TEXT NOT NULL, priority INTEGER NOT NULL CHECK(priority BETWEEN 0 AND 3),
              module TEXT NOT NULL, device TEXT NOT NULL, version TEXT NOT NULL,
              steps TEXT NOT NULL, expected TEXT NOT NULL, test_version TEXT NOT NULL DEFAULT '',
              status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
              PRIMARY KEY(project_id,number));
            INSERT INTO bugs VALUES ('P0001',1,2,'visitor','legacy',1,'','','','','','','closed','t');
            CREATE TABLE attachments(id INTEGER PRIMARY KEY, project_id TEXT, number INTEGER,
              filename TEXT UNIQUE, media_type TEXT, FOREIGN KEY(project_id,number) REFERENCES bugs);
            INSERT INTO attachments VALUES(1,'P0001',1,'keep','image/png');
            CREATE TABLE runs(id INTEGER PRIMARY KEY, project_id TEXT, number INTEGER NOT NULL,
              stage TEXT, result TEXT, started_at TEXT, heartbeat INTEGER, branch TEXT);
            INSERT INTO runs VALUES(7,'P0001',1,'build','ready','t',0,'main');
            CREATE TABLE build_runs(run_id INTEGER PRIMARY KEY REFERENCES runs(id),
              platform TEXT NOT NULL, origin TEXT NOT NULL, step TEXT NOT NULL DEFAULT '');
            INSERT INTO build_runs VALUES(7,'android','manual','ready');
            CREATE TABLE install_tokens(token_hash TEXT PRIMARY KEY,
              project_id TEXT REFERENCES projects(id), number INTEGER NOT NULL,
              platform TEXT, run_id INTEGER REFERENCES runs(id), user_id INTEGER REFERENCES users(id),
              created_at TEXT, expires_at TEXT);
            INSERT INTO install_tokens VALUES('fixture','P0001',1,'android',7,2,'t','later');
            INSERT INTO settings VALUES('wal-sentinel','old');
        """)
        self.assertGreater((root / "bugpilot.sqlite3-wal").stat().st_size, 0)
        self.enterContext(patch.object(install, "refresh_qr"))
        self.enterContext(redirect_stdout(StringIO()))
        agents = Mock() if services else None
        targets = {"bugpilot": wrapper}
        if agents:
            active = set()
            agents.loaded.side_effect = lambda files: list(active)
            agents.start.side_effect = active.add
            agents.stop.side_effect = active.remove
        args = (
            root,
            old,
            release,
            {"bugpilot": wrapper.read_bytes()},
            targets,
            install.owned_files(old, targets),
            agents,
            [],
            None,
        )
        return root, old, release, conn, args

    def test_same_version_upgrade_rehearses_real_migration_and_keeps_private_wal_backup(
        self,
    ):
        from bugpilot import operations, project_views

        root, old, release, conn, args = self.legacy_upgrade()
        with conn:
            conn.execute("ALTER TABLE users ADD COLUMN legacy_note TEXT")
        install.activate(*args)
        self.assertEqual(install.current_release(root), release)
        self.assertTrue(old.is_dir())
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(
            conn.execute("SELECT id,number FROM runs").fetchall(), [(7, 1)]
        )
        self.assertEqual(
            conn.execute("SELECT code FROM users").fetchall(), [("",), ("",)]
        )
        self.assertEqual(
            conn.execute(
                "SELECT u.email,b.description,a.filename,t.token_hash FROM install_tokens t "
                "JOIN members m USING(project_id,user_id) JOIN users u ON u.id=m.user_id "
                "JOIN bugs b USING(project_id,number) JOIN attachments a USING(project_id,number) "
                "JOIN runs r ON r.id=t.run_id WHERE t.run_id=7"
            ).fetchall(),
            [("tester@example.invalid", "legacy", "keep", "fixture")],
        )
        self.assertGreater(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        for index, columns in (
            ("project_bugs", ["project_id", "updated_at", "number"]),
            ("recent_bugs", ["updated_at", "number", "project_id"]),
            ("project_runs", ["project_id", "id"]),
        ):
            self.assertEqual(
                [row[2] for row in conn.execute(f"PRAGMA index_info({index})")],
                columns,
            )
        self.assertEqual(
            conn.execute(
                "SELECT value FROM settings WHERE key='db_release'"
            ).fetchone()[0],
            release.name,
        )
        backup = root / "backups" / release.name / "bugpilot.sqlite3"
        self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(backup)) as saved:
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(
                saved.execute("SELECT * FROM settings").fetchall(),
                [("wal-sentinel", "old")],
            )
            self.assertNotIn(
                "code", [c[1] for c in saved.execute("PRAGMA table_info(users)")]
            )
        for name in ("attachments/keep", "wechat/key", "certs/key", "caddy/data/keep"):
            self.assertEqual((root / name).read_bytes(), b"keep")

        conn.row_factory = sqlite3.Row
        request = Mock()
        request.app.state.external = False
        user = conn.execute("SELECT * FROM users WHERE id=2").fetchone()
        ctx = operations.Context(conn, request, user_row=user)
        with conn:
            ctx.event("P0001", 1, "comment", "after migration")
        detail = project_views.detail("P0001", 1, ctx)
        self.assertEqual(detail.bug.reporter, "visitor")
        self.assertEqual(detail.events[-1].text, "after migration")
        self.assertEqual(detail.runs[0].id, 7)
        self.assertEqual(detail.runs[0].platform, "android")

    def test_rehearsal_rejects_missing_application_columns_before_switch(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        with conn:
            conn.execute("ALTER TABLE bugs DROP COLUMN description")
        with (
            patch.object(install, "wait_for_services") as health,
            self.assertRaisesRegex(install.InstallError, "预演"),
        ):
            install.activate(*args)
        health.assert_not_called()
        args[6].start.assert_not_called()
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_upgrade_rejects_low_space_before_switch(self):
        root, old, release, conn, args = self.legacy_upgrade()
        with patch.object(install.shutil, "disk_usage", return_value=Mock(free=0)):
            with self.assertRaisesRegex(install.InstallError, "空间"):
                install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_rehearsal_failure_leaves_original_schema_untouched(self):
        root, old, release, conn, args = self.legacy_upgrade()
        with conn:
            conn.execute("UPDATE runs SET project_id='missing'")
        with self.assertRaisesRegex(install.InstallError, "预演"):
            install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertNotIn(
            "code", [c[1] for c in conn.execute("PRAGMA table_info(users)")]
        )

    def test_health_failure_before_commit_stops_new_services_and_restores_configuration(
        self,
    ):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        with patch.object(
            install, "wait_for_services", side_effect=install.InstallError("health")
        ):
            with self.assertRaisesRegex(install.InstallError, "health"):
                install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(args[6].loaded({}), [])
        self.assertEqual((root / install.CADDYFILE).read_text(), "old")
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_failed_bootstrap_restores_matching_old_program_only(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        agents = args[6]
        agents.start.side_effect = install.InstallError("bootstrap")
        with self.assertRaisesRegex(install.InstallError, "bootstrap"):
            install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual((root / "attachments/keep").read_bytes(), b"keep")

    def test_failed_legacy_service_recovery_stops_writers_and_can_retry(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        marker = root / install.UPGRADE
        agents, loaded = args[6:8]
        loaded.extend(install.LABELS)
        for label in loaded:
            agents.start(label)
        states = []

        def fail_health(*a, **kw):
            states.append((install.current_release(root), marker.exists()))
            raise install.InstallError("health")

        with (
            patch.object(install, "wait_for_services", side_effect=fail_health),
            self.assertRaisesRegex(install.InstallError, "保留现场"),
        ):
            install.activate(*args)
        self.assertEqual(agents.loaded({}), [])
        self.assertTrue(marker.exists())
        self.assertEqual(states, [(release, True), (old, False)])
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        with patch.object(install, "wait_for_services"):
            install.recover_upgrade(root, args[4], agents)
        self.assertFalse(marker.exists())
        self.assertEqual(install.current_release(root), old)
        self.assertCountEqual(agents.loaded({}), loaded)

    def test_recovery_quiesces_remaining_legacy_jobs_before_refusing_new_writes(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        agents, loaded = args[6:8]
        loaded.extend(install.LABELS)
        for label in loaded:
            agents.start(label)
        with (
            patch.object(agents, "stop", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertTrue((root / install.UPGRADE).exists())
        with conn:
            conn.execute("UPDATE settings SET value='new' WHERE key='wal-sentinel'")
        with self.assertRaisesRegex(install.InstallError, "新写入"):
            install.recover_upgrade(root, args[4], agents)
        self.assertEqual(agents.loaded({}), [])
        self.assertTrue((root / install.UPGRADE).exists())
        self.assertEqual(
            conn.execute(
                "SELECT value FROM settings WHERE key='wal-sentinel'"
            ).fetchone()[0],
            "new",
        )

    def test_failed_old_service_start_preserves_intervening_writes(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        agents, loaded = args[6:8]
        loaded.extend(install.LABELS)
        for label in loaded:
            agents.start(label)
        start = agents.start.side_effect

        def partial_start(label):
            start(label)
            if install.current_release(root) == old:
                with conn:
                    conn.execute(
                        "UPDATE settings SET value='new' WHERE key='wal-sentinel'"
                    )
                raise install.InstallError("bootstrap")

        agents.start.side_effect = partial_start
        with (
            patch.object(
                install, "wait_for_services", side_effect=install.InstallError("health")
            ),
            self.assertRaisesRegex(install.InstallError, "bootstrap"),
        ):
            install.activate(*args)
        self.assertEqual(agents.loaded({}), [])
        with self.assertRaisesRegex(install.InstallError, "新写入"):
            install.recover_upgrade(root, args[4], agents)
        self.assertTrue((root / install.UPGRADE).exists())
        self.assertEqual(agents.loaded({}), [])
        self.assertEqual(
            conn.execute(
                "SELECT value FROM settings WHERE key='wal-sentinel'"
            ).fetchone()[0],
            "new",
        )

    def test_committed_migration_stays_in_maintenance_until_service_recovery(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        failure = install.InstallError("health")
        with (
            patch.object(
                install, "wait_for_services", side_effect=[None, failure, failure]
            ),
            self.assertRaisesRegex(install.InstallError, "保留现场"),
        ):
            install.activate(*args)
        self.assertTrue((root / ".upgrade.json").is_file())
        self.assertEqual(install.current_release(root), release)
        self.assertGreater(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        with conn:
            conn.execute("UPDATE settings SET value='new' WHERE key='wal-sentinel'")
        agents = args[6]
        agents.stop(install.LABELS[0])
        with (
            patch.object(
                agents, "start", side_effect=install.InstallError("bootstrap")
            ),
            self.assertRaisesRegex(install.InstallError, "bootstrap"),
        ):
            install.recover_upgrade(root, args[4], agents)
        self.assertTrue((root / ".upgrade.json").is_file())
        with patch.object(install, "wait_for_services") as health:
            install.recover_upgrade(root, args[4], agents)
            self.assertEqual(health.call_args.kwargs["expected_release"], release.name)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(install.current_release(root), release)
        self.assertEqual(
            conn.execute(
                "SELECT value FROM settings WHERE key='wal-sentinel'"
            ).fetchone()[0],
            "new",
        )

    def test_migration_failure_rolls_back_all_ddl_and_user_version(self):
        root, old, release, conn, args = self.legacy_upgrade()
        conn.executescript("""
            CREATE TRIGGER fail_receipt BEFORE INSERT ON settings WHEN NEW.key='db_release'
            BEGIN SELECT RAISE(ABORT, 'injected receipt failure'); END;
        """)
        with self.assertRaisesRegex(install.InstallError, "数据库迁移失败"):
            install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(
            conn.execute("SELECT * FROM members").fetchall(), [("P0001", 2)]
        )
        self.assertNotIn(
            "code", [c[1] for c in conn.execute("PRAGMA table_info(users)")]
        )
        self.assertFalse((root / ".upgrade.json").exists())

    def test_backup_damage_during_activation_never_reopens_for_business(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        backup = root / "backups" / release.name / "bugpilot.sqlite3"
        with (
            patch.object(
                install,
                "wait_for_services",
                side_effect=lambda *a, **kw: backup.write_bytes(b"broken"),
            ),
            self.assertRaisesRegex(install.InstallError, "保留现场"),
        ):
            install.activate(*args)
        self.assertTrue((root / ".upgrade.json").is_file())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertEqual(
            conn.execute("SELECT value FROM settings").fetchall(), [("old",)]
        )

    def test_new_program_cannot_claim_a_database_with_erased_receipts(self):
        root, old, release, conn, args = self.legacy_upgrade()
        install.activate(*args)
        with conn:
            conn.execute("DELETE FROM settings WHERE key LIKE 'db_%'")
            conn.execute("PRAGMA user_version=0")
        # Validate the same release fixture used by legacy_upgrade, even in a
        # fresh checkout that has never built web/dist.
        with patch.object(install, "SOURCE", self.base / "source"):
            for action in ("install", "upgrade"):
                with self.assertRaisesRegex(install.InstallError, "版本不匹配"):
                    install.main([action, "--no-services", "--lan-ip", "192.168.9.6"])
        with (
            patch.object(install, "LaunchAgents") as launcher,
            patch.object(install, "stop_wechat") as stop,
        ):
            for action in ("start", "restart", "rebind", "stop", "uninstall-services"):
                with self.assertRaisesRegex(install.InstallError, "版本不匹配"):
                    install.main([action])
            launcher.assert_not_called()
            stop.assert_not_called()
        self.assertEqual(install.current_release(root), release)

    def test_upgrade_refuses_unsafe_backup_directory_and_keeps_old_service(self):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        outside = self.base / "other"
        outside.mkdir()
        (root / "backups").symlink_to(outside)
        with self.assertRaisesRegex(install.InstallError, "symlinked"):
            install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertEqual(list(outside.iterdir()), [])
        args[6].stop.assert_not_called()
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_upgrade_interruption_before_migration_recovers_on_rerun(self):
        root, old, release, conn, args = self.legacy_upgrade()
        migrate = install.migrate

        def interrupt(candidate, home, expected=""):
            if expected:
                raise SystemExit(1)
            migrate(candidate, home)

        with (
            patch.object(install, "migrate", side_effect=interrupt),
            self.assertRaises(SystemExit),
        ):
            install.activate(*args)
        self.assertTrue((root / ".upgrade.json").is_file())
        digest = json.loads((root / ".upgrade.json").read_text())["sha256"]
        install.main(["upgrade", "--no-services"])
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        # A child orphaned before taking the database lock must not migrate
        # after recovery reactivated the old release with the same snapshot.
        with self.assertRaisesRegex(install.InstallError, "数据库迁移失败"):
            migrate(release, root, digest)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_interruption_after_commit_uses_receipt_and_never_restores_an_old_database(
        self,
    ):
        root, old, release, conn, args = self.legacy_upgrade()
        migrate = install.migrate

        def interrupt(candidate, home, expected=""):
            migrate(candidate, home, expected)
            if expected:
                raise SystemExit(1)

        with (
            patch.object(install, "migrate", side_effect=interrupt),
            self.assertRaises(SystemExit),
        ):
            install.activate(*args)
        self.assertTrue((root / ".upgrade.json").is_file())
        install.main(["install", "--no-services"])
        self.assertEqual(install.current_release(root), release)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertGreater(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_concurrent_legacy_write_during_handoff_blocks_rollback(self):
        root, old, release, conn, args = self.legacy_upgrade()
        migrate = install.migrate

        def interfere(candidate, home, expected=""):
            if expected:
                with conn:
                    conn.execute(
                        "UPDATE settings SET value='new' WHERE key='wal-sentinel'"
                    )
            migrate(candidate, home, expected)

        with (
            patch.object(install, "migrate", side_effect=interfere),
            self.assertRaisesRegex(install.InstallError, "保留现场"),
        ):
            install.activate(*args)
        self.assertEqual(install.current_release(root), release)
        self.assertTrue((root / ".upgrade.json").is_file())
        with self.assertRaisesRegex(install.InstallError, "保留现场"):
            install.main(["upgrade", "--no-services"])
        self.assertEqual(
            conn.execute("SELECT value FROM settings").fetchall(), [("new",)]
        )
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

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
        with (root / "notify.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(install.InstallError, "notify.lock"):
                self.run_installer(source, tools, "install")
        stage = install.stage
        with (root / "worker.lock").open("a") as lock:

            def begin_old_job(*args, **kwargs):
                # The old service can finish work during pip installation.
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return stage(*args, **kwargs)

            with patch.object(install, "stage", side_effect=begin_old_job):
                with self.assertRaisesRegex(install.InstallError, "worker.lock"):
                    self.run_installer(source, tools, "upgrade")
            self.assertEqual(install.current_release(root), previous)
        for check in ("web_preview_busy", "wechat_busy", "android_busy", "ios_busy"):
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
        # Installing a new manager after the first install must not silently change the service PATH.
        extra = self.base / "user/.nvm/versions/node/v24.21.0/bin/node"
        extra.parent.mkdir(parents=True)
        extra.touch(mode=0o700)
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
            patch.object(install.socket, "socket") as probe,
            patch.object(install, "checked", return_value="") as validate,
            redirect_stdout(StringIO()),
        ):
            self.assertEqual(
                install.rebind(root, release, wrapper, tools), "192.168.10.7"
            )
        assigned.assert_called_once_with("192.168.9.6")
        probe.return_value.__enter__.return_value.bind.assert_called_once_with(
            ("192.168.10.7", 8443)
        )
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

    @patch.object(install, "LINUX", False)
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

    @patch.object(install, "LINUX", False)
    def test_rebind_preflights_new_address_before_config_dns_or_service_changes(self):
        env, wrapper = self.managed_services()
        root = Path(env["BUGPILOT_HOME"])
        release = install.current_release(root)
        tools = self.terminal_bin("initial")
        manager = Path(env["HOME"]) / ".nvm/versions/node/v24.21.0/bin/node"
        manager.parent.mkdir(parents=True)
        manager.touch(mode=0o700)
        old = install.wrapper_data(
            root, tools, "demo.local", "192.168.9.6", lan_port=9443
        )
        snapshot = release / ".install/bugpilot"
        snapshot.write_bytes(old)
        install.atomic_write(wrapper, old, 0o700)
        live = root / install.CADDYFILE
        live.parent.mkdir()
        live.write_bytes(b"original")
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "address_assigned", return_value=False),
            patch.object(
                install, "lan_endpoints", return_value=("demo.local", "192.168.10.7")
            ),
            patch.object(install.socket, "socket") as socket,
            patch.object(install, "checked") as validate,
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "sync_domain_dns") as dns,
            patch.object(install, "refresh_qr") as qr,
            patch.object(install, "rebind_preview"),
            patch.object(install, "wait_for_services"),
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            bind = socket.return_value.__enter__.return_value.bind
            bind.side_effect = OSError("busy")
            for action in ("rebind", "start", "restart"):
                with (
                    self.subTest(action=action),
                    self.assertRaisesRegex(install.InstallError, "192.168.10.7:9443"),
                ):
                    install.main([action])
            self.assertEqual(bind.call_args_list, [call(("192.168.10.7", 9443))] * 3)
            self.assertEqual(live.read_bytes(), b"original")
            self.assertEqual(wrapper.read_bytes(), old)
            self.assertEqual(snapshot.read_bytes(), old)
            for change in (
                validate,
                dns,
                qr,
                agents.return_value.stop,
                agents.return_value.start,
            ):
                change.assert_not_called()
            bind.side_effect = None
            install.main(["rebind"])
        self.assertEqual(exported_path(wrapper), tools)
        self.assertEqual(install.saved_path(release), tools)
        self.assertIn("192.168.10.7", live.read_text())
        self.assertEqual(install.exported(release, "BUGPILOT_LAN_IP"), "192.168.10.7")
        dns.assert_called_once()

    @patch.object(install, "LINUX", False)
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

    @patch.object(install, "LINUX", False)
    def test_invalid_managed_path_stops_restart_before_rebinding(self):
        env, wrapper = self.managed_services()
        root = Path(env["BUGPILOT_HOME"])
        invalid = install.wrapper_data(root, ".:/usr/bin", "demo.local", "192.168.9.6")
        (install.current_release(root) / ".install/bugpilot").write_bytes(invalid)
        install.atomic_write(wrapper, invalid, 0o700)
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(install, "rebind") as rebind,
            patch.object(install, "LaunchAgents") as agents,
            self.assertRaisesRegex(install.InstallError, "upgrade --refresh-path"),
        ):
            install.main(["restart"])
        rebind.assert_not_called()
        agents.assert_not_called()
        self.assertEqual(wrapper.read_bytes(), invalid)

    @patch.object(install, "LINUX", False)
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

    @patch.object(install, "LINUX", False)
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

    @patch.object(install, "LINUX", False)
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
            patch.object(install, "sync_caddy_config") as sync,
            patch.object(install, "LaunchAgents") as agents,
            patch.object(install, "start_services") as start,
            redirect_stdout(StringIO()),
        ):
            agents.return_value.loaded.return_value = list(install.LABELS)
            install.main(["restart"])
        rebind.assert_called_once()
        self.assertEqual(rebind.call_args.args[3], "/usr/bin")
        self.assertEqual(sync.call_args.args[2], "/usr/bin")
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

    @patch.object(install, "LINUX", False)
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

    @patch.object(install, "LINUX", False)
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

    def _stage_release(self, root, old, suffix, *, caddy_text="new"):
        release = (
            root / "versions" / f"{install.release_version(install.SOURCE)}-{suffix}"
        )
        shutil.copytree(old / ".install", release / ".install")
        shutil.copytree(
            install.SOURCE / "src/bugpilot",
            release / "src/bugpilot",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        (release / "scripts").mkdir()
        shutil.copyfile(
            install.SOURCE / "scripts/install.py", release / "scripts/install.py"
        )
        (release / ".venv/bin").mkdir(parents=True)
        install.atomic_write(
            release / ".venv/bin/python",
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n'.encode(),
            0o700,
        )
        (release / "Caddyfile").write_text(caddy_text)
        return release

    def _next_upgrade(self, root, previous, args, suffix):
        release = self._stage_release(root, previous, suffix)
        targets = args[4]
        return (
            root,
            previous,
            release,
            args[3],
            targets,
            install.owned_files(previous, targets),
            None,
            [],
            None,
        )

    def test_upgrade_replaces_paired_snapshot_but_preserves_manual_backups(self):
        root, _, first, conn, args = self.legacy_upgrade()
        install.activate(*args)
        backups = root / "backups"
        # An earlier standalone full snapshot is paired with a config-only
        # rollback directory. Only this pair should be superseded.
        for path in (backups / first.name).glob("bugpilot.sqlite3*"):
            path.unlink()
        snapshot = backups / f"snapshot-20270101-123456-{first.name}"
        snapshot.mkdir(mode=0o700)
        digest = install.snapshot_database(root, snapshot / install.DATABASE)
        install.atomic_write(
            snapshot / "snapshot.json",
            json.dumps(
                {
                    "created_at": "2027-01-01T12:34:56+08:00",
                    "db_release": first.name,
                    "user_version": conn.execute("PRAGMA user_version").fetchone()[0],
                    "sha256": digest,
                }
            ).encode(),
        )
        manual = backups / "manual"
        shutil.copytree(snapshot, manual)
        (backups / "notes").write_text("keep")
        next_args = self._next_upgrade(root, first, args, "next")
        install.activate(*next_args)
        self.assertEqual(
            set(backups.iterdir()),
            {backups / next_args[2].name, manual, backups / "notes"},
        )
        self.assertEqual(install.checksum(manual / install.DATABASE), digest)
        self.assertEqual((backups / "notes").read_text(), "keep")

    def test_upgrade_prunes_only_verified_managed_backup_files(self):
        root, _, first, conn, args = self.legacy_upgrade()
        install.activate(*args)
        backups = root / "backups"
        good = backups / first.name
        outside = self.base / "outside"
        shutil.copytree(good, outside)
        (backups / "0.1.1-link").symlink_to(outside)
        for kind in ("extra", "symlink", "hardlink", "damaged", "unknown"):
            folder = backups / f"0.1.1-{kind}"
            shutil.copytree(good, folder)
            manifest = folder / "manifest.json"
            state = json.loads(manifest.read_bytes())
            state["candidate"] = folder.name
            manifest.write_text(json.dumps(state))
            db = folder / install.DATABASE
            if kind == "extra":
                (folder / "personal").write_text("keep")
            elif kind == "symlink":
                db.unlink()
                db.symlink_to(outside / install.DATABASE)
            elif kind == "hardlink":
                db.unlink()
                db.hardlink_to(outside / install.DATABASE)
            elif kind == "damaged":
                db.write_bytes(b"broken")
            else:
                manifest.write_text("not json")
        protected = set(backups.iterdir()) - {good}
        next_args = self._next_upgrade(root, first, args, "next")
        with redirect_stderr(StringIO()):
            install.activate(*next_args)
        self.assertFalse(good.exists())
        for folder in protected:
            self.assertTrue((folder / install.DATABASE).is_file())
            self.assertTrue((folder / "manifest.json").exists())
        self.assertTrue((backups / "0.1.1-link").is_symlink())
        self.assertEqual((backups / "0.1.1-extra/personal").read_text(), "keep")
        self.assertTrue((outside / install.DATABASE).is_file())

    def test_upgrade_prunes_only_after_committed_recovery(self):
        root, _, first, conn, args = self.legacy_upgrade()
        install.activate(*args)
        backups = root / "backups"
        old = backups / first.name / install.DATABASE
        digest = install.checksum(old)
        migrate = install.migrate

        def interrupt(candidate, home, expected=""):
            if not expected or candidate.name.endswith("-committed"):
                migrate(candidate, home, expected)
            if expected:
                raise SystemExit(1)

        for suffix in ("aborted", "committed"):
            next_args = self._next_upgrade(root, first, args, suffix)
            with (
                patch.object(install, "migrate", side_effect=interrupt),
                self.assertRaises(SystemExit),
            ):
                install.activate(*next_args)
            self.assertTrue((root / install.UPGRADE).exists())
            self.assertEqual(install.checksum(old), digest)
            install.main(["upgrade", "--no-services"])
            if suffix == "aborted":
                self.assertEqual(install.current_release(root), first)
                self.assertEqual(install.checksum(old), digest)
        self.assertEqual(install.current_release(root), next_args[2])
        self.assertEqual(list(backups.iterdir()), [backups / next_args[2].name])

    def test_upgrade_rechecks_new_backup_before_deleting_old_one(self):
        root, _, first, _, args = self.legacy_upgrade()
        install.activate(*args)
        old = root / "backups" / first.name / install.DATABASE
        digest = install.checksum(old)
        next_args = self._next_upgrade(root, first, args, "next")
        latest = root / "backups" / next_args[2].name

        def damage_after_cutover(wrapper):
            self.assertFalse((root / install.UPGRADE).exists())
            (latest / install.DATABASE).write_bytes(b"damaged")

        with (
            patch.object(install, "refresh_qr", side_effect=damage_after_cutover),
            redirect_stderr(StringIO()) as warnings,
        ):
            install.activate(*next_args)
        self.assertIn("未清理历史备份", warnings.getvalue())
        self.assertEqual(install.checksum(old), digest)
        self.assertEqual(install.current_release(root), next_args[2])

    def test_cleanup_error_does_not_reverse_a_successful_upgrade(self):
        root, _, first, _, args = self.legacy_upgrade()
        install.activate(*args)
        next_args = self._next_upgrade(root, first, args, "next")
        unlink = os.unlink
        old = (root / "backups" / first.name).stat()

        def deny_old_files(path, **kwargs):
            fd = kwargs.get("dir_fd")
            if fd is not None and os.path.samestat(os.fstat(fd), old):
                raise PermissionError("busy")
            unlink(path, **kwargs)

        with (
            patch.object(os, "unlink", side_effect=deny_old_files),
            redirect_stderr(StringIO()) as warnings,
        ):
            install.activate(*next_args)
        self.assertIn("未能清理旧备份", warnings.getvalue())
        self.assertEqual(install.current_release(root), next_args[2])
        self.assertFalse((root / install.UPGRADE).exists())
        self.assertTrue((root / "backups" / first.name / install.DATABASE).is_file())
        self.assertTrue(
            (root / "backups" / next_args[2].name / install.DATABASE).is_file()
        )
        self.assertEqual(install.rollback(root, args[4], None, dry_run=True), first)

    def test_rollback_switches_back_on_same_schema_and_updates_db_release(self):
        root, old, v1, conn, args = self.legacy_upgrade(services=True)
        wrapper = args[4]["bugpilot"]
        agents = args[6]
        with (
            patch.object(install, "wait_for_services"),
            patch.object(install, "probe_upgrade_sandbox", return_value=True),
        ):
            install.activate(*args)
        self.assertEqual(install.current_release(root), v1)

        # Perform a second same-schema upgrade (v1 -> v2), then roll back to v1.
        v2 = self._stage_release(root, v1, "same2", caddy_text="v2-caddy")
        targets = {"bugpilot": wrapper}
        with (
            patch.object(install, "wait_for_services"),
            patch.object(install, "probe_upgrade_sandbox", return_value=True),
        ):
            install.activate(
                root,
                v1,
                v2,
                {"bugpilot": wrapper.read_bytes()},
                targets,
                install.owned_files(v1, targets),
                agents,
                list(install.LABELS),
                None,
            )
        self.assertEqual(install.current_release(root), v2)
        self.assertEqual(
            list((root / "backups").iterdir()), [root / "backups" / v2.name]
        )
        self.assertTrue((root / "backups" / v2.name / install.DATABASE).is_file())
        with (
            patch.object(install, "wait_for_services") as wait,
            redirect_stdout(StringIO()),
        ):
            rolled = install.rollback(root, targets, agents, services=True)
        self.assertEqual(rolled, v1)
        self.assertEqual(install.current_release(root), v1)
        self.assertEqual(
            conn.execute(
                "SELECT value FROM settings WHERE key='db_release'"
            ).fetchone()[0],
            v1.name,
        )
        self.assertEqual(
            conn.execute("SELECT id,number FROM runs").fetchall(), [(7, 1)]
        )
        self.assertEqual((root / install.CADDYFILE).read_text(), "new")
        self.assertEqual(wait.call_args.kwargs["expected_release"], v1.name)

    def test_rollback_rejects_cross_schema_upgrade_without_modifying_state(self):
        root, old, v1, conn, args = self.legacy_upgrade(services=True)
        targets = args[4]
        agents = args[6]
        with (
            patch.object(install, "wait_for_services"),
            patch.object(install, "probe_upgrade_sandbox", return_value=True),
        ):
            install.activate(*args)
        self.assertEqual(install.current_release(root), v1)
        agents.stop.reset_mock()
        agents.start.reset_mock()
        with self.assertRaisesRegex(install.InstallError, "离线恢复指引"):
            install.rollback(root, targets, agents, services=True)
        agents.stop.assert_not_called()
        agents.start.assert_not_called()
        self.assertEqual(install.current_release(root), v1)
        self.assertEqual(
            conn.execute(
                "SELECT value FROM settings WHERE key='db_release'"
            ).fetchone()[0],
            v1.name,
        )

    @patch.object(install, "LINUX", False)
    def test_upgrade_sandbox_probe_skips_when_unavailable_and_rolls_back_on_failure(
        self,
    ):
        root, old, release, conn, args = self.legacy_upgrade(services=True)
        # Nested sandbox / unavailable sandbox-exec skips cleanly without rolling back.
        out = StringIO()
        with (
            patch.object(install, "sandbox_exec_usable", return_value=False),
            redirect_stdout(out),
        ):
            self.assertFalse(install.probe_upgrade_sandbox(root, release))
        self.assertIn("已跳过", out.getvalue())

        # Preview copy skips cleanly without touching sandbox-exec.
        with patch.dict(os.environ, {"BUGPILOT_PREVIEW_ID": "42"}):
            self.assertFalse(install.probe_upgrade_sandbox(root, release))

        # Probe failure during activate() triggers automatic rollback to `old`.
        with (
            patch.object(install, "wait_for_services"),
            patch.object(
                install,
                "probe_upgrade_sandbox",
                side_effect=install.InstallError("沙箱清扫探针失败"),
            ),
            self.assertRaisesRegex(install.InstallError, "沙箱清扫探针失败"),
        ):
            install.activate(*args)
        self.assertEqual(install.current_release(root), old)
        self.assertFalse((root / ".upgrade.json").exists())
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)

    def test_doctor_sandbox_sweep_probe_skips_in_nested_sandbox_and_passes_on_host(
        self,
    ):
        from bugpilot.cli import diagnostics

        nested = subprocess.CompletedProcess(
            args=["/usr/bin/sandbox-exec"], returncode=71, stdout="", stderr="denied"
        )
        with (
            patch.object(diagnostics.sys, "platform", "darwin"),
            patch.object(diagnostics.os, "access", return_value=True),
            patch.object(diagnostics.subprocess, "run", return_value=nested),
        ):
            skipped = diagnostics.probe_sandbox_sweep()
        self.assertEqual(skipped["status"], "skipped")
        self.assertTrue(skipped["ok"])

        if sys.platform == "darwin" and install.sandbox_exec_usable():
            passed = diagnostics.probe_sandbox_sweep()
            self.assertEqual(passed["status"], "passed")
            self.assertTrue(passed["ok"])


if __name__ == "__main__":
    unittest.main()
