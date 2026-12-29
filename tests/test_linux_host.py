import subprocess
import tempfile
import unittest
from pathlib import Path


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
