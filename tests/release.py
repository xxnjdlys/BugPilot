"""Smoke-test a locally built release in a disposable user directory."""

import argparse
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile

from PIL import Image


_RELEASE_SANDBOX_PROBE = """\
import os, sys, tempfile
from pathlib import Path
from bugpilot.previews import shared

child = '''
import os, time
r, w = os.pipe()
m = os.fork()
if m == 0:
    os.close(r)
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)
    g = os.fork()
    if g == 0:
        os.close(w)
        os._exit(0)
    os.setpgid(0, 0)
    os.waitid(os.P_PID, g, os.WEXITED | os.WNOWAIT)
    os.write(w, b"1")
    os.close(w)
    time.sleep(2)
    os._exit(0)
os.close(w)
os.read(r, 1)
os.close(r)
os._exit(0)
'''

profile = "(version 1)(allow default)"
with tempfile.TemporaryDirectory(prefix="bp-release-probe-") as tmp:
    probe_dir = Path(tmp).resolve()
    with shared.RunLog(probe_dir / "path_a.log") as log:
        rc, leader = shared.run_logged(
            [sys.executable, "-S", "-c", child],
            cwd=probe_dir,
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            profile=profile,
            log=log,
            timeout=5,
            cancel=lambda: False,
        )
    assert rc == 0, f"Path A sandbox probe exited {rc}"
    assert shared.session_members(leader) == [], "escaped session member survived"

    qr_out = probe_dir / "placeholder.png"
    placeholder_src = Path(shared.__file__).with_name("placeholder_qr.py").read_text(
        encoding="utf-8"
    )
    with shared.RunLog(probe_dir / "placeholder.log") as log:
        rc, _leader = shared.run_logged(
            [sys.executable, "-I", "-c", placeholder_src, str(qr_out)],
            cwd=probe_dir,
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            profile=profile,
            log=log,
            timeout=15,
            cancel=lambda: False,
        )
    assert rc == 0, f"placeholder QR sandbox probe exited {rc}"
    raw = shared.read_regular(qr_out, shared.QR_BYTES)
    png = shared.qr_png(raw)
    assert png.startswith(b"\\x89PNG\\r\\n\\x1a\\n"), "invalid placeholder QR PNG"
"""


def verify_sandbox_probe(release: Path, data: Path, env: dict, cwd: Path):
    precheck = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if precheck.returncode != 0:
        raise RuntimeError(
            "release verification requires working macOS /usr/bin/sandbox-exec"
        )
    probe_env = env | {
        "BUGPILOT_HOME": str(data),
        "PYTHONPATH": str(release / "src"),
        "PYTHONNOUSERSITE": "1",
    }
    result = subprocess.run(
        [release / ".venv/bin/python", "-P", "-c", _RELEASE_SANDBOX_PROBE],
        env=probe_env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"release sandbox probe failed (exit {result.returncode}): "
            f"{(result.stderr or result.stdout)[:300]}"
        )


def prepare_linux_dependencies(repo: Path, user: Path):
    # Only expose Node and npm from the selected runtime to the disposable user.
    prefix = user / ".n"
    (prefix / "bin").mkdir(parents=True)
    node = Path(shutil.which("node")).resolve()
    shutil.copy2(node, prefix / "bin/node")
    shutil.copytree(
        node.parent.parent / "lib/node_modules/npm",
        prefix / "lib/node_modules/npm",
        symlinks=True,
    )
    (prefix / "bin/npm").symlink_to("../lib/node_modules/npm/bin/npm-cli.js")
    package = {
        "name": "sandbox-fixture",
        "version": "1.0.0",
        "dependencies": {"is-number": "7.0.0"},
    }
    lock = {
        "lockfileVersion": 3,
        "packages": {
            "": package,
            "node_modules/is-number": {
                "version": "7.0.0",
                "resolved": "https://registry.npmjs.org/is-number/-/is-number-7.0.0.tgz",
                "integrity": "sha512-41Cifkg6e8TylSpdtTpeLVMqvSBEVzTttHvERD741+pnZ8ANv0004MRL43QKPDlK9cGvNp6NZWZUBlbGXYxxng==",
            },
        },
    }
    (repo / "package.json").write_text(json.dumps(package))
    (repo / "package-lock.json").write_text(json.dumps(lock))
    (repo / "requirements.txt").write_text(
        "idna==3.10 --hash=sha256:946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3\n"
    )


def verify(archive: Path, directory: Path, *, linux_prefetch=False):
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    assert archive.with_name(archive.name + ".sha256").read_text() == (
        f"{digest}  {archive.name}\n"
    )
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
            "web/dist/manifest.json",
            "web/dist/licenses/THIRD-PARTY.md",
            "web/dist/licenses/LICENSE-NotoSansSC.txt",
            "LICENSE",
            "requirements.lock",
            "src/bugpilot/worker.py",
        )
    )
    user = directory / "user"
    linux = sys.platform == "linux"
    data = user / (
        ".local/share/bugpilot" if linux else "Library/Application Support/BugPilot"
    )
    repo = directory / "sample"
    repo.mkdir()
    cli = user / ".local/bin/bugpilot"
    env = {
        "PATH": str(cli.parent) + os.pathsep + os.environ["PATH"],
        "HOME": str(user),
        "BUGPILOT_HOME": str(data),
        "LANG": "en_US.UTF-8",
        "PIP_CACHE_DIR": str(
            Path.home() / (".cache/pip" if linux else "Library/Caches/pip")
        ),
        **{
            k: os.environ[k]
            for k in ("PIP_NO_INDEX", "PIP_FIND_LINKS")
            if k in os.environ
        },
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
        python = data / "current/.venv/bin/python"
        run(python, "-I", "-m", "pip", "--disable-pip-version-check", "check")
        installed = json.loads(
            run(
                python,
                "-I",
                "-m",
                "pip",
                "--disable-pip-version-check",
                "list",
                "--format=json",
            )
        )

        def normal(name):
            return name.split("[", 1)[0].lower().replace("_", "-")

        pins = {}
        for filename in ("requirements.txt", "requirements.lock"):
            for line in (source / filename).read_text().splitlines():
                if line and not line.startswith("#"):
                    name, version = line.split("==")
                    pins[normal(name)] = version
        assert {
            normal(item["name"]): item["version"]
            for item in installed
            if item["name"] != "pip"
        } == pins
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
        if linux:
            run(
                python,
                "-I",
                "-c",
                "import sys;sys.path.insert(0,sys.argv[1]);from bugpilot.host import probe_host;assert probe_host().supported",
                data / "current/src",
            )
            print(action, "Bubblewrap probe passed", flush=True)
        else:
            verify_sandbox_probe(data / "current", data, env, directory)
            print(
                action, "sandbox-exec Path A & placeholder QR probe passed", flush=True
            )

    run("git", "init", "-qb", "main")
    (repo / "README.md").write_text("# Release smoke test\n")
    if linux_prefetch:
        prepare_linux_dependencies(repo, user)
        run("git", "add", "package.json", "package-lock.json", "requirements.txt")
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
    if linux:
        verified = json.loads(
            run(
                cli,
                "guide",
                "verify",
                "--project",
                created["id"],
                "--command",
                f"test -f README.md && test ! -e '{repo}/README.md' && test ! -e '{data}/bugpilot.sqlite3' && touch scratch",
                "--json",
            )
        )
        assert verified["ok"] and not (repo / "scratch").exists()
        if linux_prefetch:
            command = (
                'test "$npm_config_offline" = true && test "$PIP_NO_INDEX" = 1 && '
                "npm ci --offline --ignore-scripts --no-audit && "
                """node -e "require('assert')(require('is-number')(42))" && """
                'PYTHONPATH="$PIP_FIND_LINKS/idna-3.10-py3-none-any.whl" '
                """python3 -S -c "import idna; assert idna.__version__ == '3.10'" """
            )
            check = (
                cli,
                "guide",
                "verify",
                "--project",
                created["id"],
                "--command",
                command,
                "--json",
            )
            fetched = json.loads(
                run(
                    *check,
                    "--fetch-deps",
                    "package-lock.json",
                    "--fetch-deps",
                    "requirements.txt",
                )
            )
            assert fetched["ok"] and fetched["prefetched"] == {"npm": 1, "wheels": 1}
            cached = json.loads(run(*check))
            assert cached["ok"] and "prefetched" not in cached
            print("npm and PyPI prefetch + offline reuse OK", flush=True)
    run(cli, "pause")
    assert (
        before == (repo / ".git/config").read_bytes()
        and not run("git", "status", "--porcelain").strip()
    )
    status = run(cli, "status")
    assert "P0001" in status and "数据盘可用空间" in status
    assert "另行备份" in run(cli, "clean", "--dry-run")
    with Image.open(data / "qr/P0001.png") as qr:
        qr.verify()
    first = (data / "current").resolve()

    # The installed backend, not this checkout, must read the same records after upgrade.
    def api(code, script, *, home=data, release=data / "current"):
        api_env = env | {
            "BUGPILOT_HOME": str(home),
            "PYTHONPATH": str(release / "src"),
            "BUGPILOT_WEB": str(release / "web/dist"),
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
            [release / ".venv/bin/python", "-P", "-c", prelude + script],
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
    # The installer backs up SQLite. Keep the corresponding files separately.
    files = directory / "attachment-backup"
    shutil.copytree(data / "attachments", files)
    install("upgrade")
    assert (data / "current").resolve() != first and first.is_dir()
    current = (data / "current").resolve().name
    backup = data / "backups" / current / "bugpilot.sqlite3"
    manifest = json.loads((backup.parent / "manifest.json").read_text())
    assert manifest["previous"] == first.name and manifest["candidate"] == current
    assert not (data / ".upgrade.json").exists()
    assert backup.stat().st_mode & 0o777 == 0o600
    with backup.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == manifest["sha256"]
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as saved:
        assert saved.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert saved.execute("PRAGMA foreign_key_check").fetchall() == []
        assert (
            saved.execute(
                "SELECT value FROM settings WHERE key='db_release'"
            ).fetchone()[0]
            == first.name
        )
        assert saved.execute("SELECT count(*) FROM attachments").fetchone()[0] == 1
    verify_data = """assert client.get(path+"/1").json()["bug"]["description"] == "服务升级后仍应存在"
assert client.get(path+"/1").json()["events"][-1]["text"] == "验收"
assert client.get("/api/attachments/1").headers["content-type"] == "image/png"
assert not client.get("/api/projects/P0001").json()["enabled"]
"""
    api(secret, verify_data)
    # Open a separate copy with the exact pre-upgrade release, never the live database.
    restored = directory / "restored"
    restored.mkdir(mode=0o700)
    shutil.copy2(backup, restored / "bugpilot.sqlite3")
    shutil.copytree(files, restored / "attachments")
    api(secret, verify_data, home=restored, release=first)
    with closing(sqlite3.connect(restored / "bugpilot.sqlite3")) as copy:
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert copy.execute("PRAGMA foreign_key_check").fetchall() == []
        name = copy.execute("SELECT filename FROM attachments WHERE id=1").fetchone()[0]
        assert (restored / "attachments" / name).read_bytes() == (
            files / name
        ).read_bytes()
    with backup.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == manifest["sha256"]
    assert (data / "current").resolve().name == current
    assert before == (repo / ".git/config").read_bytes()
    assert not run("git", "status", "--porcelain").strip()
    print(
        "isolated restore passed with the original release and separately saved attachments"
    )
    with closing(sqlite3.connect(data / "bugpilot.sqlite3")) as conn:
        assert (
            conn.execute("PRAGMA user_version").fetchone()[0] == manifest["to_schema"]
        )
        assert (
            conn.execute(
                "SELECT value FROM settings WHERE key='db_release'"
            ).fetchone()[0]
            == current
        )
        assert (
            conn.execute(
                "SELECT value FROM settings WHERE key='db_min_version'"
            ).fetchone()[0]
            == manifest["minimum_version"]
        )
        assert conn.execute("SELECT id,enabled FROM projects").fetchall() == [
            ("P0001", 0)
        ]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # A second upgrade keeps exactly the new pre-upgrade backup and rollback data.
    install("upgrade")
    latest = (data / "current").resolve()
    folder = data / "backups" / latest.name
    assert list((data / "backups").iterdir()) == [folder]
    record = json.loads((folder / "manifest.json").read_bytes())
    assert record["previous"] == current and record["candidate"] == latest.name
    with (folder / "bugpilot.sqlite3").open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == record["sha256"]
    preview = run(
        sys.executable,
        "-I",
        source / "scripts/install.py",
        "rollback",
        "--no-services",
        "--dry-run",
        cwd=directory,
    )
    assert f"from {latest.name} to {current}" in preview
    api(secret, verify_data)
    print("second upgrade retained one verified snapshot and a usable rollback record")
    print(
        "preserved: project, admin login, pause flag, bug, image, comment; Git checkout and config unchanged"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument(
        "--linux-prefetch",
        action="store_true",
        help="download pinned npm and PyPI fixtures and verify offline reuse on Linux",
    )
    args = parser.parse_args()
    if args.linux_prefetch and sys.platform != "linux":
        parser.error("--linux-prefetch requires Linux")
    with tempfile.TemporaryDirectory(prefix="bd-release-") as temporary:
        verify(
            args.archive.resolve(),
            Path(temporary).resolve(),
            linux_prefetch=args.linux_prefetch,
        )
