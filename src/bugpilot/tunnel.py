import json
import os
import re
import subprocess
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from . import db, site

LABEL = "local.bugpilot.tunnel"


def _run(*argv: str, timeout: float = 3) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, capture_output=True, text=True, errors="replace", timeout=timeout
    )


def connector_pids(token: Path) -> set[int]:
    result = _run("/bin/ps", "-ww", "-U", str(os.getuid()), "-o", "pid=,ucomm=,args=")
    if result.returncode:
        raise RuntimeError("无法检查本机隧道进程")
    pids = set()
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=2)
        if len(fields) == 3 and fields[1] == "cloudflared":
            if fields[2].endswith(f" --token-file {token}"):
                pids.add(int(fields[0]))
    return pids


def connector_ready(pids: set[int]) -> bool:
    if not pids:
        return False
    result = _run(
        "/usr/sbin/lsof",
        "-nP",
        "-a",
        "-p",
        ",".join(map(str, sorted(pids))),
        "-i4TCP@127.0.0.1",
        "-sTCP:LISTEN",
        "-Fn",
    )
    for port in re.findall(r"^n127\.0\.0\.1:(\d+)$", result.stdout, re.MULTILINE):
        conn = HTTPConnection("127.0.0.1", int(port), timeout=0.5)
        try:
            conn.request("GET", "/ready")
            response = conn.getresponse()
            if response.status == 200:
                data = json.loads(response.read(1024))
                if isinstance(data, dict):
                    count = data.get("readyConnections")
                    if type(count) is int and count > 0:
                        return True
        except (OSError, HTTPException, ValueError):
            pass
        finally:
            conn.close()
    return False


def _reconnect(pids: set[int]) -> bool:
    wrapper = Path.home() / ".local/bin/bugpilot"
    installed = db.home() / "current/.install/bugpilot"
    if not wrapper.is_file() or not installed.is_file():
        return False
    if wrapper.read_bytes() != installed.read_bytes():
        return False
    domain = f"gui/{os.getuid()}"
    service = f"{domain}/{LABEL}"
    job = _run("/bin/launchctl", "print", service)
    argv = [str(wrapper), "site", "--connect"]
    if job.returncode == 0:
        # Only restart the job that invokes this installation's wrapper.
        program = re.search(r"^\s*program = ([^\n]+)", job.stdout, re.MULTILINE)
        args = re.search(
            r"^[ \t]*arguments = \{\n(.*?)^[ \t]*\}", job.stdout, re.M | re.S
        )
        pid = re.search(r"^\s*pid = (\d+)$", job.stdout, re.MULTILINE)
        if (
            not program
            or program[1] != argv[0]
            or not args
            or [line.strip() for line in args[1].splitlines()] != argv
            or pids - ({int(pid[1])} if pid else set())
        ):
            return False
        command = ("kickstart", "-kp", service)
    elif job.returncode in (3, 113) and not pids:
        command = ("submit", "-l", LABEL, "--", *argv)
    else:
        return False
    site.check_origin()
    # A loaded connector can take several seconds to shut down gracefully.
    return _run("/bin/launchctl", *command, timeout=12).returncode == 0


def ready(*, recover: bool = False) -> bool:
    token = db.home() / "site.token"
    site.require_private(token.lstat(), token)
    pids = connector_pids(token)
    if connector_ready(pids):
        return True
    if not recover or not _reconnect(pids):
        return False
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if connector_ready(connector_pids(token)):
            print("外网隧道已恢复连接。")
            return True
        time.sleep(0.5)
    return False
