"""One-shot downloads for Linux guide verification. No package manager runs here."""

import base64
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import tempfile
import time

from . import db

_NPM = "registry.npmjs.org"
_PYPI = "pypi.org"
_FILES = "files.pythonhosted.org"
_MAX_FILE = 64 * 1024 * 1024
_MAX_TOTAL = 512 * 1024 * 1024
_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9._-]{0,149}"
_VERSION = r"[0-9][a-zA-Z0-9.+-]{0,63}"
_TARBALL = re.compile(rf"/(?:@{_NAME}/)?({_NAME})/-/\1-({_VERSION})\.tgz")
_METADATA = re.compile(rf"/pypi/{_NAME}/{_VERSION}/json")
_WHEEL = re.compile(
    r"/packages/[a-f0-9]{2}/[a-f0-9]{2}/[a-f0-9]{60}/([a-zA-Z0-9_.+-]{1,240}\.whl)"
)


def _read(host, path, limit, deadline):
    """Only a fixed registry GET. Pin the checked address, retain TLS host verification."""
    allowed = {_NPM: _TARBALL, _PYPI: _METADATA, _FILES: _WHEEL}
    if host not in allowed or not allowed[host].fullmatch(path):
        raise ValueError("拒绝非官方依赖地址")
    if time.monotonic() >= deadline:
        raise ValueError("依赖下载超时")
    records = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    addresses = [ipaddress.IPv4Address(r[4][0]) for r in records]
    if not addresses or any(not ip.is_global or ip.is_multicast for ip in addresses):
        raise ValueError(f"{host} 解析到非公网地址，请检查 DNS 或代理设置")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations("/etc/ssl/certs/ca-certificates.crt")
    for attempt in range(3):
        try:
            address = addresses[attempt % len(addresses)]
            return _get(context, host, address, path, limit, deadline)
        except (
            ConnectionResetError,
            ssl.SSLEOFError,
            TimeoutError,
            http.client.RemoteDisconnected,
        ):
            if attempt == 2 or time.monotonic() >= deadline:
                raise


def _get(context, host, address, path, limit, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("依赖下载超时")
    conn = http.client.HTTPSConnection(host, context=context)
    # Never reconnect by hostname after the numeric address has been checked.
    conn.auto_open = False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(min(15, remaining))
            sock.connect((str(address), 443))
            conn.sock = context.wrap_socket(sock, server_hostname=host)
            conn.request("GET", path, headers={"User-Agent": "BugPilot-Dependencies"})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError(
                        f"{host} 返回 HTTP {response.status}，不跟随重定向"
                    )
                data = bytearray()
                while chunk := response.read1(65536):
                    if time.monotonic() >= deadline:
                        raise ValueError("依赖下载超时")
                    if len(data) + len(chunk) > limit:
                        raise ValueError("依赖下载超过大小限制")
                    data.extend(chunk)
                return data
    finally:
        conn.close()


def _npm_packages(raw):
    lock = json.loads(raw)
    if (
        not isinstance(lock, dict)
        or lock.get("lockfileVersion") not in (2, 3)
        or not isinstance(lock.get("packages"), dict)
    ):
        raise ValueError("需要 npm v2/v3 的 package-lock.json")
    for location, entry in lock["packages"].items():
        if not location:
            continue
        if not isinstance(entry, dict):
            raise ValueError("无效的 npm 锁文件")
        url, integrity = entry.get("resolved"), entry.get("integrity")
        if not isinstance(url, str) or not url.startswith(f"https://{_NPM}/"):
            raise ValueError("只允许 npm 官方仓库的 HTTPS tarball")
        path = url[len(f"https://{_NPM}") :]
        match = _TARBALL.fullmatch(path)
        if (
            not match
            or match[2] != entry.get("version")
            or not isinstance(integrity, str)
            or not re.fullmatch(r"sha512-[a-zA-Z0-9+/]{86}==", integrity)
        ):
            raise ValueError("npm 包地址、版本或 SHA-512 完整性信息无效")
        yield path, base64.b64decode(integrity[7:], validate=True).hex()


def _pins(raw):
    for line in raw.decode("utf-8").replace("\\\n", " ").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        pin = re.fullmatch(
            rf"({_NAME})(?:\[{_NAME}(?:,{_NAME})*\])?==({_VERSION})((?:\s+--hash=sha256:[0-9a-f]{{64}})*)",
            line,
        )
        if not pin:
            raise ValueError(
                "Python 依赖必须逐行固定为 name==version，可附 --hash=sha256:…，不支持外部引用"
            )
        yield (
            re.sub(r"[-_.]+", "-", pin[1]).lower(),
            pin[2],
            set(re.findall("[0-9a-f]{64}", pin[3])),
        )


def _wheel(data, name, version, hashes):
    # Use pip's own interpreter/platform tags. Do not import the project's Python.
    from pip._vendor.packaging.tags import sys_tags
    from pip._vendor.packaging.utils import canonicalize_name, parse_wheel_filename
    from pip._vendor.packaging.version import Version

    ranks = {tag: n for n, tag in enumerate(sys_tags())}
    choices = []
    for file in data["urls"]:
        if file.get("yanked") or file.get("packagetype") != "bdist_wheel":
            continue
        url = file["url"]
        path = url.removeprefix(f"https://{_FILES}")
        match = _WHEEL.fullmatch(path)
        digest = file["digests"]["sha256"]
        if (
            not url.startswith(f"https://{_FILES}/")
            or not match
            or match[1] != file["filename"]
            or not re.fullmatch("[a-f0-9]{64}", digest)
        ):
            raise ValueError("PyPI wheel 地址或摘要无效")
        package, release, _, tags = parse_wheel_filename(match[1])
        if canonicalize_name(package) != name or release != Version(version):
            raise ValueError("PyPI wheel 与指定包或版本不符")
        if hashes and digest not in hashes:
            continue
        if supported := tags & ranks.keys():
            choices.append((min(ranks[t] for t in supported), path, digest))
    if not choices:
        raise ValueError("没有匹配版本、平台和哈希的 PyPI wheel，不下载源码包")
    return min(choices)[1:]


def _root(repo):
    return (
        db.home().resolve()
        / "linux-deps"
        / hashlib.sha256(os.fsencode(repo.resolve())).hexdigest()
    )


def mounts(repos):
    """Read-only wheels from previous explicit approvals, including in later repairs."""
    args, links = [], []
    for index, repo in enumerate(repos):
        directory = _root(repo) / "wheels"
        if directory.resolve() != directory:
            raise ValueError("拒绝重定向的依赖缓存")
        if directory.is_dir():
            dest = f"/run/bugpilot-wheels/{index}"
            args.extend(["--ro-bind", str(directory), dest])
            links.append(dest)
    if links:
        args.extend(["--setenv", "PIP_FIND_LINKS", " ".join(links)])
    return args


def fetch(snapshot, repo, files, session, deadline):
    """Only consume regular files from the extracted, immutable baseline before execution."""
    if sys.platform != "linux":
        raise ValueError("--fetch-deps 仅用于 Linux 沙箱")
    if len(files) > 16:
        raise ValueError("单次最多预取 16 份依赖清单")
    npm, python = {}, []
    for filename in files:
        path = snapshot / filename
        if (
            Path(filename).is_absolute()
            or ".." in Path(filename).parts
            or not path.is_relative_to(snapshot)
            or path.resolve() != path
            or not path.is_file()
            or path.stat().st_size > 8 * 1024 * 1024
        ):
            raise ValueError("请指定主分支快照内的常规依赖清单相对路径")
        if path.name == "package-lock.json":
            for url, digest in _npm_packages(path.read_bytes()):
                if npm.setdefault(url, digest) != digest:
                    raise ValueError("同一个 npm 包存在冲突的摘要")
        elif re.fullmatch(
            r"requirements(?:[-_.][a-zA-Z0-9_-]+)?\.(txt|lock)", path.name
        ):
            python.extend(_pins(path.read_bytes()))
        else:
            raise ValueError(
                "仅支持 package-lock.json 和固定版本的 requirements*.txt 或 .lock"
            )
    if len(npm) + len(python) > 1500:
        raise ValueError("单次预取的依赖数量过多")

    root = _root(repo)
    if root.resolve() != root or (root / "wheels").resolve() != root / "wheels":
        raise ValueError("拒绝重定向的依赖缓存")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    total = 0

    def download(host, path, limit):
        nonlocal total
        data = _read(host, path, min(limit, _MAX_TOTAL - total), deadline)
        total += len(data)
        return data

    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp)
        artifacts = []
        for path, digest in npm.items():
            artifacts.append((_NPM, path, "sha512", digest, root / (digest + ".tgz")))
        for name, version, hashes in python:
            metadata = json.loads(
                download(_PYPI, f"/pypi/{name}/{version}/json", 4 * 1024 * 1024)
            )
            path, digest = _wheel(metadata, name, version, hashes)
            artifacts.append(
                (_FILES, path, "sha256", digest, root / "wheels" / Path(path).name)
            )
        pending = {}
        for host, path, algorithm, digest, target in artifacts:
            if target.is_symlink():
                raise ValueError("拒绝重定向的依赖文件")
            if target.is_file():
                with target.open("rb") as stream:
                    if hashlib.file_digest(stream, algorithm).hexdigest() == digest:
                        continue
            payload = download(host, path, _MAX_FILE)
            if hashlib.new(algorithm, payload).hexdigest() != digest:
                raise ValueError("依赖完整性校验失败，未运行项目命令")
            staged = stage / target.name
            staged.write_bytes(payload)
            pending[target] = staged
        for target, staged in pending.items():
            target.parent.mkdir(mode=0o700, exist_ok=True)
            staged.replace(target)
    if npm:
        tarballs = session / "tarballs"
        tarballs.mkdir(mode=0o700)
        for digest in set(npm.values()):
            name = digest + ".tgz"
            (tarballs / name).write_bytes((root / name).read_bytes())
    return {"npm": len(npm), "wheels": len(python)}
