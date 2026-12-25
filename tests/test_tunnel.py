import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bugpilot import tunnel


class TunnelTest(unittest.TestCase):
    def setUp(self):
        home = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="bugpilot tunnel "))
        )
        self.root = home / "data"
        self.enterContext(patch.dict(os.environ, BUGPILOT_HOME=str(self.root)))
        self.enterContext(patch.object(Path, "home", return_value=home))
        self.token = self.root / "site.token"
        self.wrapper = home / ".local/bin/bugpilot"
        snapshot = self.root / "current/.install/bugpilot"
        for file in (self.wrapper, snapshot, self.token):
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch(mode=0o600)
        self.origin = self.enterContext(patch.object(tunnel.site, "check_origin"))
        self.domain = f"gui/{os.getuid()}"
        self.service = f"{self.domain}/{tunnel.LABEL}"
        self.argv = [str(self.wrapper), "site", "--connect"]
        self.job = (
            f"\tprogram = {self.wrapper}\n\targuments = {{\n"
            f"\t\t{'\n\t\t'.join(self.argv)}\n\t}}\n\tpid = 42\n"
        )

    def attempt(self, job, pids):
        with patch.object(
            tunnel, "_run", side_effect=[job, subprocess.CompletedProcess([], 0)]
        ) as run:
            return tunnel._reconnect(pids), run

    def test_running_process_is_not_enough_until_ready_reports_a_connection(self):
        listing = (
            f"41 zsh zsh -c cloudflared --token-file {self.token}\n"
            f"42 cloudflared /opt/homebrew/bin/cloudflared tunnel run --token-file {self.token}\n"
            "43 cloudflared cloudflared tunnel run --token-file /elsewhere/site.token\n"
        )
        with patch.object(
            tunnel, "_run", return_value=subprocess.CompletedProcess([], 0, listing)
        ):
            self.assertEqual(tunnel.connector_pids(self.token), {42})
        with (
            patch.object(
                tunnel,
                "_run",
                return_value=subprocess.CompletedProcess(
                    [], 0, "p42\nn127.0.0.1:20242\n"
                ),
            ) as run,
            patch.object(tunnel, "HTTPConnection") as http,
        ):
            response = http.return_value.getresponse.return_value
            response.status = 503
            self.assertFalse(tunnel.connector_ready({42}))
            response.status = 200
            response.read.return_value = b'{"readyConnections":0}'
            self.assertFalse(tunnel.connector_ready({42}))
            response.read.return_value = b'{"readyConnections":2}'
            self.assertTrue(tunnel.connector_ready({42}))
            http.assert_called_with("127.0.0.1", 20242, timeout=0.5)
            self.assertIn("42", run.call_args.args)

    def test_only_restarts_a_job_owned_by_this_installation(self):
        job = subprocess.CompletedProcess([], 0, self.job)
        result, run = self.attempt(job, {42})
        self.assertTrue(result)
        run.assert_called_with(
            "/bin/launchctl", "kickstart", "-kp", self.service, timeout=12
        )
        self.origin.assert_called_once_with()

        foreign = subprocess.CompletedProcess(
            [], 0, self.job.replace("--connect", "--apply")
        )
        for status, pids in ((foreign, {42}), (job, {43}), (job, {42, 43})):
            result, run = self.attempt(status, pids)
            self.assertFalse(result)
            run.assert_called_once_with("/bin/launchctl", "print", self.service)

    def test_can_submit_a_missing_job_without_touching_foreground_connectors(self):
        missing = subprocess.CompletedProcess([], 113, "")
        result, run = self.attempt(missing, set())
        self.assertTrue(result)
        run.assert_called_with(
            "/bin/launchctl", "submit", "-l", tunnel.LABEL, "--", *self.argv, timeout=12
        )
        result, run = self.attempt(missing, {42})
        self.assertFalse(result)
        run.assert_called_once_with("/bin/launchctl", "print", self.service)

    def test_refuses_to_use_a_wrapper_from_another_installation(self):
        self.wrapper.write_text("other installation")
        result, run = self.attempt(subprocess.CompletedProcess([], 113, ""), set())
        self.assertFalse(result)
        run.assert_not_called()
        self.origin.assert_not_called()

    def test_health_is_non_disruptive_and_recovery_requires_new_ready_check(self):
        self.enterContext(patch.object(tunnel, "connector_pids", return_value={42}))
        with (
            patch.object(
                tunnel, "connector_ready", side_effect=[True, False, False, True]
            ),
            patch.object(tunnel, "_reconnect", return_value=True) as reconnect,
        ):
            self.assertTrue(tunnel.ready(recover=True))
            self.assertFalse(tunnel.ready())
            reconnect.assert_not_called()
            self.assertTrue(tunnel.ready(recover=True))
            reconnect.assert_called_once_with({42})

    def test_recovery_wait_is_bounded_when_the_tunnel_stays_down(self):
        with (
            patch.object(tunnel, "connector_pids", return_value={42}),
            patch.object(tunnel, "connector_ready", return_value=False),
            patch.object(tunnel, "_reconnect", return_value=True),
            patch.object(tunnel.time, "monotonic", side_effect=[0, 1, 12]),
            patch.object(tunnel.time, "sleep") as sleep,
        ):
            self.assertFalse(tunnel.ready(recover=True))
            sleep.assert_called_once()
