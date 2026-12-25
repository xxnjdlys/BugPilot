"""Smoke-test a locally built release in a disposable macOS user directory."""

import argparse
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

from PIL import Image


def verify(archive: Path, directory: Path):
    unpack = directory / "unpacked"
    unpack.mkdir()
    with tarfile.open(archive) as package:
        package.extractall(unpack, filter="data")
    (source,) = unpack.iterdir()
    assert all(
        (source / p).is_file()
        for p in (
            "get-started.md",
            "docs/INSTALL.md",
            "web/dist/index.html",
            "src/bugpilot/worker.py",
        )
    )
    user = directory / "user"
    data = user / "Library/Application Support/BugPilot"
    repo = directory / "sample"
    repo.mkdir()
    cli = user / ".local/bin/bugpilot"
    env = {
        "PATH": str(cli.parent) + os.pathsep + os.environ["PATH"],
        "HOME": str(user),
        "BUGPILOT_HOME": str(data),
        "LANG": "en_US.UTF-8",
        "PIP_CACHE_DIR": str(Path.home() / "Library/Caches/pip"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "TMPDIR": str(directory),
    }

    def run(*argv, cwd=repo):
        result = subprocess.run(
            argv, env=env, cwd=cwd, capture_output=True, timeout=360, text=True
        )
        if result.returncode:
            raise RuntimeError(
                f"{Path(argv[0]).name} exited {result.returncode}: {result.stderr[:250]}"
            )
        return result.stdout

    def install(action):
        run(
            sys.executable,
            "-I",
            source / "scripts/install.py",
            action,
            "--no-services",
            cwd=directory,
        )
        print(action, run(cli, "--version").strip(), flush=True)
        for name in ("doctor", "inspect", "init"):
            text = run(cli, name, "--help")
            assert "--json" in text
            if name == "init":
                assert all(
                    option in text
                    for option in (
                        "--expect-registration",
                        "--allow-model-data",
                        "--allow-shared-repo",
                        "--branch",
                        "--auto-merge",
                        "--no-auto-merge",
                    )
                )

    run("git", "init", "-qb", "main")
    (repo / "README.md").write_text("# Release smoke test\n")
    run("git", "add", "README.md")
    run(
        "git",
        "-c",
        "user.name=Tester",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "Test fixture",
    )
    before = (repo / ".git/config").read_bytes()
    install("install")
    scan = json.loads(run(cli, "inspect", "--json"))
    assert not scan["registrations"] and not scan["git"]["blockers"]
    created = json.loads(
        run(
            cli,
            "init",
            "--allow-model-data",
            "--expect-registration",
            scan["registration_snapshot"],
            "--branch",
            "main",
            "--no-auto-merge",
            "--access",
            "lan",
            "--no-input",
            "--json",
        )
    )
    assert created["id"] == "P0001" and created["ok"]
    assert not created["auto_merge"] and created["access"] == "lan"
    assert (
        json.loads(run(cli, "inspect", "--json"))["registration"]["id"] == created["id"]
    )
    run(cli, "pause")
    assert (
        before == (repo / ".git/config").read_bytes()
        and not run("git", "status", "--porcelain").strip()
    )
    assert "P0001" in run(cli, "status")
    with Image.open(data / "qr/P0001.png") as qr:
        qr.verify()
    first = (data / "current").resolve()

    # The installed backend, not this checkout, must read the same records after upgrade.
    def api(code, script):
        api_env = env | {
            "PYTHONPATH": str(data / "current/src"),
            "BUGPILOT_WEB": str(data / "current/web/dist"),
        }
        prelude = """import sys, base64
from bugpilot.api import create_app
from fastapi.testclient import TestClient
client = TestClient(create_app(), base_url="http://localhost")
assert client.post("/api/login",json={"code":sys.stdin.readline().strip()}).status_code == 200
assert client.get("/").status_code == 200
path = "/api/projects/P0001/bugs"
"""
        subprocess.run(
            [data / "current/.venv/bin/python", "-P", "-c", prelude + script],
            input=code,
            env=api_env,
            cwd=directory,
            check=True,
            text=True,
            timeout=30,
        )

    secret = run(cli, "admin-code").strip() + "\n"
    with io.BytesIO() as image:
        import base64

        Image.new("RGB", (30, 20), "blue").save(image, "PNG")
        api(
            secret + base64.b64encode(image.getvalue()).decode(),
            """assert client.post(path,json={"description":"服务升级后仍应存在"}).json()["number"] == 1
assert client.post(path+"/1/attachments",files={"file":("sample.png",base64.b64decode(sys.stdin.read()))}).status_code == 200
assert client.post(path+"/1/comments",json={"text":"验收"}).status_code == 200
""",
        )
    install("upgrade")
    assert (data / "current").resolve() != first and first.is_dir()
    api(
        secret,
        """assert client.get(path+"/1").json()["bug"]["description"] == "服务升级后仍应存在"
assert client.get(path+"/1").json()["events"][-1]["text"] == "验收"
assert client.get("/api/attachments/1").headers["content-type"] == "image/png"
""",
    )
    with sqlite3.connect(data / "bugpilot.sqlite3") as conn:
        assert conn.execute("SELECT id,enabled FROM projects").fetchall() == [
            ("P0001", 0)
        ]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    print(
        "preserved: project, admin login, pause flag, bug, image, comment; Git checkout and config unchanged"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bd-release-") as temporary:
        verify(args.archive.resolve(), Path(temporary).resolve())
