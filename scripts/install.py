#!/usr/bin/env python3.13
"""Install a BugPilot release for a macOS or Linux login user."""

import argparse
import ast
import fcntl
import hashlib
from http.client import HTTPConnection, HTTPSConnection, HTTPException
import ipaddress
import json
import os
from pathlib import Path
import platform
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
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime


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
# Only these files and assets reachable from Vite's entry point may ship.
PAYLOAD = (
    "requirements.txt",
    "requirements.lock",
    "get-started.md",
    "docs/AGENT-PLUGIN.md",
    "docs/ARCHITECTURE.md",
    "docs/INSTALL.md",
    "docs/REPAIR.md",
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "LICENSE",
    "THIRD-PARTY-NOTICES.md",
    "scripts/install.py",
    "scripts/package.py",
)
REQUIRED = (
    *PAYLOAD,
    "web/dist/index.html",
    "web/dist/manifest.json",
    "web/dist/icon.svg",
    "web/dist/bugpilot-app-icon.png",
    "web/dist/manifest.webmanifest",
    "web/dist/licenses/THIRD-PARTY.md",
    "web/dist/licenses/LICENSE-NotoSansSC.txt",
    "src/bugpilot/__init__.py",
    "src/bugpilot/__main__.py",
    "src/bugpilot/agent_connect.py",
    "src/bugpilot/agents.py",
    "src/bugpilot/api.py",
    "src/bugpilot/cert.py",
    "src/bugpilot/cli_ui.py",
    "src/bugpilot/cli/__init__.py",
    "src/bugpilot/cli/parser.py",
    "src/bugpilot/cli/onboarding.py",
    "src/bugpilot/cli/diagnostics.py",
    "src/bugpilot/cli/domain_cert.py",
    "src/bugpilot/cli/preview_wizards.py",
    "src/bugpilot/operations.py",
    "src/bugpilot/project_views.py",
    "src/bugpilot/attachments.py",
    "src/bugpilot/lists.py",
    "src/bugpilot/db.py",
    "src/bugpilot/detect.py",
    "src/bugpilot/domain.py",
    "src/bugpilot/guides.py",
    "src/bugpilot/host.py",
    "src/bugpilot/inspect_env.py",
    "src/bugpilot/isolation.py",
    "src/bugpilot/linux_deps.py",
    "src/bugpilot/mcp_server.py",
    "src/bugpilot/mergeback.py",
    "src/bugpilot/models.py",
    "src/bugpilot/notify.py",
    "src/bugpilot/pi/bugpilot_guard.ts",
    "src/bugpilot/pi_agent.py",
    "src/bugpilot/plugin_assets/.claude-plugin/plugin.json",
    "src/bugpilot/plugin_assets/assets/logo.svg",
    "src/bugpilot/plugin_assets/bin/bugpilot_mcp_bridge.py",
    "src/bugpilot/plugin_assets/bin/install_plugin.py",
    "src/bugpilot/plugin_assets/plugin.json",
    "src/bugpilot/plugin_assets/skills/bugpilot-onboard/SKILL.md",
    "src/bugpilot/plugin_assets/skills/bugpilot/SKILL.md",
    "src/bugpilot/preview.py",
    "src/bugpilot/previews/__init__.py",
    "src/bugpilot/previews/android.py",
    "src/bugpilot/previews/ci_preview.cjs",
    "src/bugpilot/previews/install_page.py",
    "src/bugpilot/previews/ios.py",
    "src/bugpilot/previews/miniprogram-ci/package-lock.json",
    "src/bugpilot/previews/miniprogram-ci/package.json",
    "src/bugpilot/previews/placeholder_qr.py",
    "src/bugpilot/previews/shared.py",
    "src/bugpilot/previews/static.py",
    "src/bugpilot/previews/wechat.py",
    "src/bugpilot/projects.py",
    "src/bugpilot/repair.py",
    "src/bugpilot/runlog.py",
    "src/bugpilot/schedule.py",
    "src/bugpilot/security.py",
    "src/bugpilot/site.example.toml",
    "src/bugpilot/site.mjs",
    "src/bugpilot/site.py",
    "src/bugpilot/tunnel.py",
    "src/bugpilot/worker.py",
)
# A WeChat preview step may keep running after its executor died; services never stop
# while one is still building, coding or refreshing.
WECHAT_STOP_SECONDS = 45
LINUX = sys.platform == "linux"
MARKER = (
    b"BugPilot Linux user installation v1\n"
    if LINUX
    else b"BugPilot macOS user installation v1\n"
)
DATABASE = "bugpilot.sqlite3"
UPGRADE = ".upgrade.json"
PRIVATE_LAN = tuple(
    map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
)
SYSTEM_PATH = (
    (
        "/usr/local/bin",
        "/usr/local/sbin",
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    )
    if platform.machine().lower() in {"x86_64", "amd64"}
    else (
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "/usr/local/sbin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    )
)
DEFAULT_LAN_PORT = 8443
DEFAULT_API_PORT = 18761
DEFAULT_EXTERNAL_PORT = 18762
SANDBOX_EXEC = "/usr/bin/sandbox-exec"
SANDBOX_ALLOW_PROFILE = "(version 1)(allow default)"
_PREVIEW_MARKER = ".bugpilot-preview"
_SANDBOX_SWEEP_PROBE_CODE = """\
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

with tempfile.TemporaryDirectory(prefix="bp-upgrade-probe-") as tmp:
    probe_dir = Path(tmp).resolve()
    with shared.RunLog(probe_dir / "probe.log") as log:
        rc, _leader = shared.run_logged(
            [sys.executable, "-S", "-c", child],
            cwd=probe_dir,
            env={"PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8"},
            profile="(version 1)(allow default)",
            log=log,
            timeout=5,
            cancel=lambda: False,
        )
    if rc != 0:
        raise SystemExit(f"sandbox sweep probe exited {rc}")
"""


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


def release_constant(root, module, key, *, legacy=False):
    path = root / "src/bugpilot" / module
    if path.resolve() != root.resolve() / "src/bugpilot" / module:
        raise InstallError("Refusing a redirected release identity.")
    try:
        values = [
            ast.literal_eval(node.value)
            for node in ast.parse(regular_bytes(path)).body
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == key for t in node.targets)
        ]
        if legacy and not values:
            return 0
        (value,) = values
    except (SyntaxError, ValueError) as exc:
        raise InstallError(f"Cannot verify BugPilot {key}.") from exc
    return value


def release_version(root):
    version = release_constant(root, "__init__.py", "__version__")
    if not isinstance(version, str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+", version
    ):
        raise InstallError("Cannot verify numeric BugPilot release version.")
    return version


def validate_payload(root):
    payload_files(root)
    return release_version(root)


def web_assets(path):
    """Follow static and dynamic Vite imports, excluding unrelated build output."""
    try:
        manifest = json.loads(path.read_bytes())
        if manifest["index.html"]["isEntry"] is not True:
            raise ValueError
        files, seen = set(), set()
        pending = ["index.html"]
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            chunk = manifest[name]
            for key in ("imports", "dynamicImports", "css", "assets"):
                if not isinstance(chunk.get(key, []), list):
                    raise ValueError
            pending.extend(chunk.get("imports", []))
            pending.extend(chunk.get("dynamicImports", []))
            files.update(
                [chunk["file"], *chunk.get("css", []), *chunk.get("assets", [])]
            )
        if any(
            not re.fullmatch(
                r"assets/[A-Za-z0-9_.~-]+-[A-Za-z0-9_-]{8}\.(js|css|woff2|webp)", name
            )
            for name in files
        ) or any(chunk["file"] not in files for chunk in manifest.values()):
            raise ValueError
    except (KeyError, AttributeError, TypeError, ValueError, RecursionError) as exc:
        raise InstallError(
            "Invalid web/dist/manifest.json; rebuild the web app."
        ) from exc
    # An interrupted build can leave the previous SPA shell beside a new manifest.
    html = path.with_name("index.html").read_text(encoding="utf-8")
    links = re.findall(r"""(?:src|href)=["']/(assets/[^"']+)["']""", html)
    entry = manifest["index.html"]["file"]
    if not entry.endswith(".js") or entry not in links or not files.issuperset(links):
        raise InstallError("Stale web/dist/index.html; rebuild the web app.")
    return {f"web/dist/{name}" for name in files}


def payload_files(root):
    """Require regular, non-redirected inputs and reject unlisted runtime files."""

    def check_file(name):
        path = root / name
        if path.resolve() != root / name or path.is_symlink():
            raise InstallError(f"Symlinks are not permitted in releases: {name}")
        if not path.is_file() or not path.stat().st_size:
            raise InstallError(
                f"Release is missing {name}; build web/dist before packaging."
            )
        if path.stat().st_nlink != 1:
            raise InstallError(f"Hard links are not permitted in releases: {name}")

    root = root.resolve()
    for name in REQUIRED:
        check_file(name)
    assets = web_assets(root / "web/dist/manifest.json")
    for name in assets:
        check_file(name)
    allowed = set(REQUIRED) | assets
    # Ignore ordinary source-tree caches, never ship them or descend into links.
    for base in ("src/bugpilot", "web/dist"):
        for parent, folders, files in (root / base).walk():
            for name in (*folders, *files):
                path = parent / name
                if path.is_symlink():
                    raise InstallError(
                        f"Symlinks are not permitted in releases: {path.relative_to(root)}"
                    )
            if base == "src/bugpilot" and "__pycache__" in folders:
                folders.remove("__pycache__")
            for name in files:
                relative = (parent / name).relative_to(root).as_posix()
                if relative not in allowed and name != ".DS_Store":
                    raise InstallError(f"Unexpected release file: {relative}")
    return [Path(name) for name in sorted(allowed)]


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
    elif LINUX:
        # Linux defaults to loopback. A LAN interface requires explicit selection.
        ip = None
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
    if not host and LINUX:
        host = ip or "127.0.0.1"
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
        "#!/bin/sh\n# Managed by BugPilot's user installer.\nset -eu\numask 077\n"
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
        "#!/bin/sh\n# Managed by BugPilot's user installer.\n"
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
        yield label, systemd_unit(data) if LINUX else plistlib.dumps(data)


def systemd_unit(data):
    def literal(value):
        if any(ord(c) < 32 for c in value):
            raise InstallError("systemd 路径或环境变量包含控制字符")
        return value.replace("%", "%%")

    def quote(value):
        return json.dumps(literal(value), ensure_ascii=False)

    # The ':' command prefix disables systemd's $VAR expansion. No shell is used.
    argv = " ".join(quote(value) for value in data["ProgramArguments"])
    env = {"HOME": str(Path.home()), **data.get("EnvironmentVariables", {})}
    delay = 60 if data["Label"] == LABELS[2] else 5
    lines = [
        "[Unit]",
        f"Description=BugPilot {data['Label']}",
        "[Service]",
        "Type=exec",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "WorkingDirectory=" + literal(data["WorkingDirectory"]),
        *("Environment=" + quote(f"{k}={v}") for k, v in env.items()),
        "ExecStart=:" + argv,
        "StandardOutput=append:" + literal(data["StandardOutPath"]),
        "StandardError=inherit",
        "Restart=always",
        f"RestartSec={delay}",
        "TimeoutStopSec=20",
        "[Install]",
        "WantedBy=default.target",
    ]
    return ("\n".join(lines) + "\n").encode()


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
    """Exclude repair, merge and delivery workers through activation and rollback."""
    with ExitStack() as stack:
        for name, message in (
            ("worker.lock", "Worker 正在运行（worker.lock），请等待修复结束后再升级。"),
            ("merge.lock", "合入任务正在运行（merge.lock），请等待合入结束后再升级。"),
            ("notify.lock", "通知正在派发（notify.lock），请等待派发结束后再升级。"),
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
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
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


def managed_path(release):
    path = saved_path(release)
    if not path or not all(Path(item).is_absolute() for item in path.split(os.pathsep)):
        raise InstallError(
            "受管 PATH 缺失或格式异常，请核对终端后用 upgrade --refresh-path 明确更新。"
        )
    return path


def saved_tool_env(previous):
    """Keep the installed toolchain, including an empty environment, across upgrades."""
    if not previous:
        return None
    try:
        raw = regular_bytes(previous / ".install" / LABELS[0])
        if LINUX:
            return dict(
                json.loads(line.removeprefix("Environment="))
                .replace("%%", "%")
                .split("=", 1)
                for line in raw.decode().splitlines()
                if line.startswith("Environment=")
            )
        data = plistlib.loads(raw)
        env = data.get("EnvironmentVariables")
        return env if isinstance(env, dict) else {}
    except (InstallError, plistlib.InvalidFileException, ValueError, OSError):
        return {}


class SystemdUser:
    """Manage only the four verified user units for this installation."""

    def __init__(self, targets):
        self.targets = targets
        self.env = {
            "PATH": "/usr/bin:/bin",
            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        }
        paths = self._run("show", "-p", "UnitPath", "--value").split()
        directory = next(iter(targets.values())).parent
        if str(directory) not in paths or directory.resolve() != directory:
            raise InstallError(
                "systemd 用户单元目录不在当前会话搜索路径内，或包含符号链接"
            )

    def _run(self, *args):
        return checked(
            ["/usr/bin/systemctl", "--user", *args],
            f"systemctl --user {args[0]} 失败，请检查用户会话及 journalctl --user",
            env=self.env,
            timeout=40,
        )

    def _state(self, label, owned, *, required=False):
        path = self.targets[label]
        props = self._run(
            "show",
            path.name,
            "-p",
            "LoadState,FragmentPath,DropInPaths,ActiveState,NeedDaemonReload",
        )
        state = dict(line.split("=", 1) for line in props.splitlines())
        link = path.parent / "default.target.wants" / path.name
        if link.parent.resolve() != link.parent or (
            present(link)
            and (not owned or not link.is_symlink() or link.resolve() != path)
        ):
            raise InstallError(f"拒绝接管其他登录自启动项：{label}")
        if (
            not required
            and state.get("LoadState") == "not-found"
            and state.get("ActiveState") == "inactive"
        ):
            return False
        if (
            not owned
            or state.get("LoadState") != "loaded"
            or state.get("DropInPaths") != ""
            or state.get("FragmentPath") != str(path)
            or state.get("NeedDaemonReload") != "no"
        ):
            raise InstallError(
                f"拒绝操作非受管、手工修改或未重新加载的 systemd 服务：{label}"
            )
        return state["ActiveState"] != "inactive" or link.is_symlink()

    def loaded(self, snapshots):
        return [
            label for label in self.targets if self._state(label, label in snapshots)
        ]

    def stop(self, label):
        path = self.targets[label]
        if self._state(label, True):
            self._run("stop", path.name)
        link = path.parent / "default.target.wants" / path.name
        if link.is_symlink() and link.resolve() == path:
            link.unlink()

    def start(self, label):
        path = self.targets[label]
        self._run("daemon-reload")
        self._state(label, True, required=True)
        link = path.parent / "default.target.wants" / path.name
        link.parent.mkdir(exist_ok=True)
        if not link.is_symlink():
            link.symlink_to(path)
        try:
            self._run("start", path.name)
        except (Exception, KeyboardInterrupt):
            self.stop(label)
            raise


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


def check_free_address(host, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    except OSError as exc:
        raise InstallError(
            f"BugPilot address {host}:{port} is unavailable; no other service was stopped."
        ) from exc


def check_free_ports(
    ip,
    loaded,
    *,
    previous=None,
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
    # A running service may own its existing addresses, not any newly requested
    # port or interface. The saved wrapper is checked against its owner first.
    existing = groups
    if previous and loaded:
        existing = service_addresses(
            exported(previous, "BUGPILOT_LAN_IP") or None,
            lan_port=int(exported(previous, "BUGPILOT_LAN_PORT") or DEFAULT_LAN_PORT),
            api_port=int(exported(previous, "BUGPILOT_API_PORT") or DEFAULT_API_PORT),
            external_port=int(
                exported(previous, "BUGPILOT_EXTERNAL_PORT") or DEFAULT_EXTERNAL_PORT
            ),
        )
    for label, addresses in groups.items():
        for host, port in addresses:
            if label in loaded and (host, port) in existing[label]:
                continue
            check_free_address(host, port)


def wait_for_services(
    cert,
    ip,
    *,
    lan_port=DEFAULT_LAN_PORT,
    api_port=DEFAULT_API_PORT,
    external_port=DEFAULT_EXTERNAL_PORT,
    expected_release=None,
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
                if expected_release and port != external_port:
                    connection.request(
                        "GET",
                        "/healthz",
                        headers={"X-BugPilot-Expected-Release": expected_release},
                    )
                else:
                    connection.request("GET", "/healthz")
                response = connection.getresponse()
                if port == external_port:
                    healthy = (
                        response.status == 403
                    )  # Reject access without an authenticated JWT.
                else:
                    data = json.loads(response.read(1024))
                    healthy = (
                        response.status == 200
                        and data.get("service") == "bugpilot"
                        and (
                            not expected_release
                            or (
                                data.get("release") == expected_release
                                and data.get("version")
                                == expected_release.partition("-")[0]
                            )
                        )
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
                "--prefer-binary",
                "-r",
                release / "requirements.txt",
                "-c",
                release / "requirements.lock",
            ],
            "Dependency installation failed; check the release requirements and your package index access",
            timeout=600,
        )
        with tempfile.TemporaryDirectory(dir=release) as isolated:
            check_cli(python, release, isolated)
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
    if not new or new == old:
        return None
    # Even a loaded Caddy only owns the old binding. Probe the new interface
    # before replacing the live configuration, wrapper or DNS records.
    check_free_address(new, lan_port)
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


def installed_identity(root, release):
    version = release_version(release)
    if (
        release.parent != root / "versions"
        or release.is_symlink()
        or (release / ".install").is_symlink()
        or not re.fullmatch(re.escape(version) + r"-[\w-]+", release.name)
        or exported(release, "BUGPILOT_HOME") != str(root)
        or regular_bytes(root / ".installed-by-bugpilot") != MARKER
    ):
        raise InstallError("Cannot verify the installed BugPilot release identity.")
    return version


def database_present(root):
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = root / (DATABASE + suffix)
        if not present(path):
            continue
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or not (root / DATABASE).is_file()
        ):
            raise InstallError(f"Refusing unsafe database path: {path}")
    return present(root / DATABASE)


def database_identity(conn, release, *, legacy=False):
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if not {"users", "projects", "settings", "bugs", "runs"} <= tables:
        raise InstallError("Unrecognized BugPilot database. Check BUGPILOT_HOME.")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    receipt = conn.execute(
        "SELECT value FROM settings WHERE key='db_release'"
    ).fetchone()
    minimum = conn.execute(
        "SELECT value FROM settings WHERE key='db_min_version'"
    ).fetchone()
    schema = release_constant(release, "db.py", "SCHEMA_VERSION", legacy=legacy)
    if legacy and schema == version == 0 and receipt is None and minimum is None:
        return version
    if (
        not receipt
        or receipt[0] != release.name
        or version <= 0
        or version != schema
        or not minimum
        or minimum[0] != release_constant(release, "db.py", "SCHEMA_MIN_VERSION")
        or tuple(map(int, release_version(release).split(".")))
        < tuple(map(int, minimum[0].split(".")))
    ):
        raise InstallError("程序和数据库版本不匹配，请检查 current 和升级记录。")
    return version


def check_existing_database(root, release):
    if not database_present(root):
        return
    if not release:
        raise InstallError(
            "数据库已存在但没有可核对的现有程序，请检查 current 和升级记录。"
        )
    installed_identity(root, release)
    with closing(
        sqlite3.connect((root / DATABASE).as_uri() + "?mode=ro", uri=True)
    ) as conn:
        database_identity(conn, release, legacy=True)


def verify_database(conn):
    if (
        conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
        or conn.execute("PRAGMA foreign_key_check").fetchone()
    ):
        raise InstallError("数据库完整性或外键检查失败，已中止升级。")


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def snapshot_database(root, destination):
    # Use an independent reader. backup() on the connection that holds the
    # write transaction would wait for that transaction to end.
    destination.touch(mode=0o600, exist_ok=False)
    with (
        closing(
            sqlite3.connect((root / DATABASE).as_uri() + "?mode=ro", uri=True)
        ) as source,
        closing(sqlite3.connect(destination)) as copy,
    ):
        source.backup(copy)
        verify_database(copy)
    return checksum(destination)


def match_snapshot(root, expected):
    with tempfile.TemporaryDirectory(dir=root) as folder:
        if snapshot_database(root, Path(folder) / DATABASE) != expected:
            raise InstallError("升级期间数据库出现新写入，不能自动回退。")


def candidate_setup(expected):
    """Called only by the staged interpreter, with its own BugPilot dependencies."""
    from bugpilot import db

    def verify_handoff():
        # Checked inside BEGIN IMMEDIATE. An orphaned candidate may outlive
        # the installer and acquire this lock *after* recovery chose the old app.
        root = db.home()
        state = json.loads(regular_bytes(root / UPGRADE))
        if (
            state["candidate"] != db.RELEASE.name
            or state["sha256"] != expected
            or current_release(root) != db.RELEASE
        ):
            raise InstallError("升级授权已过期，禁止迁移。")
        match_snapshot(root, expected)

    db.setup(upgrade=verify_handoff if expected else None)
    if not expected:
        # Integrity checks alone accept an old table missing application columns.
        # Compare the migrated rehearsal copy with the candidate's own schema.
        columns = (
            "SELECT t.name, c.name FROM sqlite_schema t JOIN pragma_table_info(t.name) c "
            "WHERE t.type='table' AND t.name NOT GLOB 'sqlite_*'"
        )
        with closing(sqlite3.connect(":memory:")) as fresh, db.connect() as migrated:
            fresh.executescript(db.SCHEMA)
            missing = set(fresh.execute(columns)).difference(
                map(tuple, migrated.execute(columns))
            )
            if missing:
                table, column = min(missing)
                raise InstallError(f"数据库迁移预演缺少必需字段：{table}.{column}")


def migrate(release, home, expected=""):
    checked(
        [
            release / ".venv/bin/python",
            "-I",
            "-c",
            "import sys; sys.path[:0]=['src','scripts']; "
            "from install import candidate_setup; candidate_setup(sys.argv[1])",
            expected,
        ],
        "数据库迁移失败" if expected else "候选程序数据库迁移预演失败",
        env={**os.environ, "BUGPILOT_HOME": str(home)},
        cwd=release,
        timeout=300,
    )


def prepare_upgrade(root, previous, release, snapshots, loaded, services, before, conn):
    installed_identity(root, previous)
    installed_identity(root, release)
    conn.execute("BEGIN IMMEDIATE")
    check_preview_jobs(root)
    version = database_identity(conn, previous, legacy=True)
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    size = pages * conn.execute("PRAGMA page_size").fetchone()[0]
    if shutil.disk_usage(root).free < 3 * size + 16 * 1024 * 1024:
        raise InstallError("数据库备份、迁移预演和事务日志所需磁盘空间不足。")
    backups = root / "backups"
    private_dir(backups)
    if backups.stat().st_mode & 0o077:
        raise InstallError("数据库备份目录必须为 0700。")
    folder = backups / release.name
    folder.mkdir(mode=0o700)
    backup = folder / DATABASE
    digest = snapshot_database(root, backup)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        probe = Path(tmp)
        shutil.copyfile(backup, probe / DATABASE)
        migrate(release, probe)
        with closing(sqlite3.connect(probe / DATABASE)) as test:
            verify_database(test)
            target = test.execute("PRAGMA user_version").fetchone()[0]
            if target < version or target != release_constant(
                release, "db.py", "SCHEMA_VERSION"
            ):
                raise InstallError("候选程序的数据库版本不匹配。")
    if checksum(backup) != digest:
        raise InstallError("数据库备份校验失败。")
    minimum = release_constant(release, "db.py", "SCHEMA_MIN_VERSION")
    if tuple(map(int, release_version(release).split("."))) < tuple(
        map(int, minimum.split("."))
    ):
        raise InstallError("候选程序低于数据库最低兼容版本。")
    if before is not None:
        atomic_write(folder / "Caddyfile", before)
    state = {
        "previous": previous.name,
        "candidate": release.name,
        "from_schema": version,
        "to_schema": target,
        "minimum_version": minimum,
        "sha256": digest,
        "services": services,
        "loaded": loaded,
        "files": {k: mode for k, (_, mode) in snapshots.items()},
        "hashes": {
            k: hashlib.sha256(content).hexdigest()
            for k, (content, _) in snapshots.items()
        },
        "caddy": checksum(folder / "Caddyfile") if before is not None else None,
    }
    record = json.dumps(state, sort_keys=True).encode()
    atomic_write(folder / "manifest.json", record)
    atomic_write(root / UPGRADE, record)
    print(f"升级前数据库一致性备份已校验：{backup}")
    return state


def _backup_files(folder):
    """Only private directories of single-link, user-owned regular files."""
    info = folder.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise InstallError("备份目录不安全")
    files = {p.name: p.lstat() for p in folder.iterdir()}
    if any(
        not stat.S_ISREG(f.st_mode)
        or f.st_nlink != 1
        or f.st_uid != os.getuid()
        or f.st_mode & 0o077
        for f in files.values()
    ):
        raise InstallError("备份包含非受管文件")
    return files


def _check_snapshot(folder, files, required, digest):
    wal = DATABASE + "-wal"
    if (
        set(files) - {wal, DATABASE + "-shm"} != required | {DATABASE}
        or (wal in files and files[wal].st_size)
        or checksum(folder / DATABASE) != digest
    ):
        raise InstallError("数据库快照不匹配")


def _upgrade_backup(folder, latest):
    """Verify a complete backup before returning the files it owns."""
    files = _backup_files(folder)
    state = json.loads(regular_bytes(folder / "manifest.json"))
    if (
        not isinstance(state, dict)
        or state.keys() != latest.keys()
        or state["candidate"] != folder.name
        or not isinstance(state["previous"], str)
        or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[\w-]+", state["previous"])
        or state["previous"] == folder.name
    ):
        raise InstallError("升级清单不匹配")
    required = {"manifest.json"}
    if state["caddy"] is not None:
        required.add("Caddyfile")
        if "Caddyfile" not in files or checksum(folder / "Caddyfile") != state["caddy"]:
            raise InstallError("回滚配置不匹配")
    current = folder.name == latest["candidate"]
    if current and state != latest:
        raise InstallError("本次升级清单已变化")
    if current or set(files) != required:
        _check_snapshot(folder, files, required, state["sha256"])
        return [(folder, files)]

    # A config-only rollback record may have a separate, dated full snapshot.
    # Never prune standalone snapshots by name or age alone.
    matches = list(folder.parent.glob(f"snapshot-????????-??????-{folder.name}"))
    if len(matches) != 1:
        raise InstallError("无法唯一匹配独立快照")
    snapshot = matches[0]
    saved = _backup_files(snapshot)
    meta = json.loads(regular_bytes(snapshot / "snapshot.json"))
    if (
        not isinstance(meta, dict)
        or meta.keys() != {"created_at", "db_release", "user_version", "sha256"}
        or meta["db_release"] != folder.name
        or meta["user_version"] != state["to_schema"]
        or not isinstance(meta["created_at"], str)
    ):
        raise InstallError("独立快照与升级清单不匹配")
    created = datetime.fromisoformat(meta["created_at"])
    if snapshot.name != f"snapshot-{created:%Y%m%d-%H%M%S}-{folder.name}":
        raise InstallError("独立快照时间不匹配")
    _check_snapshot(snapshot, saved, {"snapshot.json"}, meta["sha256"])
    return [(snapshot, saved), (folder, files)]


def _remove_backup(folder, files):
    # Recheck the whole set before unlinking anything. Never recurse or follow links.
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if set(os.listdir(fd)) != files.keys():
            raise InstallError("备份目录内容已变化")
        for name, info in files.items():
            now = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not os.path.samestat(info, now) or info.st_ctime_ns != now.st_ctime_ns:
                raise InstallError("备份文件已变化")
        for name in files:
            os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)
    folder.rmdir()


def prune_upgrade_backups(root, latest):
    """Run under the installation lock, outside activation and its recovery path."""
    backups = root / "backups"
    current = backups / latest["candidate"]
    try:
        if (
            present(root / UPGRADE)
            or current_release(root) != root / "versions" / current.name
            or backups.is_symlink()
            or backups.stat().st_uid != os.getuid()
            or backups.stat().st_mode & 0o077
        ):
            raise InstallError("无法确认本次升级状态")
        _upgrade_backup(current, latest)
        folders = list(backups.iterdir())
    except (InstallError, OSError, ValueError, RecursionError) as exc:
        print(f"升级已完成，未清理历史备份：{exc}", file=sys.stderr)
        return
    for folder in folders:
        if folder == current or not re.fullmatch(
            r"[0-9]+\.[0-9]+\.[0-9]+-[\w-]+", folder.name
        ):
            continue
        try:
            for path, files in _upgrade_backup(folder, latest):
                _remove_backup(path, files)
        except (InstallError, OSError, ValueError, RecursionError) as exc:
            print(f"升级已完成，未能清理旧备份 {folder.name}：{exc}", file=sys.stderr)


def recover_upgrade(root, targets, agents):
    """Never replace the live database. Its committed receipt selects the release."""
    raw = regular_bytes(root / UPGRADE)
    state = json.loads(raw)
    for key in ("previous", "candidate"):
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[\w-]+", state[key]):
            raise InstallError("升级记录中的版本路径无效。")
    previous = root / "versions" / state["previous"]
    release = root / "versions" / state["candidate"]
    folder = root / "backups" / release.name
    if (
        current_release(root) not in (previous, release)
        or folder.resolve() != folder
        or raw != regular_bytes(folder / "manifest.json")
        or not database_present(folder)
        or checksum(folder / DATABASE) != state["sha256"]
        or not database_present(root)
        or state["services"] != (agents is not None)
        or not set(state["loaded"]) <= set(LABELS)
        or not state["files"].keys() <= targets.keys()
    ):
        raise InstallError("升级记录、备份或安装方式不匹配。")
    installed_identity(root, previous)
    installed_identity(root, release)
    legacy_restart = False
    with closing(
        sqlite3.connect((root / DATABASE).as_uri() + "?mode=rw", uri=True)
    ) as conn:
        conn.execute("BEGIN IMMEDIATE")
        verify_database(conn)
        committed = conn.execute(
            "SELECT 1 FROM settings WHERE key='db_release' AND value=?", (release.name,)
        ).fetchone()
        if committed:
            database_identity(conn, release)
            keys = targets.keys() if agents else {"bugpilot"}
            if (
                current_release(root) != release
                or owned_files(release, targets).keys() != keys
                or regular_bytes(root / CADDYFILE)
                != regular_bytes(release / "Caddyfile")
            ):
                raise InstallError("迁移已提交，但候选程序或配置不完整。")
        else:
            version = database_identity(conn, previous, legacy=True)
            if state["caddy"] and checksum(folder / "Caddyfile") != state["caddy"]:
                raise InstallError("原 Caddy 配置校验失败。")
            old = {k: regular_bytes(previous / ".install" / k) for k in state["files"]}
            if any(
                hashlib.sha256(data).hexdigest() != state["hashes"][k]
                for k, data in old.items()
            ):
                raise InstallError("原程序的安装文件校验失败。")
            files = {"bugpilot": targets["bugpilot"]} if not agents else targets.copy()
            new = {k: regular_bytes(release / ".install" / k) for k in files}
            files["Caddyfile"] = root / CADDYFILE
            new["Caddyfile"] = regular_bytes(release / "Caddyfile")
            if state["caddy"]:
                old["Caddyfile"] = regular_bytes(folder / "Caddyfile")
            for key, path in files.items():
                if present(path) and regular_bytes(path) not in (
                    old.get(key),
                    new[key],
                ):
                    raise InstallError(f"升级期间文件已被修改，拒绝覆盖：{path}")
            if agents:
                for label in reversed(agents.loaded(files)):
                    agents.stop(label)
            # A legacy writer could have survived an interruption immediately
            # after marker creation. Keep it stopped even if the data has drifted.
            match_snapshot(root, state["sha256"])
            for key, path in files.items():
                if key in old:
                    atomic_write(path, old[key], state["files"].get(key, 0o600))
                else:
                    path.unlink(missing_ok=True)
            atomic_link(root / "current", previous.relative_to(root))
            # Old releases cannot honor the marker. Finish the verified rollback
            # under the database lock before handing control back to their writers.
            legacy_restart = (
                agents is not None and version == 0 and bool(state["loaded"])
            )
            if legacy_restart:
                (root / UPGRADE).unlink()
    try:
        if agents:
            loaded = agents.loaded(targets)
            desired = LABELS if committed else state["loaded"]
            for label in desired:
                if label not in loaded:
                    agents.start(label)
            if {LABELS[0], LABELS[1], LABELS[3]} <= set(desired):
                active = release if committed else previous
                wait_for_services(
                    root / CADDY_CERT,
                    exported(active, "BUGPILOT_LAN_IP") or None,
                    lan_port=int(
                        exported(active, "BUGPILOT_LAN_PORT") or DEFAULT_LAN_PORT
                    ),
                    api_port=int(
                        exported(active, "BUGPILOT_API_PORT") or DEFAULT_API_PORT
                    ),
                    external_port=int(
                        exported(active, "BUGPILOT_EXTERNAL_PORT")
                        or DEFAULT_EXTERNAL_PORT
                    ),
                    expected_release=None if legacy_restart else active.name,
                )
        if not legacy_restart:
            (root / UPGRADE).unlink()
    except (Exception, KeyboardInterrupt):
        if legacy_restart:
            # bootstrap may have loaded a job even when it returned an error.
            # Never restore a snapshot here. A retry must recheck any new writes.
            try:
                failed = []
                for label in reversed(agents.loaded(targets)):
                    try:
                        agents.stop(label)
                    except (Exception, KeyboardInterrupt):
                        failed.append(label)
                if failed:
                    raise InstallError(
                        f"旧版服务未停止，请立即检查：{', '.join(failed)}"
                    )
            finally:
                atomic_write(root / UPGRADE, raw)
        raise
    print(
        "已确认新程序与数据库迁移匹配。"
        if committed
        else "已恢复升级前的程序和服务，数据库未被覆盖。"
    )
    return state if committed else None


def sandbox_exec_usable():
    """Return True when `/usr/bin/sandbox-exec` accepts a minimal allow-default profile."""
    if sys.platform != "darwin" or not os.access(SANDBOX_EXEC, os.X_OK):
        return False
    try:
        result = command(
            [SANDBOX_EXEC, "-p", SANDBOX_ALLOW_PROFILE, "/usr/bin/true"],
            timeout=5,
        )
    except InstallError:
        return False
    return result.returncode == 0


def probe_upgrade_sandbox(root, release):
    """Run a ~50ms Path A Seatbelt process-sweep probe on the newly installed release.

    Skipped (never falsely rolling back) in preview copies or nested-sandbox environments
    where `/usr/bin/sandbox-exec` precheck cannot run. Raises InstallError on failure
    so `activate()` automatically rolls back to the previous release.
    """
    if os.environ.get("BUGPILOT_PREVIEW_ID") or present(root / _PREVIEW_MARKER):
        return False
    if LINUX:
        check_linux_host(release)
        return True
    if not sandbox_exec_usable():
        print(
            "提示：当前环境不支持 Seatbelt sandbox-exec 预检（如嵌套沙箱），"
            "已跳过升级后离线沙箱清扫探针（不触发回滚）。"
        )
        return False
    python = root / "current/.venv/bin/python"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise InstallError("升级后沙箱探针失败：未找到新版本 Python 解释器。")
    env = {
        **os.environ,
        "BUGPILOT_HOME": str(root),
        "PYTHONPATH": str(root / "current/src"),
        "PYTHONNOUSERSITE": "1",
    }
    result = command(
        [python, "-P", "-c", _SANDBOX_SWEEP_PROBE_CODE],
        env=env,
        cwd=release,
        timeout=15,
    )
    if result.returncode != 0:
        lines = (result.stderr or result.stdout or "").strip().splitlines()
        summary = lines[-1][:200] if lines else f"exit {result.returncode}"
        raise InstallError(
            f"升级后 Seatbelt 离线沙箱清扫探针失败（{summary}），将自动回滚升级。"
        )
    return True


def _offline_restore_guidance(root, current, previous, reason):
    backup = root / "backups" / current.name / DATABASE
    manifest = root / "backups" / current.name / "manifest.json"
    return (
        f"{reason}，已拒绝直接回滚切换。\n"
        "离线恢复指引（切勿直接覆盖现库）：\n"
        f"  1. 先运行 bugpilot stop 停止全部服务，并另行完整备份当前 {root / DATABASE}、attachments、certs 与配置。\n"
        f"  2. 在隔离副本核对升级前快照 {backup} 与清单 {manifest} 的 SHA-256 摘要，并执行 PRAGMA integrity_check 与 PRAGMA foreign_key_check。\n"
        f"  3. 用上一版本 {previous} 在隔离目录核验数据无误后，再按 docs/INSTALL.md 的离线恢复流程处理。"
    )


def _version_tuple(version_str):
    if not isinstance(version_str, str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+", version_str
    ):
        raise InstallError(f"无法解析版本号：{version_str!r}")
    return tuple(map(int, version_str.split(".")))


def rollback(root, targets, agents, *, services=None, dry_run=False):
    """Switch `current` back to the previous release recorded in backups/<current>/manifest.json.

    Permits instant same-schema rollback when `previous` exists, schema matches, and
    `previous >= db_min_version`. Rejects cross-schema downgrades with offline restore guidance.
    """
    current = current_release(root)
    if not current:
        raise InstallError("未找到当前已安装版本，无法执行回滚。")
    installed_identity(root, current)

    backups = root / "backups"
    folder = backups / current.name
    manifest_path = folder / "manifest.json"
    if (
        backups.is_symlink()
        or folder.is_symlink()
        or not folder.is_dir()
        or folder.resolve() != root.resolve() / "backups" / current.name
        or not present(manifest_path)
    ):
        raise InstallError(
            f"未找到当前版本的升级备份清单（{manifest_path}），无法定位上一版本。"
        )
    try:
        state = json.loads(regular_bytes(manifest_path))
    except (ValueError, UnicodeDecodeError) as exc:
        raise InstallError(f"升级清单格式无效：{manifest_path}") from exc
    if not isinstance(state, dict):
        raise InstallError(f"升级清单内容无效：{manifest_path}")
    prev_name = state.get("previous")
    if (
        state.get("candidate") != current.name
        or not isinstance(prev_name, str)
        or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-[\w-]+", prev_name)
        or prev_name == current.name
    ):
        raise InstallError("升级清单中的版本记录不匹配或无效，拒绝回滚。")

    previous = root / "versions" / prev_name
    if previous.is_symlink() or not previous.is_dir():
        raise InstallError(f"无法回滚：上一版本目录不存在或无效（{previous}）。")
    prev_version = installed_identity(root, previous)
    prev_schema = release_constant(previous, "db.py", "SCHEMA_VERSION", legacy=True)

    from_schema = state.get("from_schema")
    to_schema = state.get("to_schema")
    has_db = database_present(root)

    def check_schema_compat(conn):
        live_schema = database_identity(conn, current)
        db_min_row = conn.execute(
            "SELECT value FROM settings WHERE key='db_min_version'"
        ).fetchone()
        db_min = db_min_row[0] if db_min_row else ""
        if (
            prev_schema <= 0
            or from_schema != to_schema
            or live_schema != from_schema
            or live_schema != prev_schema
        ):
            raise InstallError(
                _offline_restore_guidance(
                    root,
                    current,
                    previous,
                    f"数据库 Schema 不兼容（当前库版本 {live_schema}，升级前 {from_schema}，目标版本 {prev_name} 要求 {prev_schema}）",
                )
            )
        prev_min = release_constant(previous, "db.py", "SCHEMA_MIN_VERSION")
        if not db_min or _version_tuple(prev_version) < _version_tuple(db_min):
            raise InstallError(
                _offline_restore_guidance(
                    root,
                    current,
                    previous,
                    f"目标版本 {prev_version} 低于数据库最低兼容版本 db_min_version={db_min or '未知'}",
                )
            )
        if prev_min != db_min:
            raise InstallError(
                _offline_restore_guidance(
                    root,
                    current,
                    previous,
                    f"目标版本声明的最低兼容版本（{prev_min}）与当前数据库要求（{db_min}）不一致",
                )
            )

    if has_db:
        with closing(
            sqlite3.connect((root / DATABASE).as_uri() + "?mode=ro", uri=True)
        ) as conn:
            check_schema_compat(conn)
    else:
        if (
            prev_schema <= 0
            or from_schema != to_schema
            or (isinstance(from_schema, int) and from_schema != prev_schema)
        ):
            raise InstallError(
                _offline_restore_guidance(
                    root,
                    current,
                    previous,
                    f"跨 Schema 升级（{from_schema} -> {to_schema}）不支持直接回滚",
                )
            )
        min_ver = state.get("minimum_version")
        if isinstance(min_ver, str) and min_ver:
            if _version_tuple(prev_version) < _version_tuple(min_ver):
                raise InstallError(
                    _offline_restore_guidance(
                        root,
                        current,
                        previous,
                        f"目标版本 {prev_version} 低于升级清单最低兼容版本 {min_ver}",
                    )
                )

    use_services = (agents is not None) if services is None else bool(services)
    if state.get("services") is not None and bool(state["services"]) != use_services:
        raise InstallError(
            "回滚的服务模式与原安装方式不匹配，请确认是否需要加或去掉 --no-services。"
        )
    active_targets = targets if use_services else {"bugpilot": targets["bugpilot"]}
    snapshots = owned_files(current, active_targets)
    hashes = state.get("hashes") if isinstance(state.get("hashes"), dict) else {}
    old_contents = {}
    for key in active_targets:
        template = previous / ".install" / key
        if not present(template):
            raise InstallError(f"上一版本缺少受管安装模板：{template}")
        data = regular_bytes(template)
        if key in hashes and hashlib.sha256(data).hexdigest() != hashes[key]:
            raise InstallError(f"上一版本的安装模板校验失败：{key}")
        old_contents[key] = data

    caddy_digest = state.get("caddy")
    if caddy_digest:
        saved_caddy = folder / "Caddyfile"
        if not present(saved_caddy) or checksum(saved_caddy) != caddy_digest:
            raise InstallError("上一版本的 Caddy 配置备份校验失败。")
        prev_caddy = regular_bytes(saved_caddy)
    elif present(previous / "Caddyfile"):
        prev_caddy = regular_bytes(previous / "Caddyfile")
    else:
        prev_caddy = None

    if dry_run:
        print(
            f"Would rollback BugPilot from {current.name} to {previous.name} "
            f"at {root} (DB schema {from_schema}, compatible)"
        )
        return previous

    check_preview_jobs(root)
    live = root / CADDYFILE
    before_caddy = regular_bytes(live) if present(live) else None
    loaded = agents.loaded(snapshots) if agents else []
    stopped = []
    started = []
    changed = []
    switched = False
    configured = False
    db_updated = False
    conn = None

    try:
        if agents:
            for label in reversed(loaded):
                agents.stop(label)
                stopped.append(label)
        if has_db:
            conn = sqlite3.connect((root / DATABASE).as_uri() + "?mode=rw", uri=True)
            conn.execute("BEGIN IMMEDIATE")
            verify_database(conn)
            check_schema_compat(conn)
        for key, content in old_contents.items():
            mode = (
                0o700
                if key == "bugpilot" or key in SERVICE_WRAPPERS.values()
                else 0o600
            )
            atomic_write(active_targets[key], content, mode)
            changed.append(key)
        if prev_caddy is not None:
            atomic_write(live, prev_caddy)
            configured = True
        atomic_link(root / "current", previous.relative_to(root))
        switched = True
        if has_db and conn is not None:
            conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES('db_release', ?)",
                (previous.name,),
            )
            conn.commit()
            db_updated = True
            conn.close()
            conn = None
        if agents:
            for label in LABELS:
                agents.start(label)
                started.append(label)
            wait_for_services(
                root / CADDY_CERT,
                exported(previous, "BUGPILOT_LAN_IP") or None,
                lan_port=int(
                    exported(previous, "BUGPILOT_LAN_PORT") or DEFAULT_LAN_PORT
                ),
                api_port=int(
                    exported(previous, "BUGPILOT_API_PORT") or DEFAULT_API_PORT
                ),
                external_port=int(
                    exported(previous, "BUGPILOT_EXTERNAL_PORT")
                    or DEFAULT_EXTERNAL_PORT
                ),
                expected_release=previous.name,
            )
    except (Exception, KeyboardInterrupt):
        if conn is not None:
            try:
                conn.rollback()
            finally:
                conn.close()
        errors = []

        def undo(op, *op_args, **op_kwargs):
            try:
                op(*op_args, **op_kwargs)
            except (Exception, KeyboardInterrupt):
                errors.append(getattr(op, "__name__", "step"))

        if agents:
            for label in reversed(started):
                undo(agents.stop, label)
        if db_updated and has_db:

            def restore_db_release():
                with closing(
                    sqlite3.connect((root / DATABASE).as_uri() + "?mode=rw", uri=True)
                ) as restore_conn:
                    restore_conn.execute("BEGIN IMMEDIATE")
                    restore_conn.execute(
                        "INSERT OR REPLACE INTO settings(key, value) VALUES('db_release', ?)",
                        (current.name,),
                    )
                    restore_conn.commit()

            undo(restore_db_release)
        if switched:
            undo(atomic_link, root / "current", current.relative_to(root))
        if configured:
            if before_caddy is None:
                undo(live.unlink, missing_ok=True)
            else:
                undo(atomic_write, live, before_caddy)
        for key in reversed(changed):
            if key in snapshots:
                undo(atomic_write, active_targets[key], *snapshots[key])
            else:
                undo(active_targets[key].unlink, missing_ok=True)
        if agents and not errors:
            for label in reversed(stopped):
                undo(agents.start, label)
        if errors:
            print(
                f"Automatic rollback recovery incomplete ({', '.join(errors)}); "
                "inspect BugPilot's current link, services and logs.",
                file=sys.stderr,
            )
        raise

    print(f"已将 BugPilot 从 {current.name} 回滚至 {previous.name}，数据库保留现状。")
    return previous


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
    guard = None

    def probe_services():
        wait_for_services(
            root / CADDY_CERT,
            ip,
            lan_port=lan_port,
            api_port=api_port,
            external_port=external_port,
            expected_release=release.name if guard else None,
        )

    try:
        if previous and database_present(root):
            guard = sqlite3.connect((root / DATABASE).as_uri() + "?mode=rw", uri=True)
            state = prepare_upgrade(
                root,
                previous,
                release,
                snapshots,
                loaded,
                agents is not None,
                before,
                guard,
            )
            digest = state["sha256"]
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
            probe_services()
            if previous:
                probe_upgrade_sandbox(root, release)
        if guard:
            if checksum(root / "backups" / release.name / DATABASE) != digest:
                raise InstallError("数据库备份校验失败。")
            guard.rollback()
            migrate(release, root, digest)
            guard.execute("BEGIN IMMEDIATE")
            database_identity(guard, release)
            if agents:
                probe_services()
            (root / UPGRADE).unlink()
    except (Exception, KeyboardInterrupt) as failure:
        if guard:
            guard.close()
            if present(root / UPGRADE):
                try:
                    recover_upgrade(root, targets, agents)
                except (Exception, KeyboardInterrupt) as exc:
                    raise InstallError(
                        f"自动恢复未完成，保留现场。{exc} 请检查 {root / UPGRADE}、"
                        "backups、current 和服务日志，勿覆盖数据库或手动切换版本。"
                    ) from exc
            elif current_release(root) != release:
                shutil.rmtree(release)
            raise
        errors = []

        def recover(operation, *args, **kwargs):
            try:
                operation(*args, **kwargs)
            except (Exception, KeyboardInterrupt):
                errors.append(operation.__name__)

        for label in reversed(started):
            recover(agents.stop, label)
        if switched and present(root / DATABASE):
            # An initial service may already have created a database bound to
            # this release. Removing current would leave it without an owner.
            raise InstallError(
                f"{failure} 新程序已生成数据库，已保留 current、程序和配置。"
                "请检查服务状态与日志，排除故障后使用原命令重试。"
            ) from failure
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
        if not errors:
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
    finally:
        if guard:
            guard.close()
    refresh_qr(targets["bugpilot"])
    if guard:
        prune_upgrade_backups(root, state)


def check_linux_host(source):
    path = source / "src/bugpilot/host.py"
    if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
        raise InstallError("拒绝加载重定向的宿主机检测模块")
    status = runpy.run_path(str(path))["probe_host"]()
    if not status.supported:
        raise InstallError(status.reason)
    return Path(status.default_data_home)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=(
            "install",
            "upgrade",
            "rollback",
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
        help="show planned paths and preflight results without creating files or changing services",
    )
    parser.add_argument(
        "--no-services",
        action="store_true",
        help="install the CLI without registering services (isolated testing)",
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
    if sys.platform not in ("darwin", "linux") or os.getuid() == 0:
        raise InstallError(
            "请在 macOS 桌面或 Linux systemd 用户会话运行安装器（不要使用 sudo / root）。"
        )
    if sys.version_info[:2] != (3, 13):
        raise InstallError(
            f"当前 Python 版本为 {sys.version_info[0]}.{sys.version_info[1]}，"
            "安装器需要 Python 3.13（可用 `brew install python@3.13`、`pyenv install 3.13.13` "
            "或 `uv python install 3.13` 准备后运行 `python3.13 scripts/install.py`；"
            "requires Python 3.13）。"
        )
    user = Path.home()
    default_root = user / "Library/Application Support/BugPilot"
    if LINUX:
        xdg = Path(os.environ.get("XDG_DATA_HOME", ""))
        default_root = (
            xdg if xdg.is_absolute() else user / ".local/share"
        ) / "bugpilot"
        if args.action not in ("stop", "uninstall-services"):
            default_root = check_linux_host(SOURCE)
    root = Path(os.environ.get("BUGPILOT_HOME", str(default_root))).expanduser()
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
    if LINUX:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or user / ".config")
        plists = {
            label: config / "systemd/user" / f"{label}.service" for label in LABELS
        }
        manager = SystemdUser
    else:
        plists = {
            label: user / f"Library/LaunchAgents/{label}.plist" for label in LABELS
        }
        manager = LaunchAgents
    targets = {"bugpilot": wrapper, **service_bins, **plists}
    service_targets = {**service_bins, **plists}
    if present(root / UPGRADE):
        if args.dry_run or args.action not in ("install", "upgrade"):
            raise InstallError(
                "检测到未完成的升级。请使用同一目录及服务选项重新执行原安装或升级命令检查恢复。"
            )
        with installation_lock(root), idle_worker(root):
            try:
                recovered = recover_upgrade(
                    root, targets, None if args.no_services else manager(plists)
                )
            except (Exception, KeyboardInterrupt) as exc:
                raise InstallError(
                    f"自动恢复未完成，保留现场。{exc} 请检查 {root / UPGRADE}、"
                    "backups、current 和服务日志，勿覆盖数据库或手动切换版本。"
                ) from exc
            if recovered:
                prune_upgrade_backups(root, recovered)
        print("本次仅处理上一次中断的升级，请核对当前版本和服务。")
        return
    if args.action == "rollback":
        if not (root / ".installed-by-bugpilot").is_file():
            raise InstallError(f"No managed installation at {root}.")
        if args.dry_run:
            rollback(
                root,
                targets,
                None,
                services=not args.no_services,
                dry_run=True,
            )
            return
        with installation_lock(root), idle_worker(root):
            rollback(
                root,
                targets,
                None if args.no_services else manager(plists),
                services=not args.no_services,
            )
        return
    starting = args.action in ("start", "restart", "rebind")
    if starting or args.action in ("stop", "uninstall-services"):
        if args.dry_run:
            print(f"Would {args.action} for {root}: {', '.join(LABELS)}")
            return
        if not (root / ".installed-by-bugpilot").is_file():
            raise InstallError(f"No managed installation at {root}.")
        with installation_lock(root):
            release = current_release(root)
            if present(root / UPGRADE):
                raise InstallError("未完成的升级需要先恢复。")
            check_existing_database(root, release)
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
            moved = None
            if starting:
                lan_port, api_port, external_port = resolve_ports(release)
                path = managed_path(release)
                moved = rebind(
                    root,
                    release,
                    wrapper,
                    path,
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
                        path,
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
            agents = manager(plists)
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
                    if LINUX:
                        agents._run("daemon-reload")
        if starting:
            print("BugPilot services are ready.")
        else:
            print(f"BugPilot services stopped; data retained at {root}.")
        return

    version = validate_payload(SOURCE)
    if previous:
        old_version = installed_identity(root, previous)
        if tuple(map(int, version.split("."))) < tuple(
            map(int, old_version.split("."))
        ):
            raise InstallError(
                f"Refusing downgrade from {old_version} to {version}. Check the release and recovery instructions."
            )
    elif database_present(root):
        raise InstallError(
            "数据库已存在但没有可核对的现有程序，请检查 current 和升级记录。"
        )
    saved = managed_path(previous) if previous and not args.refresh_path else None
    path = saved if saved is not None else runtime_path(user)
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

    def preflight_ports(loaded):
        check_free_ports(
            ip,
            loaded,
            previous=previous,
            lan_port=lan_port,
            api_port=api_port,
            external_port=external_port,
        )

    if args.dry_run:
        print(
            f"Would {args.action} BugPilot {version} into {root}\nCLI: {wrapper}\n"
            f"{'Linux' if LINUX else 'macOS'} {platform.machine()} · Python {platform.python_version()} · PATH 来源为{'原受管配置' if saved else '当前终端和已安装工具'}\n"
            f"Caddy: {caddy}\n"
            f"Ports: LAN HTTPS {lan_port}, API {api_port}, External {external_port}"
        )
        print(
            f"{'systemd --user' if LINUX else 'LaunchAgents'}: {'skipped' if args.no_services else ', '.join(LABELS)}"
        )
        if not args.no_services:
            try:
                loaded = (
                    manager(plists).loaded(owned_files(previous, targets))
                    if previous or LINUX
                    else []
                )
                preflight_ports(loaded)
            except InstallError as exc:
                # A dry run can describe a future address, even before the Mac
                # joins that network. Real activation always enforces the check.
                print(f"端口或服务预检未通过，请在安装前处理。{exc}")
            else:
                print("端口预检通过，实际安装时将再次检查。")
    else:
        caddy_env = caddy_environment(root, path)
        with installation_lock(root), ExitStack() as switching:
            if (
                previous != current_release(root)
                or present(root / UPGRADE)
                or (previous and installed_identity(root, previous) != old_version)
            ):
                raise InstallError(
                    "Installation changed during preparation; retry the upgrade."
                )
            # Stage may run pip for minutes. Let the serving release finish
            # requests instead of queuing detached old workers behind our lock.
            with idle_worker(root):
                check_existing_database(root, previous)
                check_preview_jobs(root)
            snapshots = owned_files(previous, targets)
            if args.no_services and any(key in snapshots for key in service_targets):
                raise InstallError(
                    "Use uninstall-services before installing without services over a service installation."
                )
            agents = None if args.no_services else manager(plists)
            loaded = [] if agents is None else agents.loaded(snapshots)
            if agents:
                preflight_ports(loaded)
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
                switching.enter_context(idle_worker(root))
                if (
                    release_version(release) != version
                    or previous != current_release(root)
                    or present(root / UPGRADE)
                    or (previous and installed_identity(root, previous) != old_version)
                    or owned_files(previous, targets) != snapshots
                    or (agents and agents.loaded(snapshots) != loaded)
                ):
                    raise InstallError("准备期间安装内容已变更，请重新核对版本和配置。")
                check_existing_database(root, previous)
                check_preview_jobs(root)
                if agents:
                    preflight_ports(loaded)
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
    except (InstallError, OSError, ValueError, sqlite3.Error) as exc:
        sys.exit(f"BugPilot: {exc}")
    except KeyboardInterrupt:
        sys.exit("BugPilot: interrupted.")
