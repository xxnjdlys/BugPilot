import base64
import hashlib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bugpilot import host, isolation
from bugpilot import linux_deps as deps


@unittest.skipUnless(
    sys.platform == "linux" and host.probe_host().supported,
    "requires systemd --user and a working Bubblewrap sandbox",
)
class LinuxIsolationTests(unittest.TestCase):
    def test_project_cannot_reach_host_listener(self):
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            pass
        result = subprocess.run(
            [
                host.LINUX_SANDBOX,
                *host.linux_sandbox_args(),
                "--",
                "/bin/bash",
                "-c",
                f"test -d /proc && ! (echo x > /dev/tcp/127.0.0.1/{port})",
            ],
            capture_output=True,
            cwd="/",
            env={"PATH": "/usr/bin:/bin"},
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"Connection refused", result.stderr)

    def test_task_can_write_only_scratch_and_cannot_modify_git(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        data = home / "data"
        source = home / "source"
        task = home / ".bugpilot/worktrees/task"
        session = home / "session"
        self.enterContext(
            patch.dict(
                os.environ,
                HOME=str(home),
                BUGPILOT_HOME=str(data),
                BUGPILOT_CACHE=str(home / "cache"),
                BUGPILOT_WORKTREES=str(task.parent),
            )
        )
        for path in (task, session / "home", session / "tmp", source / ".git", data):
            path.mkdir(parents=True)
        for path in (
            data / "private",
            source / "private",
            source / ".git/HEAD",
            task / ".git",
        ):
            path.write_text("original")
        profile = session / "bash.sb"
        wheels = deps._root(source) / "wheels"
        wheels.mkdir(mode=0o700, parents=True)
        (wheels / "sample.whl").write_text("verified")
        env = isolation.bash_env(session)
        profile.write_text(isolation.bash_profile(task, [source], session))
        command = f"""
        set -eu
        test ! -e '{source}/private'
        test ! -e '{data}/private'
        test ! -e '{profile}'
        test ! -e '{wheels}'
        test "$(cat "$PIP_FIND_LINKS/sample.whl")" = verified
        if touch "$PIP_FIND_LINKS/untrusted.whl"; then exit 1; fi
        test "$PIP_NO_INDEX" = 1
        test "$npm_config_offline" = true
        test "$(cat .git)" = original
        test "$(cat '{source}/.git/HEAD')" = original
        if echo wrong > .git; then exit 1; fi
        if echo wrong > '{source}/.git/HEAD'; then exit 1; fi
        touch scratch "$HOME/test" "$TMPDIR/test"
        """
        result = subprocess.run(
            isolation.bash_command(profile, command),
            cwd=task,
            env=env,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((task / "scratch").is_file())
        self.assertEqual((task / ".git").read_text(), "original")
        self.assertEqual((source / ".git/HEAD").read_text(), "original")


class LinuxProbeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tools = Path(temp.name).resolve()
        # Inject doubles only in the in-memory copy. The actual probe ignores PATH.
        source = Path(__file__).with_name("linux_host.sh").read_text()
        self.script = source.replace(
            "PATH=/usr/bin:/bin", 'PATH="$TOOLS":/usr/bin:/bin', 1
        )
        self.assertNotEqual(self.script, source)
        self.tool("uname", "echo Linux")
        self.tool("id", "echo 12345")
        self.tool("mktemp", 'exec /usr/bin/mktemp -d "$TOOLS/bugpilot-linux-XXXXXXXX"')
        self.tool("readlink", "echo net-outer")
        self.tool("systemd-run", 'echo 71 > pid; echo "v1 71 retained" > seen')
        self.tool(
            "systemctl",
            """
            [ "$1" = --user ]
            [ "$XDG_RUNTIME_DIR" = /run/user/12345 ]
            [ -z "${DBUS_SESSION_BUS_ADDRESS+x}" ]
            tools=${0%/*}
            case "$2" in
              show)
                if [ "$4" = --property=WorkingDirectory ]; then
                    echo "$tools/${3%.service}"
                else
                    cat pid
                fi ;;
              restart)
                read -r old < pid
                if [ ! -e "$tools/stale" ]; then echo "$((old + 1))" > pid; fi
                echo "$(cat current) $(cat pid) retained" > seen ;;
              stop) echo "$3" >> "$tools/stopped" ;;
              *) exit 1 ;;
            esac
            """,
        )

    def tool(self, name, code):
        path = self.tools / name
        path.write_text("#!/bin/sh\nset -eu\n" + code + "\n")
        path.chmod(0o700)

    def probe(self, status, *lines, foreign=False):
        result = subprocess.run(
            ["/bin/sh", "-s"],
            cwd=self.tools,
            input=self.script,
            capture_output=True,
            text=True,
            timeout=15,
            env={
                "TOOLS": str(self.tools),
                "GIT_DIR": str(self.tools / "untrusted"),
                "DBUS_SESSION_BUS_ADDRESS": "invalid",
            },
        )
        self.assertEqual(result.returncode, status, result)
        self.assertEqual(result.stdout.splitlines(), list(lines))
        self.assertEqual(result.stderr, "")
        self.assertEqual(list(self.tools.glob("bugpilot-linux-*")), [])
        self.assertFalse((self.tools / "untrusted").exists())
        if status == 1 and not foreign:
            stopped = (self.tools / "stopped").read_text().splitlines()
            self.assertEqual(len(stopped), 1)
            self.assertRegex(stopped[0], r"^bugpilot-linux-[a-zA-Z0-9]+\.service$")
        else:
            self.assertFalse((self.tools / "stopped").exists())

    def test_rejects_other_hosts_and_root_before_creating_resources(self):
        self.tool("mktemp", "exit 99")
        self.tool("uname", "echo Darwin")
        self.probe(2, "platform=unsupported")
        self.tool("uname", "echo Linux")
        self.tool("id", "echo 0")
        self.probe(2, "account=unsupported")

    def test_noop_sandbox_must_not_pass(self):
        self.tool("bwrap", "exit 0")
        self.probe(1, "worktree=ok", "service=ok", "sandbox=blocked")

    def test_failed_commands_cannot_be_masked_by_later_success(self):
        self.tool("git", "exit 1")
        self.tool("bwrap", "echo isolated > writable/result; exit 1")
        self.probe(1, "worktree=blocked", "service=ok", "sandbox=blocked")

    def test_stale_pid_fails_restart_and_still_stops_only_the_probe(self):
        (self.tools / "stale").touch()
        self.tool("bwrap", "echo isolated > writable/result")
        self.probe(1, "worktree=ok", "service=blocked", "sandbox=ok")

    def test_startup_error_still_stops_owned_unit(self):
        self.tool("git", "exit 1")
        self.tool("systemd-run", "exit 1")
        self.tool("bwrap", "exit 1")
        self.probe(1, "worktree=blocked", "service=blocked", "sandbox=blocked")

    def test_unknown_or_foreign_owner_prevents_stop(self):
        self.tool("git", "exit 1")
        self.tool("systemd-run", "exit 1")
        self.tool("bwrap", "exit 1")
        for reply in ("echo /other", 'echo "${0%/*}/${3%.service}"; exit 1'):
            with self.subTest(reply=reply):
                self.tool(
                    "systemctl",
                    'if [ "$2" = show ]; then '
                    + reply
                    + '; else touch "${0%/*}/stopped"; fi',
                )
                self.probe(
                    1,
                    "worktree=blocked",
                    "service=blocked",
                    "sandbox=blocked",
                    foreign=True,
                )


class DependencyTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.enterContext(patch.dict(os.environ, BUGPILOT_HOME=str(self.base / "data")))
        self.path = "/example/-/example-1.0.0.tgz"
        self.entry = {
            "version": "1.0.0",
            "resolved": "https://registry.npmjs.org" + self.path,
            "integrity": "sha512-"
            + base64.b64encode(hashlib.sha512(b"valid").digest()).decode(),
        }

    def lock(self, **changes):
        (self.repo / "package-lock.json").write_text(
            json.dumps(
                {
                    "lockfileVersion": 3,
                    "packages": {"node_modules/example": self.entry | changes},
                }
            )
        )

    def fetch(self, *files):
        with patch.object(sys, "platform", "linux"):
            return deps.fetch(
                self.repo, self.repo, files, self.base, time.monotonic() + 10
            )

    def test_nonpublic_dns_and_unknown_registries_do_not_connect(self):
        with patch("socket.getaddrinfo") as dns, patch("socket.socket") as connect:
            for address in (
                "127.0.0.1",
                "192.168.1.1",
                "169.254.169.254",
                "198.18.0.1",
                "224.0.0.1",
                "0.0.0.0",
            ):
                dns.return_value = [
                    (None, None, None, None, (ip, 443)) for ip in ("1.1.1.1", address)
                ]
                with (
                    self.subTest(address=address),
                    self.assertRaisesRegex(ValueError, "非公网"),
                ):
                    deps._read(
                        "registry.npmjs.org", self.path, 100, time.monotonic() + 5
                    )
            connect.assert_not_called()
            dns.reset_mock()
            with self.assertRaises(ValueError):
                deps._read("example.invalid", self.path, 100, time.monotonic() + 5)
            dns.assert_not_called()

    def test_pin_address_no_redirects_and_bounded_response(self):
        registry = "registry.npmjs.org"
        with (
            patch(
                "socket.getaddrinfo",
                return_value=[(None, None, None, None, ("1.1.1.1", 443))],
            ) as dns,
            patch("socket.socket") as sockets,
            patch("ssl.SSLContext") as tls,
            patch("http.client.HTTPSConnection") as connection,
        ):
            response = (
                connection.return_value.getresponse.return_value.__enter__.return_value
            )
            response.status = 302
            with self.assertRaisesRegex(ValueError, "重定向"):
                deps._read(registry, self.path, 2, time.monotonic() + 10)
            dns.assert_called_once()
            sock = sockets.return_value.__enter__.return_value
            sock.connect.assert_called_once_with(("1.1.1.1", 443))
            tls.return_value.wrap_socket.assert_called_once_with(
                sock, server_hostname=registry
            )
            connection.return_value.request.assert_called_once_with(
                "GET", self.path, headers={"User-Agent": "BugPilot-Dependencies"}
            )
            response.status = 200
            response.read1.return_value = b"123"
            with self.assertRaisesRegex(ValueError, "大小限制"):
                deps._read(registry, self.path, 2, time.monotonic() + 10)

    def test_retry_only_transport_disconnects_not_bad_certificates(self):
        with (
            patch(
                "socket.getaddrinfo",
                return_value=[
                    (None, None, None, None, (ip, 443)) for ip in ("1.1.1.1", "1.0.0.1")
                ],
            ),
            patch("ssl.SSLContext"),
            patch.object(deps, "_get", side_effect=[ssl.SSLEOFError(), b"ok"]) as get,
        ):
            args = ("registry.npmjs.org", self.path, 10, time.monotonic() + 5)
            self.assertEqual(deps._read(*args), b"ok")
            self.assertEqual(
                [str(call.args[2]) for call in get.call_args_list],
                ["1.1.1.1", "1.0.0.1"],
            )
            get.reset_mock()
            get.side_effect = ssl.SSLCertVerificationError()
            with self.assertRaises(ssl.SSLCertVerificationError):
                deps._read(*args)
            get.assert_called_once()
            get.reset_mock()
            get.side_effect = ConnectionResetError()
            with self.assertRaises(ConnectionResetError):
                deps._read(*args)
            self.assertEqual(get.call_count, 3)

    def test_reject_manifest_paths_urls_and_unpinned_requirements_before_download(self):
        with patch.object(deps, "_read") as download:
            for url in (
                "http://registry.npmjs.org",
                "https://registry.npmjs.org.example.invalid",
                "https://registry.npmjs.org@localhost",
                "https://registry.npmjs.org:8443",
                "https://registry.npmjs.org/..",
            ):
                self.lock(resolved=url + self.path)
                with self.subTest(url=url), self.assertRaises(ValueError):
                    self.fetch("package-lock.json")
            self.lock(integrity="")
            with self.assertRaises(ValueError):
                self.fetch("package-lock.json")
            self.lock()
            for path in (
                "../repo/package-lock.json",
                str(self.repo / "package-lock.json"),
            ):
                with self.assertRaises(ValueError):
                    self.fetch(path)
            req = self.repo / "requirements.txt"
            for raw in (
                "example>=1",
                "--index-url https://example.invalid",
                "-r other",
                "example @ file:///tmp/wheel",
            ):
                req.write_text(raw)
                with self.assertRaises(ValueError):
                    self.fetch("package-lock.json", req.name)
            req.unlink()
            req.symlink_to(self.repo / "package-lock.json")
            with self.assertRaises(ValueError):
                self.fetch(req.name)
            download.assert_not_called()

    def test_npm_integrity_required_before_caching(self):
        self.lock()
        with (
            patch.object(deps, "_read", return_value=b"bad"),
            self.assertRaisesRegex(ValueError, "完整性"),
        ):
            self.fetch("package-lock.json")
        self.assertFalse(list(self.base.rglob("*.tgz")))
        with patch.object(deps, "_read", return_value=b"valid"):
            self.assertEqual(self.fetch("package-lock.json")["npm"], 1)
        self.assertEqual(
            next((self.base / "tarballs").glob("*.tgz")).read_bytes(), b"valid"
        )

    def test_wheel_hash_pin_and_read_only_repository_scope(self):
        digest = hashlib.sha256(b"wheel").hexdigest()
        filename = "example-1.0.0-py3-none-any.whl"
        wheel = {
            "filename": filename,
            "packagetype": "bdist_wheel",
            "digests": {"sha256": digest},
            "url": "https://files.pythonhosted.org/packages/aa/bb/"
            + "c" * 60
            + "/"
            + filename,
        }
        metadata = json.dumps({"urls": [wheel]}).encode()
        req = self.repo / "requirements.txt"
        req.write_text("example==1.0.0 --hash=sha256:" + "0" * 64)
        with (
            patch.object(deps, "_read", return_value=metadata) as read,
            self.assertRaisesRegex(ValueError, "哈希"),
        ):
            self.fetch(req.name)
        read.assert_called_once()
        req.write_text("example==1.0.0 --hash=sha256:" + digest)
        with (
            patch.object(deps, "_read", side_effect=[metadata, b"other"]),
            self.assertRaisesRegex(ValueError, "完整性"),
        ):
            self.fetch(req.name)
        self.assertEqual(deps.mounts([self.repo]), [])
        with patch.object(deps, "_read", side_effect=[metadata, b"wheel"]):
            self.assertEqual(self.fetch(req.name)["wheels"], 1)
        args = deps.mounts([self.repo])
        self.assertEqual(args[0], "--ro-bind")
        self.assertEqual((Path(args[1]) / filename).read_bytes(), b"wheel")
        self.assertEqual(deps.mounts([self.base / "other"]), [])
