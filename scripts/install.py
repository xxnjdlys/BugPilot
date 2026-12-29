#!/usr/bin/env python3.13
"""Install a BugPilot release for the current macOS user."""

import argparse
import fcntl
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import ipaddress
import json
import os
from pathlib import Path
import plistlib
import re
import runpy
import shlex
import shutil
import socket
import sqlite3
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager


SOURCE = Path(__file__).resolve().parents[1]
LABELS = tuple(
    f"local.bugpilot.{service}" for service in ("lan", "external", "scheduled", "caddy")
)
SERVICE_WRAPPERS = {
    "local.bugpilot.lan": "bugpilot-lan",
    "local.bugpilot.external": "bugpilot-external",
    "local.bugpilot.scheduled": "bugpilot-scheduler",
    "local.bugpilot.caddy": "bugpilot-caddy",
}
CADDY_CERT = Path("caddy/data/caddy/pki/authorities/local/root.crt")
# The live config stays in the data root: a rebind rewrites it without a new release.
CADDYFILE = Path("caddy/Caddyfile")
PAYLOAD = (
    "src/bugpilot",
    "web/dist",
    "requirements.txt",
    "get-started.md",
    "docs/AGENT-PLUGIN.md",
    "docs/INSTALL.md",
    "docs/REPAIR.md",
    "README.md",
    "LICENSE",
    "scripts/install.py",
    "scripts/package.py",
)
REQUIRED = (
    "src/bugpilot/__main__.py",
    "src/bugpilot/host.py",
    "src/bugpilot/mcp_server.py",
    "src/bugpilot/agent_connect.py",
    "src/bugpilot/plugin_assets/plugin.json",
    "src/bugpilot/plugin_assets/.claude-plugin/plugin.json",
    "src/bugpilot/plugin_assets/assets/logo.svg",
    "src/bugpilot/plugin_assets/skills/bugpilot/SKILL.md",
    "src/bugpilot/plugin_assets/skills/bugpilot-onboard/SKILL.md",
    "src/bugpilot/plugin_assets/bin/bugpilot_mcp_bridge.py",
    "src/bugpilot/plugin_assets/bin/install_plugin.py",
    "src/bugpilot/guides.py",
    "src/bugpilot/inspect_env.py",
    "src/bugpilot/cert.py",
    "src/bugpilot/domain.py",
    "src/bugpilot/previews/static.py",
    "src/bugpilot/previews/ios.py",
    "src/bugpilot/previews/install_page.py",
    "web/dist/index.html",
    "requirements.txt",
    "get-started.md",
    "README.md",
    "LICENSE",
    "docs/REPAIR.md",
    "docs/INSTALL.md",
    "docs/AGENT-PLUGIN.md",
    "scripts/install.py",
    "scripts/package.py",
    # The lock manifest of the WeChat code tool ships with every release.
    "src/bugpilot/previews/miniprogram-ci/package-lock.json",
)
# A WeChat preview step may keep running after its executor died; services never stop
# while one is still building, coding or refreshing.
WECHAT_STOP_SECONDS = 45
MARKER = b"BugPilot macOS user installation v1\n"
PRIVATE_LAN = tuple(
    map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
)
SYSTEM_PATH = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)
DEFAULT_LAN_PORT = 8443
DEFAULT_API_PORT = 18761
DEFAULT_EXTERNAL_PORT = 18762


def trusted_developer_dir(path: Path) -> bool:
    """Whether `path` may become the services' DEVELOPER_DIR.

    Only Apple's own toolchain locations qualify: anything under /Library/Developer, or
    the Contents directory of an Xcode bundle directly under /Applications. Path parts
    are compared one by one, so siblings that merely share a string prefix (for example
    /Applications/Xcode-fake or /Library/DeveloperTools) never pass.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return False
    if resolved.is_relative_to(Path("/Library/Developer")):
        return True
    return (
        len(resolved.parts) >= 4
        and resolved.parts[:2] == ("/", "Applications")
        and resolved.parts[2].startswith("Xcode")
        and resolved.parts[2].endswith(".app")
        and resolved.parts[3] == "Contents"
    )


class InstallError(Exception):
    pass


def validated_ports(lan_port, api_port, external_port):
    ports = (
        ("--lan-port", lan_port),
        ("--api-port", api_port),
        ("--external-port", external_port),
    )
    for flag, value in ports:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1024 <= value <= 65535
        ):
            raise InstallError(f"{flag} must be an integer between 1024 and 65535.")
    if len({lan_port, api_port, external_port}) != 3:
        raise InstallError(
            "--lan-port, --api-port and --external-port must be distinct."
        )
    return lan_port, api_port, external_port


def _env_port(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise InstallError(
            f"{name} must be an integer between 1024 and 65535."
        ) from exc


def command(args, *, env=None, cwd=None, timeout=30):
    try:
        return subprocess.run(
            args,
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallError(
            f"Could not run {Path(args[0]).name} ({type(exc).__name__})."
        ) from exc


def checked(args, message, *, env=None, cwd=None, timeout=30):
    result = command(args, env=env, cwd=cwd, timeout=timeout)
    if result.returncode != 0:
        raise InstallError(f"{message} (exit {result.returncode}).")
    return result.stdout


def validate_payload(root):
    for name in REQUIRED:
        if (root / name).resolve() != root.resolve() / name:
            raise InstallError(f"Symlinks are not permitted in releases: {name}")
        if not (root / name).is_file():
            raise InstallError(
                f"Release is missing {name}; build web/dist before packaging."
            )
    init = root / "src/bugpilot/__init__.py"
    scope = {}
    exec(init.read_text(), scope)
    version = scope.get("__version__", "")
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+", version
    ):
        raise InstallError(
            "src/bugpilot/__init__.py must define a numeric MAJOR.MINOR.PATCH __version__."
        )
    return version


def payload_files(root):
    """Allowlist the release files, refusing symlinks (including a symlinked source root entry)."""

    def visit(path):
        if path.is_symlink():
            raise InstallError(
                f"Symlinks are not permitted in releases: {path.relative_to(root)}"
            )
        if path.is_dir():
            for child in sorted(path.iterdir()):
                if child.name not in {
                    "__pycache__",
                    ".DS_Store",
                } and child.suffix not in {".pyc", ".pyo"}:
                    yield from visit(child)
        elif path.is_file():
            yield path.relative_to(root)
        else:
            raise InstallError(f"Not a regular release file: {path.relative_to(root)}")

    for name in PAYLOAD:
        path = root / name
        if any(
            (root / parent).is_symlink()
            for parent in Path(name).parents
            if parent != Path(".")
        ):
            raise InstallError(f"Symlinked parent directory in release: {name}")
        yield from visit(path)


def runtime_path(user, saved=None):
    # Load only the shipped stdlib-only module, before the release has a venv.
    host = runpy.run_path(str(SOURCE / "src/bugpilot/host.py"))
    paths = host["version_manager_bins"](user, include_host_bins=False)
    if node := host["service_node"](user):
        paths.insert(1, str(node.parent))
    source = os.environ.get("PATH", "") if saved is None else saved
    inherited = [p for p in source.split(os.pathsep) if Path(p).is_absolute()]
    return os.pathsep.join(dict.fromkeys([*map(str, paths), *inherited, *SYSTEM_PATH]))


def lan_ipv4(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        return None
    return str(address) if any(address in network for network in PRIVATE_LAN) else None


def address_assigned(ip):
    """Whether this Mac currently owns ``ip``; a binding whose address left fails to listen."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((ip, 0))
        except OSError:
            return False
    return True


def lan_endpoints(host, ip):
    if ip:
        if not lan_ipv4(ip):
            raise InstallError(
                "--lan-ip must be a private LAN IPv4 address (RFC 1918)."
            )
    else:
        route = command(["/sbin/route", "-n", "get", "default"]).stdout
        match = re.search(r"^\s*interface:\s+(en\d+)\s*$", route, re.MULTILINE)
        interfaces = ([match[1]] if match else []) + re.findall(
            r"\ben\d+\b", command(["/sbin/ifconfig", "-l"]).stdout
        )
        for interface in dict.fromkeys(interfaces):
            ip = lan_ipv4(
                command(["/usr/sbin/ipconfig", "getifaddr", interface]).stdout.strip()
            )
            if ip:
                break
    if not host:
        local = command(["/usr/sbin/scutil", "--get", "LocalHostName"]).stdout.strip()
        host = f"{local}.local" if local else (ip or "localhost")
    host = host.lower()
    if len(host) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
        for part in host.split(".")
    ):
        raise InstallError(
            "--lan-host must be a hostname or IP without a scheme or port."
        )
    if re.fullmatch(r"[\d.]+", host) and host not in (ip, "127.0.0.1"):
        raise InstallError(
            "For an IP-based URL, --lan-host must match the private --lan-ip (or use 127.0.0.1)."
        )
    return host, ip


def managed_domain_cert(root):
    """Read managed custom LAN domain `(hostname, fullchain_path, privkey_path)` if present.

    Pure stdlib check so `scripts/install.py` stays free of third-party imports.
    """
    folder = Path(root) / "certs" / "lan-domain"
    state_file = folder / "state.json"
    cert_file = folder / "fullchain.pem"
    key_file = folder / "privkey.pem"
    for candidate in (folder, state_file, cert_file, key_file):
        try:
            info = candidate.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode):
            return None
        if candidate is folder:
            if not stat.S_ISDIR(info.st_mode):
                return None
        elif not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return None
    try:
        data = json.loads(state_file.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    hostname = (
        str(data.get("hostname", "")).strip().lower() if isinstance(data, dict) else ""
    )
    if (
        not hostname
        or len(hostname) > 253
        or "." not in hostname
        or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
            for part in hostname.split(".")
        )
    ):
        return None
    wildcard = bool(data.get("wildcard", False)) if isinstance(data, dict) else False
    return hostname, cert_file.resolve(), key_file.resolve(), wildcard


def caddy_config(
    host,
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    domain_cert=None,
):
    binds = " ".join(dict.fromkeys(filter(None, ("127.0.0.1", ip))))
    header = (
        "{\n\tadmin off\n\tskip_install_trust\n\tauto_https disable_redirects\n"
        "\tservers {\n\t\tprotocols h1 h2\n\t}\n}\n"
    )
    blocks = []
    domain_host = None
    if domain_cert is not None:
        if len(domain_cert) == 4:
            domain_host, cert_path, key_path, wildcard = domain_cert
        else:
            domain_host, cert_path, key_path = domain_cert
            wildcard = False
        safe_cert = str(cert_path).replace('"', "")
        safe_key = str(key_path).replace('"', "")
        domain_sites = (
            f"https://{domain_host}:{lan_port}, https://*.{domain_host}:{lan_port}"
            if wildcard
            else f"https://{domain_host}:{lan_port}"
        )
        blocks.append(
            f"{domain_sites} {{\n\tbind {binds}\n"
            f'\ttls "{safe_cert}" "{safe_key}"\n'
            "\t@lan remote_ip private_ranges 127.0.0.0/8 ::1\n"
            f"\thandle @lan {{\n\t\treverse_proxy 127.0.0.1:{api_port}\n\t}}\n"
            "\thandle {\n\t\trespond 403\n\t}\n}\n"
        )
    addresses = [
        addr
        for addr in dict.fromkeys(filter(None, (host, ip, "127.0.0.1")))
        if addr != domain_host
    ]
    if addresses:
        sites = ", ".join(f"https://{address}:{lan_port}" for address in addresses)
        blocks.append(
            f"{sites} {{\n\tbind {binds}\n\ttls internal\n"
            "\t@lan remote_ip private_ranges 127.0.0.0/8 ::1\n"
            f"\thandle @lan {{\n\t\treverse_proxy 127.0.0.1:{api_port}\n\t}}\n"
            "\thandle {\n\t\trespond 403\n\t}\n}\n"
        )
    return header + "".join(blocks)


def wrapper_data(
    root,
    path,
    host,
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
):
    def export(name, value):
        return f"export {name}={shlex.quote(str(value))}\n"

    return (
        "#!/bin/sh\n# Managed by BugPilot's macOS installer.\nset -eu\numask 077\n"
        + export("BUGPILOT_HOME", root)
        + export("BUGPILOT_LAN_HOST", host)
        + export("BUGPILOT_LAN_IP", ip or "")
        + (
            export("BUGPILOT_LAN_PORT", lan_port)
            if lan_port != DEFAULT_LAN_PORT
            else ""
        )
        + (
            export("BUGPILOT_API_PORT", api_port)
            if api_port != DEFAULT_API_PORT
            else ""
        )
        + (
            export("BUGPILOT_EXTERNAL_PORT", external_port)
            if external_port != DEFAULT_EXTERNAL_PORT
            else ""
        )
        + export("PATH", path)
        + 'release=$(CDPATH= cd -- "$BUGPILOT_HOME/current" && pwd -P)\n'
        'export BUGPILOT_WEB="$release/web/dist" PYTHONPATH="$release/src" PYTHONNOUSERSITE=1\n'
        'exec "$release/.venv/bin/python" -P -m bugpilot "$@"\n'
    ).encode()


def caddy_environment(root, path):
    return {
        "PATH": path,
        "XDG_DATA_HOME": str(root / "caddy/data"),
        "XDG_CONFIG_HOME": str(root / "caddy/config"),
        "XDG_CACHE_HOME": str(root / "caddy/cache"),
    }


def service_wrapper_data(target):
    return (
        "#!/bin/sh\n# Managed by BugPilot's macOS installer.\n"
        f'exec {shlex.quote(str(target))} "$@"\n'
    ).encode()


def service_wrappers(wrapper, caddy):
    return {
        name: service_wrapper_data(caddy if label == LABELS[3] else wrapper)
        for label, name in SERVICE_WRAPPERS.items()
    }


def service_templates(
    root,
    wrapper,
    caddy,
    path,
    *,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
    saved_env=None,
):
    del wrapper, caddy  # LaunchAgents invoke per-service wrappers under root/bin/.
    bins = {label: root / "bin" / name for label, name in SERVICE_WRAPPERS.items()}
    lan_args = [bins[LABELS[0]], "serve", "--entry", "lan"]
    if api_port != DEFAULT_API_PORT:
        lan_args.extend(["--port", str(api_port)])
    external_args = [bins[LABELS[1]], "serve", "--entry", "external"]
    if external_port != DEFAULT_EXTERNAL_PORT:
        external_args.extend(["--port", str(external_port)])
    jobs = (
        lan_args,
        external_args,
        [bins[LABELS[2]], "run", "--scheduled"],
        [
            bins[LABELS[3]],
            "run",
            "--config",
            root / CADDYFILE,
            "--adapter",
            "caddyfile",
        ],
    )
    tool_source = os.environ if saved_env is None else saved_env
    for index, (label, args) in enumerate(zip(LABELS, jobs, strict=True)):
        log = str(root / "logs" / f"{label}.log")
        data = {
            "Label": label,
            "ProgramArguments": list(map(str, args)),
            "WorkingDirectory": str(root),
            "StandardOutPath": log,
            "StandardErrorPath": log,
            "ProcessType": "Background",
            "Umask": 0o077,
        }
        if index == 2:
            data["StartCalendarInterval"] = [{"Minute": minute} for minute in range(60)]
        else:
            data.update(RunAtLoad=True, KeepAlive=True, ThrottleInterval=5)
        if index == 3:
            data["EnvironmentVariables"] = caddy_environment(root, path)
        else:
            tool_env = {}
            for key in (
                "ANDROID_HOME",
                "ANDROID_SDK_ROOT",
                "JAVA_HOME",
                "FLUTTER_ROOT",
                "DEVELOPER_DIR",
            ):
                val = tool_source.get(key)
                if isinstance(val, str) and val and Path(val).expanduser().is_dir():
                    expanded = Path(val).expanduser()
                    if key == "DEVELOPER_DIR" and not trusted_developer_dir(expanded):
                        continue
                    tool_env[key] = str(expanded)
            for key, allowed in (
                (
                    "PUB_HOSTED_URL",
                    {"https://pub.dev", "https://pub.flutter-io.cn"},
                ),
                (
                    "FLUTTER_STORAGE_BASE_URL",
                    {
                        "https://storage.googleapis.com",
                        "https://storage.flutter-io.cn",
                    },
                ),
            ):
                raw_url = (tool_source.get(key) or "").strip().rstrip("/")
                if raw_url in allowed:
                    tool_env[key] = raw_url
            if tool_env:
                data["EnvironmentVariables"] = tool_env
        yield label, plistlib.dumps(data)


def present(path):
    return os.path.lexists(path)


def _wechat_connect(root, *, readonly):
    """Open the BugPilot database without importing BugPilot; None when it cannot tell."""
    database = root / "bugpilot.sqlite3"
    if not database.is_file():
        return None
    try:
        conn = sqlite3.connect(
            f"{database.resolve().as_uri()}?mode={'ro' if readonly else 'rw'}",
            uri=True,
            timeout=5,
        )
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    except sqlite3.Error:
        return None
    if "wechat_runs" not in tables:  # A database from before WeChat previews is idle.
        conn.close()
        return None
    return conn


def web_preview_busy(root):
    """Read-only: Web or static previews currently building/starting."""
    database = root / "bugpilot.sqlite3"
    if not database.is_file():
        return []
    try:
        conn = sqlite3.connect(
            f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=5
        )
    except sqlite3.Error:
        return []
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT id FROM runs WHERE stage='preview' AND result='starting'"
            )
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def wechat_busy(root):
    """Read-only: WeChat runs that are queued, building, uploading or refreshing."""
    conn = _wechat_connect(root, readonly=True)
    if conn is None:
        return []
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT r.id FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
                "WHERE r.result IN ('queued','building','uploading') OR w.qr_refreshing=1"
            )
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def stop_wechat(root):
    """Before services stop: mark unfinished WeChat tasks stopped and wait until the
    executor has ended its child; its janitor removes the directories on the next start."""
    conn = _wechat_connect(root, readonly=False)
    if conn is not None:
        try:
            with conn:
                conn.execute(
                    "UPDATE runs SET result='stopped', finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
                    "error='服务停止，本轮未完成' WHERE stage='wechat' "
                    "AND result IN ('queued','building','uploading')"
                )
                conn.execute(
                    "UPDATE wechat_runs SET qr_refreshing=0 WHERE qr_refreshing=1"
                )
        except sqlite3.Error:
            pass
        conn.close()
    lock = (
        Path(
            os.environ.get(
                "BUGPILOT_PREVIEWS", str(Path.home() / ".bugpilot" / "previews")
            )
        ).expanduser()
        / "wechat"
        / "lock"
    )
    deadline = time.monotonic() + WECHAT_STOP_SECONDS
    while _held(lock):
        if time.monotonic() > deadline:
            raise InstallError(
                "A WeChat preview task is still running; stop that preview in BugPilot "
                "and run this again."
            )
        time.sleep(0.5)


def android_busy(root):
    """Read-only: Android build runs that are queued or building."""
    conn = _wechat_connect(root, readonly=True)
    if conn is None:
        return []
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE b.platform='android' AND r.result IN ('queued','building','uploading')"
            )
        ]
    except sqlite3.Error:  # A database from before build previews is idle.
        return []
    finally:
        conn.close()


def ios_busy(root):
    """Read-only: iOS build runs that are queued or building."""
    conn = _wechat_connect(root, readonly=True)
    if conn is None:
        return []
    try:
        return [
            row[0]
            for row in conn.execute(
                "SELECT r.id FROM runs r JOIN build_runs b ON b.run_id=r.id "
                "WHERE b.platform='ios' AND r.result IN ('queued','building','uploading')"
            )
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def stop_android(root):
    """Before services stop: mark unfinished Android builds stopped and wait until the
    executor has ended its child; its janitor removes the directories on the next start."""
    conn = _wechat_connect(root, readonly=False)
    if conn is not None:
        try:
            with conn:
                conn.execute(
                    "UPDATE runs SET result='stopped', finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
                    "error='服务停止，本轮未完成' WHERE stage='build' "
                    "AND id IN (SELECT run_id FROM build_runs WHERE platform='android') "
                    "AND result IN ('queued','building','uploading')"
                )
        except sqlite3.Error:
            pass
        conn.close()
    lock = (
        Path(
            os.environ.get(
                "BUGPILOT_PREVIEWS", str(Path.home() / ".bugpilot" / "previews")
            )
        ).expanduser()
        / "android"
        / "lock"
    )
    deadline = time.monotonic() + WECHAT_STOP_SECONDS
    while _held(lock):
        if time.monotonic() > deadline:
            raise InstallError(
                "An Android build task is still running; stop that build in BugPilot "
                "and run this again."
            )
        time.sleep(0.5)


def stop_ios(root):
    """Before services stop: mark unfinished iOS builds stopped and wait until the
    executor has ended its child; its janitor removes the directories on the next start."""
    conn = _wechat_connect(root, readonly=False)
    if conn is not None:
        try:
            with conn:
                conn.execute(
                    "UPDATE runs SET result='stopped', finished_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
                    "error='服务停止，本轮未完成' WHERE stage='build' "
                    "AND id IN (SELECT run_id FROM build_runs WHERE platform='ios') "
                    "AND result IN ('queued','building','uploading')"
                )
        except sqlite3.Error:
            pass
        conn.close()
    lock = (
        Path(
            os.environ.get(
                "BUGPILOT_PREVIEWS", str(Path.home() / ".bugpilot" / "previews")
            )
        ).expanduser()
        / "ios"
        / "lock"
    )
    deadline = time.monotonic() + WECHAT_STOP_SECONDS
    while _held(lock):
        if time.monotonic() > deadline:
            raise InstallError(
                "An iOS build task is still running; stop that build in BugPilot "
                "and run this again."
            )
        time.sleep(0.5)


def _held(lock):
    if not lock.is_file():
        return False
    try:
        with lock.open("r") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(stream, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def regular_bytes(path):
    if path.is_symlink() or not path.is_file():
        raise InstallError(f"Refusing to use a non-regular file: {path}")
    return path.read_bytes()


def private_dir(path):
    if path.is_symlink():
        raise InstallError(f"Refusing to use a symlinked managed directory: {path}")
    path.mkdir(mode=0o700, exist_ok=True)
    if path.stat().st_uid != os.getuid():
        raise InstallError(
            f"Managed directory is not owned by the current user: {path}"
        )


def atomic_write(path, content, mode=0o600):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".bugpilot-", delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def atomic_link(path, target):
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".bugpilot-") as directory:
        temporary = Path(directory) / "link"
        temporary.symlink_to(target)
        temporary.replace(path)


@contextmanager
def installation_lock(root):
    if root.is_symlink():
        raise InstallError(f"Refusing a symlink as BUGPILOT_HOME: {root}")
    if present(root):
        if (
            not root.is_dir()
            or root.stat().st_uid != os.getuid()
            or stat.S_IMODE(root.stat().st_mode) & 0o077
        ):
            raise InstallError(
                f"BUGPILOT_HOME must be a private (0700) directory owned by this user: {root}"
            )
    else:
        root.mkdir(mode=0o700, parents=True)
    lock = root / ".install.lock"
    marker = root / ".installed-by-bugpilot"
    if not present(marker) and any(p != lock for p in root.iterdir()):
        raise InstallError(
            f"Refusing to claim a nonempty directory not created by this installer: {root}"
        )
    with os.fdopen(
        os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600),
        "r+",
    ) as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise InstallError(f"Refusing to use a non-regular lock file: {lock}")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise InstallError(
                "Another BugPilot installation operation is in progress."
            ) from exc
        if not present(marker):
            atomic_write(marker, MARKER)
        elif regular_bytes(marker) != MARKER:
            raise InstallError(f"Invalid BugPilot ownership marker: {marker}")
        yield


@contextmanager
def idle_worker(root):
    """Exclude scheduled, manual and merge workers through activation and rollback."""
    with ExitStack() as stack:
        for name, message in (
            ("worker.lock", "Worker 正在运行（worker.lock），请等待修复结束后再升级。"),
            ("merge.lock", "合入任务正在运行（merge.lock），请等待合入结束后再升级。"),
        ):
            lock = stack.enter_context(
                os.fdopen(
                    os.open(
                        root / name,
                        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                        0o600,
                    ),
                    "r+",
                )
            )
            if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
                raise InstallError(f"Refusing a non-regular {name}")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise InstallError(message) from exc
        yield


def check_preview_jobs(root):
    for name, check in (
        ("Web/static preview", web_preview_busy),
        ("WeChat preview", wechat_busy),
        ("Android build", android_busy),
        ("iOS build", ios_busy),
    ):
        if busy := check(root):
            raise InstallError(
                f"{name} tasks are running (runs {', '.join(map(str, busy))}); wait until they finish before upgrading."
            )


def current_release(root):
    link = root / "current"
    if not present(link):
        return None
    if not link.is_symlink():
        raise InstallError(
            f"Refusing to replace start-up path not managed by BugPilot: {link}"
        )
    target = link.readlink()
    if (
        len(target.parts) != 2
        or target.parts[0] != "versions"
        or not re.fullmatch(r"[\w.-]+", target.name)
        or target.name in (".", "..")
    ):
        raise InstallError(f"Unexpected current-release link: {link}")
    release = root / target
    metadata = release / ".install"
    if (
        (root / "versions").is_symlink()
        or release.is_symlink()
        or metadata.is_symlink()
        or not metadata.is_dir()
    ):
        raise InstallError(f"Cannot verify the current BugPilot release: {link}")
    return release


def owned_files(previous, targets):
    snapshots = {}
    for key, path in targets.items():
        if not present(path):
            continue
        template = previous / ".install" / key if previous else None
        if (
            not template
            or not template.is_file()
            or regular_bytes(path) != regular_bytes(template)
        ):
            raise InstallError(
                f"Refusing to replace a foreign or manually modified file: {path}"
            )
        snapshots[key] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    return snapshots


def exported(previous, name):
    """A value the installed wrapper exports, or None without a usable copy."""
    if not previous:
        return None
    try:
        lines = regular_bytes(previous / ".install/bugpilot").decode().splitlines()
        (line,) = [line for line in lines if line.startswith(f"export {name}=")]
        return shlex.split(line.removeprefix(f"export {name}="))[0]
    except (InstallError, ValueError, IndexError):
        return None


def saved_path(previous):
    """PATH exported by the installed wrapper, or None without a usable copy."""
    return exported(previous, "PATH")


def saved_tool_env(previous):
    """Keep the installed toolchain, including an empty environment, across upgrades."""
    if not previous:
        return None
    try:
        raw = regular_bytes(previous / ".install" / LABELS[0])
        data = plistlib.loads(raw)
        env = data.get("EnvironmentVariables")
        return env if isinstance(env, dict) else {}
    except (InstallError, plistlib.InvalidFileException, ValueError, OSError):
        return {}


class LaunchAgents:
    def __init__(self, targets):
        self.targets = targets
        self.domain = f"gui/{os.getuid()}"
        checked(
            ["/bin/launchctl", "print", self.domain],
            "Log into the macOS desktop before managing BugPilot LaunchAgents",
        )

    def loaded(self, snapshots):
        found = []
        for label, path in self.targets.items():
            result = command(["/bin/launchctl", "print", f"{self.domain}/{label}"])
            if result.returncode == 0:
                match = re.search(r"^\s*path = (.+)$", result.stdout, re.MULTILINE)
                if (
                    label not in snapshots
                    or not match
                    or Path(match[1].strip()).resolve() != path.resolve()
                ):
                    raise InstallError(
                        f"Refusing to stop a service not owned by this BugPilot installation: {label}"
                    )
                found.append(label)
            elif result.returncode not in (3, 113):
                raise InstallError(
                    f"Could not check LaunchAgent {label} (exit {result.returncode})."
                )
        return found

    def stop(self, label):
        # bootout normally returns before the label is available for bootstrap.
        # Waiting here also protects the rollback path from launchd error 5.
        checked(
            ["/bin/launchctl", "bootout", "--wait", f"{self.domain}/{label}"],
            f"Could not stop {label}",
            timeout=30,
        )

    def start(self, label):
        checked(
            ["/bin/launchctl", "bootstrap", self.domain, self.targets[label]],
            f"Could not load {label}",
        )


def service_addresses(
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
):
    addresses = {
        LABELS[0]: [("127.0.0.1", api_port)],
        LABELS[1]: [("127.0.0.1", external_port)],
        LABELS[3]: [("127.0.0.1", lan_port)],
    }
    if ip:
        addresses[LABELS[3]].append((ip, lan_port))
    return addresses


def check_free_ports(
    ip,
    loaded,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
):
    groups = (
        service_addresses(ip)
        if (lan_port, api_port, external_port)
        == (DEFAULT_LAN_PORT, DEFAULT_API_PORT, DEFAULT_EXTERNAL_PORT)
        else service_addresses(
            ip,
            lan_port=lan_port,
            api_port=api_port,
            external_port=external_port,
        )
    )
    for label, addresses in groups.items():
        if label in loaded:
            continue
        for host, port in addresses:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.bind((host, port))
            except OSError as exc:
                raise InstallError(
                    f"BugPilot address {host}:{port} is unavailable; no other service was stopped."
                ) from exc


def wait_for_services(
    cert,
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
):
    groups = (
        service_addresses(ip)
        if (lan_port, api_port, external_port)
        == (DEFAULT_LAN_PORT, DEFAULT_API_PORT, DEFAULT_EXTERNAL_PORT)
        else service_addresses(
            ip,
            lan_port=lan_port,
            api_port=api_port,
            external_port=external_port,
        )
    )
    addresses = [address for group in groups.values() for address in group]
    deadline = time.monotonic() + 20
    while addresses and time.monotonic() < deadline:
        for host, port in addresses[:]:
            connection = None
            try:
                if port == lan_port:
                    context = ssl.create_default_context(cafile=str(cert))
                    connection = HTTPSConnection(
                        host, port, timeout=0.5, context=context
                    )
                else:
                    connection = HTTPConnection(host, port, timeout=0.5)
                connection.request("GET", "/healthz")
                response = connection.getresponse()
                if port == external_port:
                    healthy = (
                        response.status == 403
                    )  # Reject access without an authenticated JWT.
                else:
                    healthy = (
                        response.status == 200
                        and json.loads(response.read(1024)).get("service") == "bugpilot"
                    )
                if healthy:
                    addresses.remove((host, port))
            except (OSError, HTTPException, ValueError, AttributeError):
                pass
            finally:
                if connection:
                    connection.close()
        if addresses:
            time.sleep(0.25)
    if addresses:
        raise InstallError(
            f"BugPilot health checks failed at {', '.join(f'{host}:{port}' for host, port in addresses)}; inspect its logs."
        )


def start_services(agents, loaded, cert, ip, *, restart, **ports):
    check_free_ports(ip, loaded, **ports)
    serving = service_addresses(ip, **ports)
    stopped, started = [], []
    try:
        if restart:
            # Leave an already loaded scheduler alone: bootout could interrupt a repair.
            for label in reversed(loaded):
                if label in serving:
                    agents.stop(label)
                    stopped.append(label)
        for label in LABELS:
            if label not in loaded or label in stopped:
                agents.start(label)
                started.append(label)
        wait_for_services(cert, ip, **ports)
    except (Exception, KeyboardInterrupt):
        failed = []
        for label in reversed(started):
            if label not in loaded:
                try:
                    agents.stop(label)
                except (Exception, KeyboardInterrupt):
                    failed.append(label)
        for label in reversed(stopped):
            if label not in started:
                try:
                    agents.start(label)
                except (Exception, KeyboardInterrupt):
                    failed.append(label)
        if failed:
            print(
                f"Automatic service recovery incomplete ({', '.join(failed)}); inspect BugPilot's logs.",
                file=sys.stderr,
            )
        raise


def check_cli(python, release, root):
    env = {
        **os.environ,
        "BUGPILOT_HOME": str(root),
        "BUGPILOT_WEB": str(release / "web/dist"),
        "PYTHONPATH": str(release / "src"),
        "PYTHONNOUSERSITE": "1",
    }
    for command, options in (
        ("doctor", ("--json",)),
        ("inspect", ("--json",)),
        ("guide", ()),
        ("cert", ("--json",)),
        ("domain", ("--json",)),
        ("static-preview", ()),
        (
            "init",
            (
                "--json",
                "--branch",
                "--auto-merge",
                "--no-auto-merge",
                "--allow-model-data",
                "--allow-shared-repo",
                "--expect-registration",
            ),
        ),
    ):
        help_text = checked(
            [python, "-P", "-m", "bugpilot", command, "--help"],
            f"Cannot verify bugpilot {command}",
            env=env,
            cwd=release,
        )
        missing = set(options) - set(re.findall(r"--[a-z-]+", help_text))
        if missing:
            raise InstallError(
                f"bugpilot {command} lacks required options: {', '.join(sorted(missing))}"
            )
        if command == "init" and "[path]" not in help_text:
            raise InstallError("bugpilot init lacks the optional [path] argument")


def stage(
    root,
    version,
    wrapper,
    templates,
    caddy,
    environment,
    host,
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
):
    release = Path(tempfile.mkdtemp(dir=root / "versions", prefix=f"{version}-"))
    try:
        for relative in payload_files(SOURCE):
            target = release / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / relative, target)
        (release / ".install").mkdir()
        (release / ".install/bugpilot").write_bytes(wrapper)
        for label, content in templates.items():
            (release / ".install" / label).write_bytes(content)
        (release / "Caddyfile").write_text(
            caddy_config(
                host,
                ip,
                lan_port=lan_port,
                api_port=api_port,
                domain_cert=managed_domain_cert(root),
            )
        )
        checked(
            [sys.executable, "-m", "venv", release / ".venv"],
            "Could not create the Python 3.13 virtual environment",
            timeout=120,
        )
        python = release / ".venv/bin/python"
        checked(
            [
                python,
                "-m",
                "pip",
                "--disable-pip-version-check",
                "install",
                "-r",
                release / "requirements.txt",
            ],
            "Dependency installation failed; check the release requirements and your package index access",
            timeout=600,
        )
        check_cli(python, release, root)
        checked(
            [
                caddy,
                "validate",
                "--config",
                release / "Caddyfile",
                "--adapter",
                "caddyfile",
            ],
            "BugPilot Caddy config validation failed",
            env={**os.environ, **environment},
        )
        return release
    except (Exception, KeyboardInterrupt):
        shutil.rmtree(release)
        raise


def rebind(
    root,
    previous,
    wrapper,
    path,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
):
    """Move a LAN binding whose address left this Mac onto its current private IPv4.

    Returns the new address, or None while the binding is still valid, the install is
    loopback-only or the Mac has no private IPv4 yet; the next start simply retries.
    """
    host = exported(previous, "BUGPILOT_LAN_HOST")
    old = exported(previous, "BUGPILOT_LAN_IP")
    if not old or address_assigned(old):
        return None
    _, new = lan_endpoints(None if host == old else host, None)
    if not new:
        return None
    if not (caddy := shutil.which("caddy", path=path)):
        raise InstallError(
            "Caddy is missing. Install a compatible Caddy yourself and put it on PATH."
        )
    private_dir(root / "caddy")
    live = root / CADDYFILE
    candidate = root / "caddy/.Caddyfile.rebind"
    # Validate before the live file changes: launchd relaunches Caddy every few seconds.
    atomic_write(
        candidate,
        caddy_config(
            host,
            new,
            lan_port=lan_port,
            api_port=api_port,
            domain_cert=managed_domain_cert(root),
        ).encode(),
    )
    try:
        checked(
            [caddy, "validate", "--config", candidate, "--adapter", "caddyfile"],
            "BugPilot Caddy config validation failed",
            env={**os.environ, **caddy_environment(root, path)},
        )
        candidate.replace(live)
    finally:
        candidate.unlink(missing_ok=True)
    content = wrapper_data(
        root,
        path,
        host,
        new,
        lan_port=lan_port,
        api_port=api_port,
        external_port=external_port,
    )
    # The release's own copy keeps the installed wrapper "owned" on the next start.
    atomic_write(previous / ".install/bugpilot", content)
    atomic_write(wrapper, content, 0o700)
    return new


def sync_caddy_config(
    root, release, path, *, lan_port=DEFAULT_LAN_PORT, api_port=DEFAULT_API_PORT
):
    """Regenerate live Caddyfile from current binding & managed domain cert when restarting."""
    if not (caddy := shutil.which("caddy", path=path)):
        return
    host = exported(release, "BUGPILOT_LAN_HOST")
    ip = exported(release, "BUGPILOT_LAN_IP")
    private_dir(root / "caddy")
    live = root / CADDYFILE
    candidate = root / "caddy/.Caddyfile.sync"
    desired = caddy_config(
        host,
        ip,
        lan_port=lan_port,
        api_port=api_port,
        domain_cert=managed_domain_cert(root),
    ).encode()
    if live.is_file() and not live.is_symlink() and live.read_bytes() == desired:
        return
    atomic_write(candidate, desired)
    try:
        checked(
            [caddy, "validate", "--config", candidate, "--adapter", "caddyfile"],
            "BugPilot Caddy config validation failed",
            env={**os.environ, **caddy_environment(root, path)},
        )
        candidate.replace(live)
    finally:
        candidate.unlink(missing_ok=True)


def sync_domain_dns(root, wrapper, new_ip, *, quiet=True):
    """Best-effort: notify configured custom LAN domain provider when private IP moves or restarts."""
    if not (Path(root) / "domain.toml").is_file():
        return False
    cmd = [wrapper, "domain", "sync-dns", "--ip", new_ip]
    if quiet:
        cmd.append("--quiet")
    try:
        out = checked(
            cmd,
            "Could not sync custom LAN domain DNS",
            timeout=30,
        )
        if not quiet and out and out.strip():
            print(out.strip())
        return True
    except InstallError as exc:
        print(f"{exc} Run `bugpilot domain sync-dns` later.", file=sys.stderr)
        return False


# Mirrors `src/bugpilot/preview.py::_BIND_LAN_IP_RE` (kept stdlib-only here).
_PREVIEW_BIND_IP_RE = re.compile(
    r"^\s*bind\s+127\.0\.0\.1\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\b",
    re.MULTILINE,
)


def _preview_base(user):
    raw = os.environ.get("BUGPILOT_PREVIEWS") or str(user / ".bugpilot" / "previews")
    return Path(raw).expanduser()


def _preview_root(user):
    return _preview_base(user) / "active"


def _read_preview_control_bytes(user, filename):
    base = _preview_base(user)
    active = base / "active"
    control = active / "control"
    target = control / filename
    for directory in (base, active, control):
        try:
            info = directory.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
    try:
        info = target.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _active_preview_state(user):
    raw = _read_preview_control_bytes(user, "state.json")
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(value, dict):
        return None
    if value.get("status") not in {"starting", "ready"}:
        return None
    return value


def _active_preview_lan_ip(user, active):
    raw = str(active.get("lan_ip") or "").strip()
    if raw:
        return raw
    raw_caddy = _read_preview_control_bytes(user, "Caddyfile")
    if raw_caddy is None:
        return ""
    text = raw_caddy.decode("utf-8", errors="replace")
    match = _PREVIEW_BIND_IP_RE.search(text)
    return match.group(1) if match else ""


def _preview_needs_rebind(user, expected_ip):
    if not expected_ip:
        return False
    active = _active_preview_state(user)
    if not active or str(active.get("access") or "") == "loopback":
        return False
    bound = _active_preview_lan_ip(user, active)
    return bool(bound and bound != expected_ip)


def stop_preview(root, release, user):
    """Best-effort: stop an active isolated/static web preview using the managed release."""
    if _active_preview_state(user) is None or release is None:
        return
    venv = release / ".venv"
    bindir = venv / "bin"
    cfg = venv / "pyvenv.cfg"
    python = bindir / "python"
    if (
        venv.is_symlink()
        or not venv.is_dir()
        or bindir.is_symlink()
        or not bindir.is_dir()
        or cfg.is_symlink()
        or not cfg.is_file()
        or not python.is_file()
        or not os.access(python, os.X_OK)
    ):
        return
    env = {
        **os.environ,
        "BUGPILOT_HOME": str(root),
        "BUGPILOT_WEB": str(release / "web/dist"),
        "PYTHONPATH": str(release / "src"),
        "PYTHONNOUSERSITE": "1",
    }
    try:
        checked(
            [python, "-P", "-m", "bugpilot", "preview-stop"],
            "Could not stop active web preview",
            env=env,
            timeout=30,
        )
    except InstallError as exc:
        print(f"{exc}", file=sys.stderr)


def rebind_preview(user, wrapper, new_ip=""):
    """Best-effort: rebind an active LAN web/static preview whose binding went stale."""
    active = _active_preview_state(user)
    if active is None or str(active.get("access") or "") == "loopback":
        return
    cmd = [wrapper, "preview-rebind"]
    if new_ip:
        cmd.extend(["--ip", new_ip])
    try:
        checked(
            cmd,
            "Could not rebind active web preview",
            timeout=30,
        )
    except InstallError as exc:
        print(f"{exc}", file=sys.stderr)


def refresh_qr(wrapper):
    """Project QR codes embed the LAN link; the installed CLI redraws them."""
    try:
        checked(
            [wrapper, "refresh-qr"], "Could not refresh project QR codes", timeout=120
        )
    except InstallError as exc:
        print(f"{exc} Run bugpilot init in each project.", file=sys.stderr)


def activate(
    root,
    previous,
    release,
    contents,
    targets,
    snapshots,
    agents,
    loaded,
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
):
    stopped = []
    started = []
    changed = []
    switched = configured = False
    live = root / CADDYFILE
    # Read before anything changes: an incomplete release must not reach the switch.
    config = regular_bytes(release / "Caddyfile")
    before = regular_bytes(live) if present(live) else None
    try:
        for label in loaded:
            agents.stop(label)
            stopped.append(label)
        for key, content in contents.items():
            mode = (
                0o700
                if key == "bugpilot" or key in SERVICE_WRAPPERS.values()
                else 0o600
            )
            atomic_write(targets[key], content, mode)
            changed.append(key)
        atomic_link(root / "current", release.relative_to(root))
        switched = True
        atomic_write(live, config)
        configured = True
        if agents:
            for label in LABELS:
                agents.start(label)
                started.append(label)
            wait_for_services(
                root / CADDY_CERT,
                ip,
                lan_port=lan_port,
                api_port=api_port,
                external_port=external_port,
            )
    except (Exception, KeyboardInterrupt):
        errors = []

        def recover(operation, *args, **kwargs):
            try:
                operation(*args, **kwargs)
            except (Exception, KeyboardInterrupt):
                errors.append(operation.__name__)

        for label in reversed(started):
            recover(agents.stop, label)
        if switched and previous:
            recover(atomic_link, root / "current", previous.relative_to(root))
        if switched and not previous:
            recover((root / "current").unlink)
        if configured:
            if before is None:
                recover(live.unlink, missing_ok=True)
            else:
                recover(atomic_write, live, before)
        for key in reversed(changed):
            if key in snapshots:
                recover(atomic_write, targets[key], *snapshots[key])
            else:
                recover(targets[key].unlink, missing_ok=True)
        for label in stopped:
            recover(agents.start, label)
        if errors:
            print(
                f"Automatic recovery incomplete ({', '.join(errors)}); inspect BugPilot's current link, services and logs.",
                file=sys.stderr,
            )
        else:
            shutil.rmtree(release)
            print(
                "Activation failed; previous installation and services restored where present.",
                file=sys.stderr,
            )
        raise
    refresh_qr(targets["bugpilot"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "install",
            "upgrade",
            "start",
            "restart",
            "rebind",
            "stop",
            "uninstall-services",
        ),
        nargs="?",
        default="install",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show planned paths without creating files or running launchctl",
    )
    parser.add_argument(
        "--no-services",
        action="store_true",
        help="install the CLI without registering LaunchAgents (isolated testing)",
    )
    parser.add_argument(
        "--refresh-path",
        action="store_true",
        help="collect PATH from the current terminal instead of the installed wrapper's",
    )
    parser.add_argument(
        "--lan-host",
        default=os.environ.get("BUGPILOT_LAN_HOST"),
        help="LAN hostname, default <LocalHostName>.local",
    )
    parser.add_argument(
        "--lan-ip", help="override auto-detected private LAN IPv4 address"
    )
    parser.add_argument(
        "--lan-port",
        type=int,
        default=None,
        help=f"Caddy LAN HTTPS port (default {DEFAULT_LAN_PORT} or BUGPILOT_LAN_PORT)",
    )
    parser.add_argument(
        "--api-port",
        type=int,
        default=None,
        help=f"loopback LAN HTTP port (default {DEFAULT_API_PORT} or BUGPILOT_API_PORT)",
    )
    parser.add_argument(
        "--external-port",
        type=int,
        default=None,
        help=f"loopback external HTTP port (default {DEFAULT_EXTERNAL_PORT} or BUGPILOT_EXTERNAL_PORT)",
    )
    args = parser.parse_args(argv)
    if sys.platform != "darwin" or os.getuid() == 0:
        raise InstallError(
            "请以普通登录用户在 macOS 桌面会话中运行安装器（不要使用 sudo / root；"
            "Run as the logged-in macOS user, no sudo）。"
        )
    if sys.version_info[:2] != (3, 13):
        raise InstallError(
            f"当前 Python 版本为 {sys.version_info[0]}.{sys.version_info[1]}，"
            "安装器需要 Python 3.13（可用 `brew install python@3.13`、`pyenv install 3.13.13` "
            "或 `uv python install 3.13` 准备后运行 `python3.13 scripts/install.py`；"
            "requires Python 3.13）。"
        )
    user = Path.home()
    root = Path(
        os.environ.get(
            "BUGPILOT_HOME", str(user / "Library/Application Support/BugPilot")
        )
    ).expanduser()
    if not root.is_absolute() or root == Path(root.anchor):
        raise InstallError("BUGPILOT_HOME must be an absolute, dedicated directory.")
    root = root.parent.resolve() / root.name
    previous = current_release(root) if args.action in ("install", "upgrade") else None

    def resolve_ports(source_release):
        def port(name, explicit, default):
            if explicit is not None:
                return explicit
            prior = exported(source_release, name)
            return _env_port(
                name, int(prior) if prior and prior.isdecimal() else default
            )

        return validated_ports(
            port("BUGPILOT_LAN_PORT", args.lan_port, DEFAULT_LAN_PORT),
            port("BUGPILOT_API_PORT", args.api_port, DEFAULT_API_PORT),
            port("BUGPILOT_EXTERNAL_PORT", args.external_port, DEFAULT_EXTERNAL_PORT),
        )

    lan_port, api_port, external_port = resolve_ports(previous)
    wrapper = user / ".local/bin/bugpilot"
    service_bins = {name: root / "bin" / name for name in SERVICE_WRAPPERS.values()}
    plists = {label: user / f"Library/LaunchAgents/{label}.plist" for label in LABELS}
    targets = {"bugpilot": wrapper, **service_bins, **plists}
    service_targets = {**service_bins, **plists}
    starting = args.action in ("start", "restart", "rebind")
    if starting or args.action in ("stop", "uninstall-services"):
        if args.dry_run:
            print(f"Would {args.action} for {root}: {', '.join(LABELS)}")
            return
        if not (root / ".installed-by-bugpilot").is_file():
            raise InstallError(f"No managed installation at {root}.")
        with installation_lock(root):
            release = current_release(root)
            snapshots = owned_files(release, targets if starting else service_targets)
            if not starting:
                stop_wechat(root)
                stop_android(root)
                stop_ios(root)
            if starting and (
                targets.keys() - snapshots.keys()
                or not all(
                    os.access(targets[key], os.X_OK)
                    for key in ("bugpilot", *service_bins)
                )
            ):
                raise InstallError(
                    "Managed service definitions or CLI are missing; reinstall BugPilot."
                )
            if starting:
                lan_port, api_port, external_port = resolve_ports(release)
            moved = None
            if starting:
                moved = rebind(
                    root,
                    release,
                    wrapper,
                    runtime_path(user, saved_path(release)),
                    lan_port=lan_port,
                    api_port=api_port,
                    external_port=external_port,
                )
                if moved:
                    snapshots = owned_files(release, targets)
                    print(f"LAN binding moved to https://{moved}:{lan_port}.")
                    sync_domain_dns(
                        root, wrapper, moved, quiet=(args.action == "rebind")
                    )
                    refresh_qr(wrapper)
                elif args.action == "restart":
                    sync_caddy_config(
                        root,
                        release,
                        runtime_path(user, saved_path(release)),
                        lan_port=lan_port,
                        api_port=api_port,
                    )
            bound = exported(release, "BUGPILOT_LAN_IP") if starting else None
            if args.action == "rebind" and not moved:
                if (
                    bound
                    and address_assigned(bound)
                    and _preview_needs_rebind(user, bound)
                ):
                    rebind_preview(user, wrapper, bound)
                # The scheduled job calls this every minute: stay quiet while offline.
                return
            if starting and not moved:
                if bound and not address_assigned(bound):
                    print(
                        f"LAN address {bound} left this Mac and no private IPv4 is "
                        "available yet; BugPilot retries on each start and scheduled run."
                    )
                elif args.action in ("start", "restart") and bound:
                    # Even if the scheduled job already moved the local binding, always
                    # reconcile cloud DNS on explicit start/restart so drift never lingers.
                    if sync_domain_dns(root, wrapper, bound, quiet=False):
                        refresh_qr(wrapper)
            agents = LaunchAgents(plists)
            loaded = agents.loaded(snapshots)
            if starting:
                raw_ip = (
                    bound
                    if bound is not None
                    else os.environ.get("BUGPILOT_LAN_IP") or ""
                )
                active_ip = moved or lan_ipv4(raw_ip)
                start_services(
                    agents,
                    loaded,
                    root / CADDY_CERT,
                    active_ip,
                    restart=args.action != "start" or bool(moved),
                    lan_port=lan_port,
                    api_port=api_port,
                    external_port=external_port,
                )
                if active_ip and (
                    moved
                    or args.action == "restart"
                    or _preview_needs_rebind(user, active_ip)
                ):
                    rebind_preview(user, wrapper, active_ip)
            else:
                for label in reversed(loaded):
                    agents.stop(label)
                stop_preview(root, release, user)
                if args.action == "uninstall-services":
                    for key in snapshots:
                        service_targets[key].unlink()
        if starting:
            print("BugPilot services are ready.")
        else:
            print(f"BugPilot services stopped; data retained at {root}.")
        return

    version = validate_payload(SOURCE)
    if previous and args.action == "upgrade":
        old_version = previous.name.partition("-")[0]
        if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", old_version) and tuple(
            map(int, version.split("."))
        ) < tuple(map(int, old_version.split("."))):
            raise InstallError(
                f"Refusing downgrade from {old_version} to {version}. Check the release and recovery instructions."
            )
    saved = None if args.refresh_path else saved_path(previous)
    path = runtime_path(user, saved)
    if not (caddy := shutil.which("caddy", path=path)):
        raise InstallError(
            "Caddy is missing. Install a compatible Caddy yourself and put it on PATH."
            + (
                " Upgrades keep the installed PATH; add --refresh-path to use this"
                " terminal's."
                if saved is not None
                else ""
            )
        )
    if previous:
        if args.lan_host is None:
            args.lan_host = exported(previous, "BUGPILOT_LAN_HOST")
        if args.lan_ip is None:
            bound = exported(previous, "BUGPILOT_LAN_IP")
            if bound and address_assigned(bound):
                args.lan_ip = bound
            elif bound and args.lan_host == bound:
                args.lan_host = None
    host, ip = lan_endpoints(args.lan_host, args.lan_ip)
    if previous and args.lan_ip is None and exported(previous, "BUGPILOT_LAN_IP") == "":
        ip = None
    cert = root / CADDY_CERT
    if args.dry_run:
        print(
            f"Would {args.action} BugPilot {version} into {root}\nCLI: {wrapper}\n"
            f"Caddy: {caddy}\n"
            f"Ports: LAN HTTPS {lan_port}, API {api_port}, External {external_port}"
        )
        print(f"LaunchAgents: {'skipped' if args.no_services else ', '.join(LABELS)}")
    else:
        caddy_env = caddy_environment(root, path)
        with installation_lock(root), idle_worker(root):
            if previous != current_release(root):
                raise InstallError(
                    "Installation changed during preparation; retry the upgrade."
                )
            check_preview_jobs(root)
            snapshots = owned_files(previous, targets)
            if args.no_services and any(key in snapshots for key in service_targets):
                raise InstallError(
                    "Use uninstall-services before installing without LaunchAgents over a service installation."
                )
            agents = None if args.no_services else LaunchAgents(plists)
            loaded = [] if agents is None else agents.loaded(snapshots)
            if agents:
                check_free_ports(
                    ip,
                    loaded,
                    lan_port=lan_port,
                    api_port=api_port,
                    external_port=external_port,
                )
            for directory in (
                root / "versions",
                root / "bin",
                root / "logs",
                root / "caddy",
                *(Path(p) for k, p in caddy_env.items() if k != "PATH"),
            ):
                private_dir(directory)
            wrapper.parent.mkdir(parents=True, exist_ok=True)
            if agents:
                next(iter(plists.values())).parent.mkdir(parents=True, exist_ok=True)
            wrapper_contents = wrapper_data(
                root,
                path,
                host,
                ip,
                lan_port=lan_port,
                api_port=api_port,
                external_port=external_port,
            )
            service_bin_contents = service_wrappers(wrapper, caddy)
            pl_contents = dict(
                service_templates(
                    root,
                    wrapper,
                    caddy,
                    path,
                    api_port=api_port,
                    external_port=external_port,
                    saved_env=None if args.refresh_path else saved_tool_env(previous),
                )
            )
            release = stage(
                root,
                version,
                wrapper_contents,
                {**service_bin_contents, **pl_contents},
                caddy,
                caddy_env,
                host,
                ip,
                lan_port=lan_port,
                api_port=api_port,
            )
            try:
                check_preview_jobs(root)
            except InstallError:
                shutil.rmtree(release)
                raise
            activate(
                root,
                previous,
                release,
                {
                    "bugpilot": wrapper_contents,
                    **(service_bin_contents if agents else {}),
                    **(pl_contents if agents else {}),
                },
                targets,
                snapshots,
                agents,
                loaded,
                ip,
                lan_port=lan_port,
                api_port=api_port,
                external_port=external_port,
            )
        print(f"Installed BugPilot {version}. CLI: {wrapper}")
    if ip:
        alias = f" (hostname: https://{host}:{lan_port})" if host != ip else ""
        print(f"LAN: https://{ip}:{lan_port}{alias}")
    else:
        print(
            f"Local only: https://127.0.0.1:{lan_port} (to enable LAN after confirmation, upgrade --lan-ip <private IPv4>)"
        )
    print(f"Caddy public CA certificate (created at first service start): {cert}")
    if not args.dry_run and args.action == "install":
        path_dirs = [
            os.path.normpath(p)
            for p in os.environ.get("PATH", "").split(os.pathsep)
            if p
        ]
        cli_dir = os.path.normpath(str(wrapper.parent))
        in_path = cli_dir in path_dirs
        cli_cmd = "bugpilot" if in_path else f'"{wrapper}"'
        if not in_path:
            shell_name = Path(os.environ.get("SHELL", "/bin/zsh")).name
            rc_file = "~/.bashrc" if shell_name == "bash" else "~/.zshrc"
            print(
                f'\n提示：{wrapper.parent} 不在当前 PATH 中。可直接用 "{wrapper}"，'
                f"或按需将下面一行加入 {rc_file} 后重开终端：\n"
                '  export PATH="$HOME/.local/bin:$PATH"'
            )
        print(
            "\n首次上手 4 步清单：\n"
            f"  1. 创建管理员邀请码并打开本机工作台：{cli_cmd} admin-code  →  http://127.0.0.1:{api_port}\n"
            f"  2. 登录模型服务商并刷新目录：pi auth login && {cli_cmd} agents refresh\n"
            f"  3. 检查服务与局域网证书：{cli_cmd} doctor（手机/本机访问可运行 {cli_cmd} cert 或自有域名 {cli_cmd} domain set）\n"
            f"  4. 进入任意 Git 仓库一站式接入项目：cd <你的仓库> && {cli_cmd} init"
        )


if __name__ == "__main__":
    try:
        main()
    except (InstallError, OSError, ValueError) as exc:
        sys.exit(f"BugPilot: {exc}")
    except KeyboardInterrupt:
        sys.exit("BugPilot: interrupted.")
