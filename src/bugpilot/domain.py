"""Managed custom LAN domain with real Let's Encrypt HTTPS certificates (ACME DNS-01).

Supports Aliyun DNS (Alidns V3 ACS3-HMAC-SHA256) and Cloudflare DNS without extra
third-party dependencies beyond the existing `cryptography` and `httpx` packages.
Credentials live in `BUGPILOT_HOME/domain.toml` (0600) and certificates live in
`BUGPILOT_HOME/certs/lan-domain/` (0700). Never writes to business repositories.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import fcntl
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
import tomllib
from typing import Callable, Literal
from urllib.parse import quote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.x509.oid import NameOID
import httpx

from . import db

LETSENCRYPT_DIRECTORY = "https://acme-v02.api.letsencrypt.org/directory"
ALIYUN_ENDPOINT = "https://alidns.aliyuncs.com"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
RENEW_BEFORE_DAYS = 30
RETRY_BACKOFF_SECONDS = 6 * 3600
ALIYUN_DEFAULT_TTL = 600
CLOUDFLARE_DEFAULT_TTL = 60
MAX_CERT_BYTES = 128 * 1024
EPHEMERAL_KEEP_COUNT = 3
EPHEMERAL_MAX_AGE_SECONDS = 7 * 86400
DEFAULT_FALLBACK_PREFIX = "lan"

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
_MAC_RE = re.compile(r"^[0-9a-fA-F]{1,2}(?:[:-][0-9a-fA-F]{1,2}){5}$")
_ARP_MAC_RE = re.compile(r"\bat\s+([0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5})\b")
_SAFE_TOKEN_RE = re.compile(r"^[!-~]{8,256}$")
_ZONE_ID_RE = re.compile(r"^[a-fA-F0-9]{32}$")
_EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+(?:\.[\w-]+)+$")
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

ProviderName = Literal["aliyun", "cloudflare"]


class DomainError(RuntimeError):
    """User-facing error raised during custom LAN domain DNS or ACME operations."""


@dataclass(frozen=True)
class DomainConfig:
    provider: ProviderName
    hostname: str
    zone_name: str = ""
    zone_id: str = ""
    access_key_id: str = ""
    access_key_secret: str = ""
    api_token: str = ""
    acme_email: str = ""
    wildcard: bool = False
    aliases: tuple[tuple[str, str], ...] = ()
    fallback_prefix: str = DEFAULT_FALLBACK_PREFIX

    def __post_init__(self) -> None:
        raw_aliases = self.aliases
        if isinstance(raw_aliases, dict):
            normalized = tuple(sorted((str(k), str(v)) for k, v in raw_aliases.items()))
            object.__setattr__(self, "aliases", normalized)

    def alias_map(self) -> dict[str, str]:
        return dict(self.aliases)


@dataclass(frozen=True)
class CertInfo:
    hostname: str
    cert_path: Path
    key_path: Path
    issuer: str
    not_before: str
    not_after: str
    days_left: int
    valid: bool
    wildcard: bool = False


@dataclass(frozen=True)
class SyncResult:
    ip: str
    active_hostname: str
    base_hostname: str
    alias_hostname: str = ""
    ephemeral_hostname: str = ""
    used_ephemeral: bool = False
    alias_changed: bool = False
    cleaned_hosts: tuple[str, ...] = ()
    gateway_mac: str = ""


@dataclass(frozen=True)
class NetworkIdentity:
    ip: str
    interface: str = ""
    gateway_ip: str = ""
    gateway_mac: str = ""


def config_path(home: Path | None = None) -> Path:
    return (home or db.home()) / "domain.toml"


def cert_dir(home: Path | None = None) -> Path:
    return (home or db.home()) / "certs" / "lan-domain"


def fullchain_path(home: Path | None = None) -> Path:
    return cert_dir(home) / "fullchain.pem"


def privkey_path(home: Path | None = None) -> Path:
    return cert_dir(home) / "privkey.pem"


def account_key_path(home: Path | None = None) -> Path:
    return cert_dir(home) / "account.key"


def state_path(home: Path | None = None) -> Path:
    return cert_dir(home) / "state.json"


def _lock_path(home: Path | None = None) -> Path:
    return (home or db.home()) / "domain.lock"


def normalize_hostname(raw: str) -> str:
    value = raw.strip().lower()
    if value.startswith(("https://", "http://")):
        value = urlsplit(value).hostname or ""
    value = value.strip().rstrip(".")
    if not value or len(value) > 253 or "." not in value:
        raise DomainError("请输入有效的完整域名（例如 bugpilotlan.example.com）")
    if value.endswith(".local") or value == "localhost":
        raise DomainError(
            "公网受信任证书不支持 .local 或 localhost，请填写自有公网域名"
        )
    try:
        ipaddress.ip_address(value)
        raise DomainError("公网受信任证书需要域名，不能填写纯 IP 地址")
    except ValueError:
        pass
    parts = value.split(".")
    if len(parts) < 2 or not all(_LABEL_RE.fullmatch(part) for part in parts):
        raise DomainError("域名格式无效，仅允许小写字母、数字、连字符和点号")
    return value


def normalize_fallback_prefix(raw: str) -> str:
    value = (raw or DEFAULT_FALLBACK_PREFIX).strip().lower()
    if not _PREFIX_RE.fullmatch(value):
        raise DomainError(
            "递增代号前缀无效（须为小写字母开头、1-16 位字母/数字/连字符，例如 lan）"
        )
    return value


def normalize_cidr(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise DomainError("请提供私有 IPv4 或网段（例如 192.168.31.0/24）")
    try:
        if "/" in text:
            net = ipaddress.IPv4Network(text, strict=False)
        else:
            addr = ipaddress.IPv4Address(text)
            net = ipaddress.IPv4Network(f"{addr}/24", strict=False)
    except ValueError:
        raise DomainError(f"无效的 IPv4 网段：{raw}（示例：192.168.31.0/24）") from None
    if net.prefixlen < 8 or not any(
        net.subnet_of(private) for private in db.PRIVATE_LAN
    ):
        raise DomainError(f"网段必须属于 RFC 1918 私有局域网范围：{raw}")
    return str(net)


def normalize_alias(raw: str, *, fallback_prefix: str = DEFAULT_FALLBACK_PREFIX) -> str:
    value = raw.strip().lower().strip(".")
    if not value or not _LABEL_RE.fullmatch(value):
        raise DomainError(
            "别名仅允许单级子域标签（小写字母、数字和连字符，例如 office、home）"
        )
    prefix = normalize_fallback_prefix(fallback_prefix)
    if re.fullmatch(rf"{re.escape(prefix)}\d+", value):
        raise DomainError(
            f"别名 {value} 与自动递增代号（{prefix}1、{prefix}2…）冲突，请改用其他名称"
        )
    return value


def normalize_gateway_mac(raw: str) -> str:
    """Normalize a router gateway MAC (with or without `gw:` prefix) to `gw:xx:xx:xx:xx:xx:xx`."""
    text = raw.strip().lower()
    if text.startswith("gw:"):
        text = text[3:].strip()
    if not _MAC_RE.fullmatch(text):
        raise DomainError(f"无效的路由器网关 MAC：{raw}")
    sep = ":" if ":" in text else "-"
    octets = [f"{int(part, 16):02x}" for part in text.split(sep)]
    return "gw:" + ":".join(octets)


def is_gateway_key(raw: str) -> bool:
    text = raw.strip().lower()
    if text.startswith("gw:"):
        return bool(_MAC_RE.fullmatch(text[3:].strip()))
    return bool(_MAC_RE.fullmatch(text))


def normalize_alias_key(raw: str) -> str:
    """Normalize either a gateway MAC fingerprint (`gw:aa:bb:...`) or a private IPv4 CIDR."""
    if is_gateway_key(raw):
        return normalize_gateway_mac(raw)
    return normalize_cidr(raw)


def _is_private_ipv4(raw: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(raw.strip())
    except ValueError:
        return False
    return any(addr in net for net in db.PRIVATE_LAN)


def _run_probe(cmd: list[str], *, timeout: float = 2.0) -> str:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def _arp_gateway_mac(gateway_ip: str) -> str:
    if not _is_private_ipv4(gateway_ip):
        return ""
    out = _run_probe(["/usr/sbin/arp", "-n", gateway_ip])
    if not out or "incomplete" in out.lower():
        return ""
    match = _ARP_MAC_RE.search(out)
    if not match:
        return ""
    try:
        return normalize_gateway_mac(match.group(1))
    except DomainError:
        return ""


def detect_live_network(target_ip: str = "") -> NetworkIdentity | None:
    """Detect current physical LAN IPv4, router gateway IP and gateway MAC on macOS.

    Works even when a VPN/TUN proxy hijacks the global default route or two routers share
    the same private subnet (e.g. two Xiaomi routers both using 192.168.31.0/24).
    """
    want_ip = target_ip.strip()
    if sys.platform != "darwin":
        ip = want_ip or db.lan_ip()
        return NetworkIdentity(ip=ip) if _is_private_ipv4(ip) else None

    route_out = _run_probe(["/sbin/route", "-n", "get", "default"])
    default_iface = ""
    default_gw = ""
    for line in route_out.splitlines():
        key, _, val = line.partition(":")
        k = key.strip().lower()
        v = val.strip()
        if k == "interface":
            default_iface = v
        elif k == "gateway":
            default_gw = v

    candidates: list[str] = []
    if default_iface and not default_iface.startswith(
        ("utun", "ppp", "lo", "awdl", "llw")
    ):
        candidates.append(default_iface)
    iface_list = _run_probe(["/sbin/ifconfig", "-l"]).split()
    for name in iface_list:
        if name.startswith("en") and name not in candidates:
            candidates.append(name)

    matched_fallback: NetworkIdentity | None = None
    for iface in candidates:
        iface_ip = _run_probe(["/usr/sbin/ipconfig", "getifaddr", iface])
        if not _is_private_ipv4(iface_ip):
            continue
        if want_ip and iface_ip != want_ip:
            continue
        gw_ip = (
            default_gw
            if iface == default_iface and _is_private_ipv4(default_gw)
            else ""
        )
        if not gw_ip:
            opt_gw = _run_probe(["/usr/sbin/ipconfig", "getoption", iface, "router"])
            if _is_private_ipv4(opt_gw):
                gw_ip = opt_gw
        gw_mac = _arp_gateway_mac(gw_ip) if gw_ip else ""
        ident = NetworkIdentity(
            ip=iface_ip,
            interface=iface,
            gateway_ip=gw_ip,
            gateway_mac=gw_mac,
        )
        if gw_mac:
            return ident
        if matched_fallback is None:
            matched_fallback = ident

    if matched_fallback is not None:
        return matched_fallback
    fallback_ip = want_ip or db.lan_ip()
    if _is_private_ipv4(fallback_ip):
        return NetworkIdentity(ip=fallback_ip)
    return None


def match_alias(
    cfg: DomainConfig, ip: str, *, gateway_mac: str = ""
) -> tuple[str, str] | None:
    """Match an alias by exact router gateway MAC first, then most specific private CIDR."""
    norm_gw = ""
    if gateway_mac:
        try:
            norm_gw = normalize_gateway_mac(gateway_mac)
        except DomainError:
            norm_gw = ""
    if norm_gw:
        for raw_key, raw_label in cfg.aliases:
            if is_gateway_key(raw_key):
                try:
                    if normalize_gateway_mac(raw_key) == norm_gw:
                        return norm_gw, raw_label
                except DomainError:
                    continue
    try:
        addr = ipaddress.IPv4Address(ip.strip())
    except ValueError:
        return None
    best: tuple[int, str, str] | None = None
    for raw_key, raw_label in cfg.aliases:
        if is_gateway_key(raw_key):
            continue
        try:
            net = ipaddress.IPv4Network(raw_key, strict=False)
        except ValueError:
            continue
        if addr in net:
            if best is None or net.prefixlen > best[0]:
                best = (net.prefixlen, str(net), raw_label)
    return (best[1], best[2]) if best is not None else None


def _require_private_file(path: Path) -> None:
    info = path.lstat()
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise DomainError(f"{path.name} 必须是当前用户私有的普通文件（权限 0600）")


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise DomainError(f"受管目录异常：{path}")
    os.chmod(path, 0o700)


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
    _ensure_private_dir(path.parent)
    if path.is_symlink():
        raise DomainError(f"拒绝写入符号链接：{path}")
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "")
    return f'"{escaped}"'


def save_config(cfg: DomainConfig, home: Path | None = None) -> Path:
    hostname = normalize_hostname(cfg.hostname)
    if cfg.provider not in ("aliyun", "cloudflare"):
        raise DomainError("仅支持 aliyun 或 cloudflare DNS 服务商")
    if cfg.acme_email and not _EMAIL_RE.fullmatch(cfg.acme_email.strip()):
        raise DomainError("ACME 通知邮箱格式无效")
    if cfg.provider == "aliyun":
        if not _SAFE_TOKEN_RE.fullmatch(
            cfg.access_key_id
        ) or not _SAFE_TOKEN_RE.fullmatch(cfg.access_key_secret):
            raise DomainError("阿里云 AccessKey ID / AccessKey Secret 格式无效")
    else:
        if not _SAFE_TOKEN_RE.fullmatch(cfg.api_token):
            raise DomainError("Cloudflare API Token 格式无效")
    prefix = normalize_fallback_prefix(cfg.fallback_prefix)
    clean_aliases: dict[str, str] = {}
    for raw_key, raw_alias in cfg.aliases:
        norm_key = normalize_alias_key(raw_key)
        label = normalize_alias(raw_alias, fallback_prefix=prefix)
        clean_aliases[norm_key] = label
    lines = [
        "# Managed by BugPilot custom LAN domain (0600, DNS-only least privilege).",
        f"provider = {_toml_str(cfg.provider)}",
        f"hostname = {_toml_str(hostname)}",
        f"zone_name = {_toml_str(cfg.zone_name)}",
        f"zone_id = {_toml_str(cfg.zone_id)}",
        f"access_key_id = {_toml_str(cfg.access_key_id)}",
        f"access_key_secret = {_toml_str(cfg.access_key_secret)}",
        f"api_token = {_toml_str(cfg.api_token)}",
        f"acme_email = {_toml_str(cfg.acme_email.strip())}",
        f"wildcard = {'true' if cfg.wildcard else 'false'}",
        f"fallback_prefix = {_toml_str(prefix)}",
    ]
    if clean_aliases:
        lines.append("")
        lines.append("[aliases]")
        for cidr, label in sorted(clean_aliases.items()):
            lines.append(f"{_toml_str(cidr)} = {_toml_str(label)}")
    lines.append("")
    target = config_path(home)
    _atomic_write(target, "\n".join(lines).encode("utf-8"), 0o600)
    return target


def load_config(home: Path | None = None) -> DomainConfig | None:
    path = config_path(home)
    if not os.path.lexists(path):
        return None
    _require_private_file(path)
    try:
        raw = tomllib.loads(path.read_text("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise DomainError(
            "domain.toml 格式错误，请重新运行 bugpilot domain set"
        ) from exc
    provider = raw.get("provider", "")
    if provider not in ("aliyun", "cloudflare"):
        raise DomainError("domain.toml 中 provider 无效")
    hostname = normalize_hostname(str(raw.get("hostname", "")))
    # Existing configs written before wildcard support default to False until renewed/re-set.
    wildcard_raw = raw.get("wildcard")
    wildcard = bool(wildcard_raw) if isinstance(wildcard_raw, bool) else False
    prefix = normalize_fallback_prefix(
        str(
            raw.get("fallback_prefix", DEFAULT_FALLBACK_PREFIX)
            or DEFAULT_FALLBACK_PREFIX
        )
    )
    raw_aliases = raw.get("aliases")
    parsed_aliases: list[tuple[str, str]] = []
    if isinstance(raw_aliases, dict):
        for k, v in sorted(raw_aliases.items()):
            try:
                parsed_aliases.append(
                    (
                        normalize_alias_key(str(k)),
                        normalize_alias(str(v), fallback_prefix=prefix),
                    )
                )
            except DomainError:
                continue
    return DomainConfig(
        provider=provider,
        hostname=hostname,
        zone_name=str(raw.get("zone_name", "")).strip().lower(),
        zone_id=str(raw.get("zone_id", "")).strip(),
        access_key_id=str(raw.get("access_key_id", "")).strip(),
        access_key_secret=str(raw.get("access_key_secret", "")).strip(),
        api_token=str(raw.get("api_token", "")).strip(),
        acme_email=str(raw.get("acme_email", "")).strip(),
        wildcard=wildcard,
        aliases=tuple(parsed_aliases),
        fallback_prefix=prefix,
    )


def load_state(home: Path | None = None) -> dict:
    path = state_path(home)
    if not os.path.lexists(path):
        return {}
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return {}
        data = json.loads(path.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(patch: dict, home: Path | None = None) -> dict:
    current = load_state(home)
    current.update(patch)
    _atomic_write(
        state_path(home),
        json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"),
        0o600,
    )
    return current


def inspect_cert(home: Path | None = None) -> CertInfo | None:
    """Read local fullchain.pem + privkey.pem without network I/O and verify basic validity."""
    base = home or db.home()
    cert_file = fullchain_path(base)
    key_file = privkey_path(base)
    state = load_state(base)
    expected_host = str(state.get("hostname", "")).strip().lower()
    if not os.path.lexists(cert_file) or not os.path.lexists(key_file):
        return None
    try:
        c_stat = cert_file.lstat()
        k_stat = key_file.lstat()
        if (
            stat.S_ISLNK(c_stat.st_mode)
            or not stat.S_ISREG(c_stat.st_mode)
            or stat.S_ISLNK(k_stat.st_mode)
            or not stat.S_ISREG(k_stat.st_mode)
            or c_stat.st_size <= 0
            or c_stat.st_size > MAX_CERT_BYTES
            or k_stat.st_size <= 0
            or k_stat.st_size > MAX_CERT_BYTES
        ):
            return None
        pem_bytes = cert_file.read_bytes()
        key_bytes = key_file.read_bytes()
        cert_obj = x509.load_pem_x509_certificate(pem_bytes)
        priv_obj = serialization.load_pem_private_key(key_bytes, password=None)
    except (OSError, ValueError, TypeError):
        return None

    pub_match = cert_obj.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ) == priv_obj.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    sans: list[str] = []
    try:
        ext = cert_obj.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        sans = [name.lower() for name in ext.value.get_values_for_type(x509.DNSName)]
    except x509.ExtensionNotFound:
        pass
    hostname = expected_host or next((s for s in sans if not s.startswith("*.")), "")
    if not hostname:
        return None
    has_wildcard = f"*.{hostname}" in sans
    now = datetime.now(UTC)
    not_before = cert_obj.not_valid_before_utc
    not_after = cert_obj.not_valid_after_utc
    days_left = int((not_after - now).total_seconds() // 86400)
    issuer_attrs = cert_obj.issuer.get_attributes_for_oid(NameOID.COMMON_NAME)
    issuer = (
        str(issuer_attrs[0].value) if issuer_attrs else cert_obj.issuer.rfc4514_string()
    )
    valid = (
        pub_match
        and hostname in sans
        and not_before <= now + timedelta(minutes=5)
        and not_after > now
    )
    return CertInfo(
        hostname=hostname,
        cert_path=cert_file.resolve(),
        key_path=key_file.resolve(),
        issuer=issuer,
        not_before=not_before.isoformat(timespec="seconds"),
        not_after=not_after.isoformat(timespec="seconds"),
        days_left=days_left,
        valid=valid,
        wildcard=has_wildcard,
    )


def ready_cert(home: Path | None = None) -> tuple[str, Path, Path] | None:
    """Return `(base_hostname, fullchain_path, privkey_path)` only when a valid cert is ready."""
    info = inspect_cert(home)
    if info is None or not info.valid:
        return None
    return info.hostname, info.cert_path, info.key_path


def _host_covered_by_cert(host: str, info: CertInfo) -> bool:
    clean = host.strip().lower().rstrip(".")
    if not clean:
        return False
    if clean == info.hostname:
        return True
    if not info.wildcard:
        return False
    suffix = "." + info.hostname
    if not clean.endswith(suffix):
        return False
    sub = clean[: -len(suffix)]
    return "." not in sub and bool(_LABEL_RE.fullmatch(sub))


def is_trusted_host(host: str, home: Path | None = None) -> bool:
    """Return True if `host` is covered by the active managed real certificate."""
    info = inspect_cert(home)
    if info is None or not info.valid:
        return False
    return _host_covered_by_cert(host, info)


def base_hostname(home: Path | None = None) -> str:
    """Return the configured base hostname if a valid cert is ready."""
    info = inspect_cert(home)
    if info is None or not info.valid:
        return ""
    return info.hostname


def active_hostname(home: Path | None = None) -> str:
    """Fast, safe check returning the currently active custom LAN domain (alias, lanN, or base)."""
    base = home or db.home()
    info = inspect_cert(base)
    if info is None or not info.valid:
        return ""
    state = load_state(base)
    recorded = str(state.get("active_hostname", "")).strip().lower()
    if recorded and _host_covered_by_cert(recorded, info):
        return recorded
    return info.hostname


def needs_renewal(
    home: Path | None = None, *, threshold_days: int = RENEW_BEFORE_DAYS
) -> bool:
    info = inspect_cert(home)
    if info is None:
        return True
    return (not info.valid) or info.days_left <= threshold_days


# ---- DNS Providers (Aliyun Alidns + Cloudflare) -------------------------------------------------------


def _rfc3986_quote(value: str) -> str:
    return quote(value, safe="-_.~")


def sign_aliyun_v3(
    *,
    access_key_id: str,
    access_key_secret: str,
    host: str,
    action: str,
    version: str,
    query: dict[str, str],
    timestamp: str | None = None,
    nonce: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Build canonical query string and signed headers for Aliyun OpenAPI V3 (ACS3-HMAC-SHA256)."""
    iso_date = timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sig_nonce = nonce or secrets.token_hex(16)
    canonical_query = "&".join(
        f"{_rfc3986_quote(k)}={_rfc3986_quote(v)}"
        for k, v in sorted(query.items(), key=lambda pair: pair[0])
    )
    headers = {
        "host": host,
        "x-acs-action": action,
        "x-acs-content-sha256": _EMPTY_SHA256,
        "x-acs-date": iso_date,
        "x-acs-signature-nonce": sig_nonce,
        "x-acs-version": version,
    }
    signed_keys = sorted(headers.keys())
    canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in signed_keys)
    signed_headers = ";".join(signed_keys)
    canonical_request = f"POST\n/\n{canonical_query}\n{canonical_headers}\n{signed_headers}\n{_EMPTY_SHA256}"
    req_hash = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = f"ACS3-HMAC-SHA256\n{req_hash}"
    signature = hmac.new(
        access_key_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    headers["Authorization"] = (
        f"ACS3-HMAC-SHA256 Credential={access_key_id},"
        f"SignedHeaders={signed_headers},Signature={signature}"
    )
    return canonical_query, headers


class DnsProvider:
    name: ProviderName

    def resolve_zone(self, hostname: str) -> tuple[str, str]:
        """Return `(zone_name, zone_id)` for `hostname`."""
        raise NotImplementedError

    def upsert_a_record(
        self, zone_name: str, zone_id: str, hostname: str, ip: str
    ) -> str | None:
        raise NotImplementedError

    def delete_a_record(self, zone_name: str, zone_id: str, hostname: str) -> None:
        del zone_name, zone_id, hostname

    def create_txt_record(
        self, zone_name: str, zone_id: str, fqdn: str, value: str
    ) -> str:
        raise NotImplementedError

    def delete_txt_record(self, zone_name: str, zone_id: str, record_id: str) -> None:
        raise NotImplementedError


class AliyunDnsProvider(DnsProvider):
    name: ProviderName = "aliyun"

    def __init__(
        self,
        access_key_id: str,
        access_key_secret: str,
        *,
        endpoint: str = ALIYUN_ENDPOINT,
        client: httpx.Client | None = None,
    ):
        self.access_key_id = access_key_id
        self.access_key_secret = access_key_secret
        self.endpoint = endpoint.rstrip("/")
        self._host = urlsplit(self.endpoint).netloc
        self._client = client

    def _call(self, action: str, params: dict[str, str]) -> dict:
        canonical_query, headers = sign_aliyun_v3(
            access_key_id=self.access_key_id,
            access_key_secret=self.access_key_secret,
            host=self._host,
            action=action,
            version="2015-01-09",
            query=params,
        )
        url = f"{self.endpoint}/" + (f"?{canonical_query}" if canonical_query else "")
        close_after = self._client is None
        client = self._client or httpx.Client(
            trust_env=False, timeout=15, follow_redirects=False
        )
        try:
            resp = client.post(url, headers=headers)
        except httpx.HTTPError as exc:
            raise DomainError(
                f"连接阿里云 DNS API 失败：{type(exc).__name__}"
            ) from None
        finally:
            if close_after:
                client.close()
        try:
            payload = resp.json()
        except ValueError:
            raise DomainError(
                f"阿里云 DNS 返回非 JSON 响应（HTTP {resp.status_code}）"
            ) from None
        if not resp.is_success or "Code" in payload:
            code = payload.get("Code", f"HTTP_{resp.status_code}")
            msg = payload.get("Message") or "请检查 AccessKey 与 RAM 域名权限策略"
            raise DomainError(f"阿里云 DNS {action} 失败（{code}）：{msg}")
        return payload

    @staticmethod
    def _rr_for(fqdn: str, domain_name: str) -> str:
        clean_fqdn = fqdn.strip().lower().rstrip(".")
        clean_domain = domain_name.strip().lower().rstrip(".")
        if clean_fqdn == clean_domain:
            return "@"
        suffix = "." + clean_domain
        if not clean_fqdn.endswith(suffix):
            raise DomainError(f"记录 {fqdn} 不属于主域名 {domain_name}")
        return clean_fqdn[: -len(suffix)]

    def resolve_zone(self, hostname: str) -> tuple[str, str]:
        labels = normalize_hostname(hostname).split(".")
        # Try parent domains from longest to shortest (e.g. a.b.com -> b.com).
        last_err: Exception | None = None
        for idx in range(0, len(labels) - 1):
            candidate = ".".join(labels[idx:])
            try:
                self._call("DescribeDomainInfo", {"DomainName": candidate})
                return candidate, ""
            except DomainError as exc:
                last_err = exc
        raise DomainError(
            f"在阿里云 DNS 中找不到 {hostname} 对应的主域名或无权访问（{last_err or '请检查 RAM 策略'}）"
        )

    def _list_records(self, domain_name: str, rr: str) -> list[dict]:
        data = self._call(
            "DescribeDomainRecords",
            {
                "DomainName": domain_name,
                "RRKeyWord": rr,
                "PageSize": "100",
            },
        )
        records = (data.get("DomainRecords") or {}).get("Record") or []
        return [
            item
            for item in records
            if isinstance(item, dict) and str(item.get("RR", "")).lower() == rr.lower()
        ]

    def upsert_a_record(
        self, zone_name: str, zone_id: str, hostname: str, ip: str
    ) -> str:
        del zone_id
        rr = self._rr_for(hostname, zone_name)
        existing = self._list_records(zone_name, rr)
        for item in existing:
            if str(item.get("Type", "")).upper() == "CNAME":
                raise DomainError(
                    f"阿里云 DNS 中 {hostname} 已存在 CNAME 记录，拒绝覆盖（避免破坏现有站点或外网配置）"
                )
        a_records = [
            item for item in existing if str(item.get("Type", "")).upper() == "A"
        ]
        if a_records:
            first = a_records[0]
            prev_ip = str(first.get("Value", "")).strip()
            if prev_ip == ip:
                return prev_ip
            self._call(
                "UpdateDomainRecord",
                {
                    "RecordId": str(first["RecordId"]),
                    "RR": rr,
                    "Type": "A",
                    "Value": ip,
                    "TTL": str(ALIYUN_DEFAULT_TTL),
                },
            )
            return prev_ip
        self._call(
            "AddDomainRecord",
            {
                "DomainName": zone_name,
                "RR": rr,
                "Type": "A",
                "Value": ip,
                "TTL": str(ALIYUN_DEFAULT_TTL),
            },
        )
        return ""

    def delete_a_record(self, zone_name: str, zone_id: str, hostname: str) -> None:
        del zone_id
        rr = self._rr_for(hostname, zone_name)
        existing = self._list_records(zone_name, rr)
        for item in existing:
            if str(item.get("Type", "")).upper() == "A":
                rid = str(item.get("RecordId", "")).strip()
                if rid:
                    self._call("DeleteDomainRecord", {"RecordId": rid})

    def create_txt_record(
        self, zone_name: str, zone_id: str, fqdn: str, value: str
    ) -> str:
        del zone_id
        rr = self._rr_for(fqdn, zone_name)
        res = self._call(
            "AddDomainRecord",
            {
                "DomainName": zone_name,
                "RR": rr,
                "Type": "TXT",
                "Value": value,
                "TTL": str(ALIYUN_DEFAULT_TTL),
            },
        )
        record_id = str(res.get("RecordId", "")).strip()
        if not record_id:
            raise DomainError("阿里云 DNS 添加 TXT 记录未返回 RecordId")
        return record_id

    def delete_txt_record(self, zone_name: str, zone_id: str, record_id: str) -> None:
        del zone_name, zone_id
        if not record_id:
            return
        self._call("DeleteDomainRecord", {"RecordId": record_id})


class CloudflareDnsProvider(DnsProvider):
    name: ProviderName = "cloudflare"

    def __init__(
        self,
        api_token: str,
        *,
        endpoint: str = CLOUDFLARE_API,
        client: httpx.Client | None = None,
    ):
        self.api_token = api_token
        self.endpoint = endpoint.rstrip("/")
        self._client = client

    def _call(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
    ):
        url = f"{self.endpoint}/{path.lstrip('/')}"
        headers = {"Authorization": f"Bearer {self.api_token}"}
        close_after = self._client is None
        client = self._client or httpx.Client(
            trust_env=False, timeout=15, follow_redirects=False
        )
        try:
            resp = client.request(
                method, url, headers=headers, params=params, json=body
            )
        except httpx.HTTPError as exc:
            raise DomainError(
                f"连接 Cloudflare DNS API 失败：{type(exc).__name__}"
            ) from None
        finally:
            if close_after:
                client.close()
        try:
            payload = resp.json()
        except ValueError:
            raise DomainError(
                f"Cloudflare DNS 返回非 JSON 响应（HTTP {resp.status_code}）"
            ) from None
        if not resp.is_success or payload.get("success") is not True:
            errors = payload.get("errors") or []
            detail = (
                errors[0].get("message")
                if errors and isinstance(errors[0], dict)
                else ""
            )
            raise DomainError(
                f"Cloudflare DNS {method} {path} 失败（HTTP {resp.status_code}）"
                + (f"：{detail}" if detail else "")
            )
        return payload.get("result")

    def resolve_zone(self, hostname: str) -> tuple[str, str]:
        labels = normalize_hostname(hostname).split(".")
        for idx in range(0, len(labels) - 1):
            candidate = ".".join(labels[idx:])
            zones = self._call(
                "GET", "zones", params={"name": candidate, "status": "active"}
            )
            if isinstance(zones, list) and zones:
                zone = zones[0]
                zid = str(zone.get("id", "")).strip()
                if _ZONE_ID_RE.fullmatch(zid):
                    return candidate, zid
        raise DomainError(
            f"在 Cloudflare 找不到 {hostname} 对应的活跃 Zone，请确认域名托管在 Cloudflare 且 Token 具备 Zone:DNS:Edit 权限"
        )

    def upsert_a_record(
        self, zone_name: str, zone_id: str, hostname: str, ip: str
    ) -> str:
        del zone_name
        records = self._call(
            "GET", f"zones/{zone_id}/dns_records", params={"name": hostname}
        )
        records = records if isinstance(records, list) else []
        for item in records:
            if str(item.get("type", "")).upper() == "CNAME":
                raise DomainError(
                    f"Cloudflare DNS 中 {hostname} 已存在 CNAME 记录，拒绝覆盖（避免破坏外网 Tunnel）"
                )
        a_records = [
            item for item in records if str(item.get("type", "")).upper() == "A"
        ]
        body = {
            "type": "A",
            "name": hostname,
            "content": ip,
            "ttl": CLOUDFLARE_DEFAULT_TTL,
            "proxied": False,
            "comment": "Managed by BugPilot LAN HTTPS",
        }
        if a_records:
            first = a_records[0]
            prev_ip = str(first.get("content", "")).strip()
            if prev_ip == ip and first.get("proxied") is False:
                return prev_ip
            self._call("PUT", f"zones/{zone_id}/dns_records/{first['id']}", body=body)
            return prev_ip
        self._call("POST", f"zones/{zone_id}/dns_records", body=body)
        return ""

    def delete_a_record(self, zone_name: str, zone_id: str, hostname: str) -> None:
        del zone_name
        records = self._call(
            "GET",
            f"zones/{zone_id}/dns_records",
            params={"name": hostname, "type": "A"},
        )
        for item in records if isinstance(records, list) else []:
            rid = str(item.get("id", "")).strip()
            if rid:
                self._call("DELETE", f"zones/{zone_id}/dns_records/{rid}")

    def create_txt_record(
        self, zone_name: str, zone_id: str, fqdn: str, value: str
    ) -> str:
        del zone_name
        result = self._call(
            "POST",
            f"zones/{zone_id}/dns_records",
            body={
                "type": "TXT",
                "name": fqdn,
                "content": value,
                "ttl": CLOUDFLARE_DEFAULT_TTL,
            },
        )
        rid = str((result or {}).get("id", "")).strip()
        if not rid:
            raise DomainError("Cloudflare DNS 添加 TXT 记录未返回记录 ID")
        return rid

    def delete_txt_record(self, zone_name: str, zone_id: str, record_id: str) -> None:
        del zone_name
        if not record_id:
            return
        self._call("DELETE", f"zones/{zone_id}/dns_records/{record_id}")


def provider_for(cfg: DomainConfig) -> DnsProvider:
    if cfg.provider == "aliyun":
        return AliyunDnsProvider(cfg.access_key_id, cfg.access_key_secret)
    return CloudflareDnsProvider(cfg.api_token)


# ---- RFC 8555 ACME v2 (DNS-01) ------------------------------------------------------------------------


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _ec_jwk(key: ec.EllipticCurvePrivateKey) -> dict[str, str]:
    nums = key.public_key().public_numbers()
    return {
        "crv": "P-256",
        "kty": "EC",
        "x": _b64u(nums.x.to_bytes(32, "big")),
        "y": _b64u(nums.y.to_bytes(32, "big")),
    }


def _jwk_thumbprint(jwk: dict[str, str]) -> str:
    compact = json.dumps(jwk, separators=(",", ":"), sort_keys=True).encode("ascii")
    return _b64u(hashlib.sha256(compact).digest())


def _jws_es256(
    key: ec.EllipticCurvePrivateKey,
    *,
    url: str,
    nonce: str,
    payload: bytes | None,
    kid: str | None = None,
) -> dict[str, str]:
    protected: dict[str, object] = {"alg": "ES256", "nonce": nonce, "url": url}
    if kid:
        protected["kid"] = kid
    else:
        protected["jwk"] = _ec_jwk(key)
    protected_b64 = _b64u(
        json.dumps(protected, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = "" if payload is None else _b64u(payload)
    signing_input = f"{protected_b64}.{payload_b64}".encode("ascii")
    der_sig = key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return {
        "protected": protected_b64,
        "payload": payload_b64,
        "signature": _b64u(raw_sig),
    }


def _load_or_create_account_key(path: Path) -> ec.EllipticCurvePrivateKey:
    if os.path.lexists(path):
        _require_private_file(path)
        loaded = serialization.load_pem_private_key(path.read_bytes(), password=None)
        if isinstance(loaded, ec.EllipticCurvePrivateKey):
            return loaded
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    _atomic_write(path, pem, 0o600)
    return key


def wait_txt_propagation(
    fqdn: str,
    expected_value: str,
    *,
    timeout: int = 120,
    interval: float = 5.0,
    doh_endpoints: tuple[str, ...] = (
        "https://dns.alidns.com/resolve",
        "https://cloudflare-dns.com/dns-query",
    ),
) -> bool:
    """Poll public DoH resolvers until `_acme-challenge` TXT contains `expected_value`."""
    deadline = time.monotonic() + timeout
    with httpx.Client(trust_env=False, timeout=8, follow_redirects=False) as client:
        while time.monotonic() < deadline:
            for endpoint in doh_endpoints:
                try:
                    resp = client.get(
                        endpoint,
                        params={"name": fqdn, "type": "16"},
                        headers={"Accept": "application/dns-json"},
                    )
                    if not resp.is_success:
                        continue
                    data = resp.json()
                    answers = data.get("Answer") or []
                    for ans in answers:
                        txt = (
                            str(ans.get("data", ""))
                            .strip()
                            .strip('"')
                            .replace('" "', "")
                        )
                        if expected_value in txt:
                            return True
                except (httpx.HTTPError, ValueError, TypeError):
                    continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
    return False


class AcmeClient:
    def __init__(
        self,
        account_key: ec.EllipticCurvePrivateKey,
        *,
        directory_url: str = LETSENCRYPT_DIRECTORY,
        client: httpx.Client | None = None,
    ):
        self.account_key = account_key
        self.directory_url = directory_url
        self._client = client
        self._own_client = client is None
        self._directory: dict[str, str] = {}
        self._nonce = ""
        self._kid = ""

    def __enter__(self) -> AcmeClient:
        if self._client is None:
            self._client = httpx.Client(
                trust_env=False, timeout=20, follow_redirects=True
            )
        return self

    def __exit__(self, *args) -> None:
        if self._own_client and self._client is not None:
            self._client.close()
            self._client = None

    @property
    def client(self) -> httpx.Client:
        assert self._client is not None
        return self._client

    def directory(self) -> dict[str, str]:
        if not self._directory:
            try:
                resp = self.client.get(self.directory_url)
                resp.raise_for_status()
                self._directory = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise DomainError(f"无法连接 ACME 证书签发目录：{exc}") from None
        return self._directory

    def _get_nonce(self) -> str:
        if self._nonce:
            token = self._nonce
            self._nonce = ""
            return token
        url = self.directory()["newNonce"]
        try:
            resp = self.client.head(url)
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise DomainError(f"获取 ACME Nonce 失败：{exc}") from None
        nonce = resp.headers.get("Replay-Nonce", "")
        if not nonce:
            raise DomainError("ACME 服务器未返回 Replay-Nonce")
        return nonce

    def _post(
        self, url: str, payload: dict | None, *, use_jwk: bool = False
    ) -> httpx.Response:
        raw_payload = (
            None
            if payload is None
            else json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        for attempt in range(4):
            nonce = self._get_nonce()
            body = _jws_es256(
                self.account_key,
                url=url,
                nonce=nonce,
                payload=raw_payload,
                kid=None if use_jwk else self._kid,
            )
            try:
                resp = self.client.post(
                    url,
                    content=json.dumps(body, separators=(",", ":")).encode("utf-8"),
                    headers={"Content-Type": "application/jose+json"},
                )
            except httpx.HTTPError as exc:
                raise DomainError(f"ACME 请求失败：{exc}") from None
            if fresh := resp.headers.get("Replay-Nonce"):
                self._nonce = fresh
            if resp.status_code == 400 and attempt < 3:
                try:
                    err = resp.json()
                except ValueError:
                    err = {}
                if err.get("type") == "urn:ietf:params:acme:error:badNonce":
                    continue
            return resp
        raise DomainError("ACME Nonce 校验重试超限")

    def register(self, email: str = "") -> str:
        payload: dict[str, object] = {"termsOfServiceAgreed": True}
        if email:
            payload["contact"] = [f"mailto:{email}"]
        resp = self._post(self.directory()["newAccount"], payload, use_jwk=True)
        if resp.status_code not in (200, 201):
            raise DomainError(
                f"注册 ACME 账户失败（HTTP {resp.status_code}）：{resp.text[:240]}"
            )
        kid = resp.headers.get("Location", "")
        if not kid:
            raise DomainError("ACME 未返回账户 Location")
        self._kid = kid
        return kid

    def issue_dns01(
        self,
        hostname: str,
        dns: DnsProvider,
        *,
        zone_name: str,
        zone_id: str,
        email: str = "",
        wildcard: bool = False,
        wait_dns: Callable[[str, str], bool] = wait_txt_propagation,
        poll_interval: float = 2.0,
        poll_timeout: int = 120,
    ) -> tuple[bytes, bytes]:
        """Run full ACME v2 DNS-01 order and return `(fullchain_pem, privkey_pem)`."""
        self.register(email)
        requested_names = [hostname, f"*.{hostname}"] if wildcard else [hostname]
        order_resp = self._post(
            self.directory()["newOrder"],
            {
                "identifiers": [
                    {"type": "dns", "value": name} for name in requested_names
                ]
            },
        )
        if order_resp.status_code not in (200, 201):
            raise DomainError(
                f"创建 ACME 证书订单失败（HTTP {order_resp.status_code}）：{order_resp.text[:240]}"
            )
        order_url = order_resp.headers.get("Location", "")
        order = order_resp.json()
        thumbprint = _jwk_thumbprint(_ec_jwk(self.account_key))

        # Collect all pending DNS-01 challenges first so apex + wildcard share one TXT batch.
        pending_challenges: list[tuple[str, str, str, str]] = []
        for authz_url in order.get("authorizations") or []:
            authz_resp = self._post(authz_url, None)
            if not authz_resp.is_success:
                raise DomainError(
                    f"获取 ACME 域名授权失败（HTTP {authz_resp.status_code}）"
                )
            authz = authz_resp.json()
            if authz.get("status") == "valid":
                continue
            challenge = next(
                (
                    ch
                    for ch in (authz.get("challenges") or [])
                    if isinstance(ch, dict) and ch.get("type") == "dns-01"
                ),
                None,
            )
            if challenge is None:
                raise DomainError("ACME 授权中未找到 dns-01 验证方式")
            token = str(challenge.get("token", ""))
            challenge_url = str(challenge.get("url", ""))
            if not token or not challenge_url:
                raise DomainError("ACME dns-01 挑战参数不完整")
            ident_val = (
                str((authz.get("identifier") or {}).get("value", "")).strip().lower()
                or hostname
            )
            base_val = ident_val[2:] if ident_val.startswith("*.") else ident_val
            fqdn = f"_acme-challenge.{base_val}"
            key_auth = f"{token}.{thumbprint}"
            txt_value = _b64u(hashlib.sha256(key_auth.encode("ascii")).digest())
            pending_challenges.append((authz_url, challenge_url, fqdn, txt_value))

        created_records: list[str] = []
        try:
            for _authz_url, _chall_url, fqdn, txt_value in pending_challenges:
                record_id = dns.create_txt_record(zone_name, zone_id, fqdn, txt_value)
                created_records.append(record_id)
            for _authz_url, _chall_url, fqdn, txt_value in pending_challenges:
                wait_dns(fqdn, txt_value)
            for authz_url, challenge_url, _fqdn, _txt_value in pending_challenges:
                trig = self._post(challenge_url, {})
                if not trig.is_success:
                    raise DomainError(
                        f"提交 ACME DNS-01 挑战失败（HTTP {trig.status_code}）：{trig.text[:240]}"
                    )
                deadline = time.monotonic() + poll_timeout
                while time.monotonic() < deadline:
                    poll = self._post(authz_url, None)
                    if not poll.is_success:
                        raise DomainError(
                            f"轮询 ACME 授权状态失败（HTTP {poll.status_code}）"
                        )
                    st = poll.json().get("status")
                    if st == "valid":
                        break
                    if st == "invalid":
                        detail = ""
                        for ch in poll.json().get("challenges") or []:
                            if ch.get("type") == "dns-01" and isinstance(
                                ch.get("error"), dict
                            ):
                                detail = str(ch["error"].get("detail", ""))
                        raise DomainError(
                            "ACME DNS-01 验证未通过" + (f"：{detail}" if detail else "")
                        )
                    time.sleep(poll_interval)
                else:
                    raise DomainError("等待 ACME DNS-01 域名验证超时")
        finally:
            for record_id in created_records:
                try:
                    dns.delete_txt_record(zone_name, zone_id, record_id)
                except DomainError:
                    pass

        domain_key = ec.generate_private_key(ec.SECP256R1())
        csr = (
            x509.CertificateSigningRequestBuilder()
            .subject_name(
                x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
            )
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(name) for name in requested_names]
                ),
                critical=False,
            )
            .sign(domain_key, hashes.SHA256())
        )
        finalize_url = str(order.get("finalize", ""))
        fin_resp = self._post(
            finalize_url,
            {"csr": _b64u(csr.public_bytes(serialization.Encoding.DER))},
        )
        if not fin_resp.is_success:
            raise DomainError(
                f"提交证书签发请求失败（HTTP {fin_resp.status_code}）：{fin_resp.text[:240]}"
            )
        final_order = fin_resp.json()
        cert_url = str(final_order.get("certificate", ""))
        deadline = time.monotonic() + poll_timeout
        while not cert_url and time.monotonic() < deadline:
            if final_order.get("status") == "invalid":
                raise DomainError("ACME 订单签发失败")
            if order_url:
                time.sleep(poll_interval)
                poll = self._post(order_url, None)
                if poll.is_success:
                    final_order = poll.json()
                    cert_url = str(final_order.get("certificate", ""))
            else:
                break
        if not cert_url:
            raise DomainError("ACME 未返回证书下载地址")
        cert_resp = self._post(cert_url, None)
        if not cert_resp.is_success:
            raise DomainError(f"下载证书链失败（HTTP {cert_resp.status_code}）")
        fullchain_pem = cert_resp.content
        privkey_pem = domain_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        # Validate leaf cert before persisting.
        leaf = x509.load_pem_x509_certificate(fullchain_pem)
        sans = [
            n.lower()
            for n in leaf.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value.get_values_for_type(x509.DNSName)
        ]
        if hostname not in sans:
            raise DomainError("签发返回的证书未包含目标域名")
        if wildcard and f"*.{hostname}" not in sans:
            raise DomainError(f"签发返回的证书未包含通配符域名 *.{hostname}")
        return fullchain_pem, privkey_pem


# ---- High-level workflows (setup / renew / sync-dns / alias / remove / maintain) -----------------------


def verify_dns_resolution(hostname: str, expected_ip: str) -> tuple[bool, list[str]]:
    """Verify whether local resolver resolves `hostname` to `expected_ip` (detects DNS rebind blocks)."""
    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return False, []
    ips = sorted({str(info[4][0]) for info in infos})
    return (expected_ip in ips), ips


def query_doh_a_records(
    hostname: str,
    *,
    timeout: float = 3.0,
    doh_endpoints: tuple[str, ...] = (
        "https://dns.alidns.com/resolve",
        "https://cloudflare-dns.com/dns-query",
    ),
) -> tuple[list[str], int | None]:
    """Query public DoH for A records and remaining TTL (best-effort, short timeout)."""
    ips: list[str] = []
    min_ttl: int | None = None
    with httpx.Client(
        trust_env=False, timeout=timeout, follow_redirects=False
    ) as client:
        for endpoint in doh_endpoints:
            try:
                resp = client.get(
                    endpoint,
                    params={"name": hostname, "type": "1"},
                    headers={"Accept": "application/dns-json"},
                )
                if not resp.is_success:
                    continue
                data = resp.json()
                answers = data.get("Answer") or []
                found: list[str] = []
                ttl_val: int | None = None
                for ans in answers:
                    if not isinstance(ans, dict) or int(ans.get("type", 0)) != 1:
                        continue
                    addr_str = str(ans.get("data", "")).strip()
                    try:
                        ipaddress.IPv4Address(addr_str)
                    except ValueError:
                        continue
                    if addr_str not in found:
                        found.append(addr_str)
                    raw_ttl = ans.get("TTL")
                    if isinstance(raw_ttl, int) and raw_ttl >= 0:
                        ttl_val = raw_ttl if ttl_val is None else min(ttl_val, raw_ttl)
                if found:
                    ips = sorted(found)
                    min_ttl = ttl_val
                    return ips, min_ttl
            except (httpx.HTTPError, ValueError, TypeError):
                continue
    return ips, min_ttl


def wait_a_propagation(
    hostname: str,
    expected_ip: str,
    *,
    timeout: float = 15.0,
    interval: float = 1.5,
) -> bool:
    """Poll public DoH (without touching local DNS cache) until A record resolves to `expected_ip`."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ips, _ttl = query_doh_a_records(hostname, timeout=3.0)
        if expected_ip in ips:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    return False


def diagnose_dns(
    hostname: str,
    expected_ip: str,
    *,
    query_doh: bool = True,
) -> dict[str, object]:
    """Check whether local DNS resolves `hostname` to `expected_ip` and diagnose cache vs remote lag."""
    local_ok, local_ips = verify_dns_resolution(hostname, expected_ip)
    if local_ok:
        return {
            "ok": True,
            "status": "ok",
            "hostname": hostname,
            "expected_ip": expected_ip,
            "local_ips": local_ips,
            "doh_ips": [],
            "doh_ttl": None,
            "detail": f"{hostname} → {expected_ip}",
        }
    doh_ips: list[str] = []
    doh_ttl: int | None = None
    if query_doh:
        doh_ips, doh_ttl = query_doh_a_records(hostname)
    if expected_ip in doh_ips:
        status = "local_cache_stale"
        seen = "、".join(local_ips) if local_ips else "无"
        detail = (
            f"云端 DNS 已更新为 {expected_ip}，但本机仍解析到旧 IP（{seen}）；"
            "多为路由器/系统或代理 DNS 缓存未过期，可刷新缓存或稍候"
        )
    elif doh_ips:
        status = "remote_stale"
        seen = "、".join(local_ips or doh_ips)
        ttl_hint = (
            f"（公共 DNS 缓存剩余约 {doh_ttl} 秒）" if doh_ttl is not None else ""
        )
        detail = (
            f"{hostname} 当前解析为 {seen}，与本机 {expected_ip} 不一致{ttl_hint}；"
            "请运行 bugpilot domain sync-dns 同步并等待缓存过期"
        )
    else:
        status = "unresolved"
        detail = (
            f"{hostname} 暂未解析到 {expected_ip}；"
            "请确认已完成同步，如持续无解析请检查路由器是否开启「DNS 重绑定保护」"
        )
    return {
        "ok": False,
        "status": status,
        "hostname": hostname,
        "expected_ip": expected_ip,
        "local_ips": local_ips,
        "doh_ips": doh_ips,
        "doh_ttl": doh_ttl,
        "detail": detail,
    }


def _reload_managed_caddy(home: Path) -> bool:
    """When running under a managed installation, rewrite Caddyfile and restart Caddy."""
    if not (home / ".installed-by-bugpilot").is_file():
        return False
    installer = home / "current" / "scripts" / "install.py"
    if not installer.is_file():
        return False
    res = subprocess.run(
        [sys.executable, str(installer), "restart"],
        env={**os.environ, "BUGPILOT_HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return res.returncode == 0


def _persist_domain_setting(hostname: str) -> None:
    try:
        with db.connect(write=True) as conn:
            db.save_setting(conn, "lan_domain", hostname)
    except Exception:
        pass


def _load_ephemeral_records(state: dict) -> list[dict[str, object]]:
    raw = state.get("ephemeral_records")
    if not isinstance(raw, list):
        return []
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        host = str(item.get("host", "")).strip().lower()
        ip = str(item.get("ip", "")).strip()
        if not host or not ip:
            continue
        out.append(
            {
                "host": host,
                "ip": ip,
                "seq": int(item.get("seq") or 0),
                "created_at": int(item.get("created_at") or 0),
                "last_used_at": int(item.get("last_used_at") or 0),
            }
        )
    return out


def _allocate_ephemeral_host(
    cfg: DomainConfig,
    target_ip: str,
    state: dict,
    *,
    force_new: bool = False,
) -> tuple[str, int, list[dict[str, object]]]:
    """Reuse an existing ephemeral `lanN.<base>` for `target_ip` unless `force_new`, else bump seq."""
    now_ts = int(time.time())
    records = _load_ephemeral_records(state)
    seq = int(state.get("lan_seq") or 0)
    prefix = normalize_fallback_prefix(cfg.fallback_prefix)
    suffix = f".{cfg.hostname}"
    if not force_new:
        for item in reversed(records):
            if item["ip"] == target_ip and str(item["host"]).endswith(suffix):
                item["last_used_at"] = now_ts
                return str(item["host"]), seq, records
    seq += 1
    host = f"{prefix}{seq}.{cfg.hostname}"
    records.append(
        {
            "host": host,
            "ip": target_ip,
            "seq": seq,
            "created_at": now_ts,
            "last_used_at": now_ts,
        }
    )
    return host, seq, records


def _cleanup_ephemeral_records(
    dns: DnsProvider,
    zone_name: str,
    zone_id: str,
    records: list[dict[str, object]],
    *,
    keep_host: str,
) -> tuple[list[dict[str, object]], list[str]]:
    """Keep the active host plus recent ephemeral hosts and delete stale ones from DNS."""
    now_ts = int(time.time())
    records_sorted = sorted(
        records,
        key=lambda item: (
            item["host"] == keep_host,
            int(item.get("last_used_at") or 0),
            int(item.get("seq") or 0),
        ),
        reverse=True,
    )
    kept: list[dict[str, object]] = []
    removed: list[str] = []
    for item in records_sorted:
        host = str(item["host"])
        age = now_ts - int(item.get("last_used_at") or item.get("created_at") or now_ts)
        if host == keep_host or (
            len(kept) < EPHEMERAL_KEEP_COUNT and age <= EPHEMERAL_MAX_AGE_SECONDS
        ):
            kept.append(item)
            continue
        try:
            dns.delete_a_record(zone_name, zone_id, host)
            removed.append(host)
        except Exception:
            # Keep track so a future tick can retry cleanup if provider failed transiently.
            kept.append(item)
    return kept, removed


def _sync_records_locked(
    cfg: DomainConfig,
    dns: DnsProvider,
    zone_name: str,
    zone_id: str,
    target_ip: str,
    *,
    base: Path,
    use_wildcard: bool,
    gateway_mac: str = "",
    check_local_cache: bool = True,
    wait_a: Callable[[str, str], bool] | None = None,
) -> SyncResult:
    """Sync alias / ephemeral A records according to `cfg` while holding `domain.lock`."""
    state = load_state(base)
    raw_alias_ips = state.get("alias_ips")
    alias_ips: dict[str, str] = (
        {str(k): str(v) for k, v in raw_alias_ips.items()}
        if isinstance(raw_alias_ips, dict)
        else {}
    )
    records = _load_ephemeral_records(state)
    lan_seq = int(state.get("lan_seq") or 0)
    matched = (
        match_alias(cfg, target_ip, gateway_mac=gateway_mac) if use_wildcard else None
    )

    alias_hostname = ""
    ephemeral_hostname = ""
    used_ephemeral = False
    alias_changed = False
    pending_alias = ""

    if not use_wildcard:
        prev_remote = dns.upsert_a_record(zone_name, zone_id, cfg.hostname, target_ip)
        active = cfg.hostname
        if wait_a is not None and prev_remote != target_ip:
            wait_a(active, target_ip)
    elif matched is not None:
        _cidr, alias_label = matched
        alias_hostname = f"{alias_label}.{cfg.hostname}"
        prev_remote = dns.upsert_a_record(zone_name, zone_id, alias_hostname, target_ip)
        prev_recorded = alias_ips.get(alias_label, "")
        newly_created = prev_remote == "" and not prev_recorded
        alias_changed = bool(
            (prev_recorded and prev_recorded != target_ip)
            or (prev_remote and prev_remote != target_ip)
        )
        local_stale = False
        if newly_created:
            # Never query local system DNS immediately after creating a brand-new record,
            # or we would poison the local/proxy resolver with a 600s NXDOMAIN negative cache.
            if wait_a is not None:
                wait_a(alias_hostname, target_ip)
        elif check_local_cache and not alias_changed:
            local_ok, _local_ips = verify_dns_resolution(alias_hostname, target_ip)
            local_stale = not local_ok
        if alias_changed or local_stale:
            ephemeral_hostname, lan_seq, records = _allocate_ephemeral_host(
                cfg, target_ip, state, force_new=alias_changed
            )
            prev_eph = dns.upsert_a_record(
                zone_name, zone_id, ephemeral_hostname, target_ip
            )
            if wait_a is not None and prev_eph != target_ip:
                wait_a(ephemeral_hostname, target_ip)
            active = ephemeral_hostname
            used_ephemeral = True
            pending_alias = alias_hostname
        else:
            active = alias_hostname
        alias_ips[alias_label] = target_ip
    elif cfg.aliases:
        # Unknown Wi-Fi while aliases are configured: never overwrite office/home aliases.
        ephemeral_hostname, lan_seq, records = _allocate_ephemeral_host(
            cfg, target_ip, state, force_new=False
        )
        prev_eph = dns.upsert_a_record(
            zone_name, zone_id, ephemeral_hostname, target_ip
        )
        if wait_a is not None and prev_eph != target_ip:
            wait_a(ephemeral_hostname, target_ip)
        active = ephemeral_hostname
        used_ephemeral = True
    else:
        # Wildcard enabled with no explicit aliases: sync base host and use lanN on IP change/stale cache.
        prev_remote = dns.upsert_a_record(zone_name, zone_id, cfg.hostname, target_ip)
        prev_recorded = str(state.get("last_ip", "")).strip()
        newly_created = prev_remote == "" and not prev_recorded
        alias_changed = bool(
            (prev_recorded and prev_recorded != target_ip)
            or (prev_remote and prev_remote != target_ip)
        )
        local_stale = False
        if newly_created:
            if wait_a is not None:
                wait_a(cfg.hostname, target_ip)
        elif check_local_cache and not alias_changed:
            local_ok, _local_ips = verify_dns_resolution(cfg.hostname, target_ip)
            local_stale = not local_ok
        if alias_changed or local_stale:
            ephemeral_hostname, lan_seq, records = _allocate_ephemeral_host(
                cfg, target_ip, state, force_new=alias_changed
            )
            prev_eph = dns.upsert_a_record(
                zone_name, zone_id, ephemeral_hostname, target_ip
            )
            if wait_a is not None and prev_eph != target_ip:
                wait_a(ephemeral_hostname, target_ip)
            active = ephemeral_hostname
            used_ephemeral = True
            pending_alias = cfg.hostname
        else:
            active = cfg.hostname

    kept_records, cleaned = _cleanup_ephemeral_records(
        dns, zone_name, zone_id, records, keep_host=ephemeral_hostname
    )
    save_state(
        {
            "hostname": cfg.hostname,
            "wildcard": use_wildcard,
            "active_hostname": active,
            "pending_alias": pending_alias,
            "alias_ips": alias_ips,
            "lan_seq": lan_seq,
            "ephemeral_records": kept_records,
            "last_ip": target_ip,
            "last_gateway_mac": gateway_mac,
            "last_error": "",
        },
        base,
    )
    _persist_domain_setting(active)
    return SyncResult(
        ip=target_ip,
        active_hostname=active,
        base_hostname=cfg.hostname,
        alias_hostname=alias_hostname,
        ephemeral_hostname=ephemeral_hostname,
        used_ephemeral=used_ephemeral,
        alias_changed=alias_changed,
        cleaned_hosts=tuple(cleaned),
        gateway_mac=gateway_mac,
    )


def setup_domain(
    cfg: DomainConfig,
    *,
    lan_ip: str | None = None,
    gateway_mac: str | None = None,
    home: Path | None = None,
    provider: DnsProvider | None = None,
    directory_url: str = LETSENCRYPT_DIRECTORY,
    wait_dns: Callable[[str, str], bool] = wait_txt_propagation,
    reload_caddy: bool = True,
    check_local_cache: bool = True,
) -> CertInfo:
    """Validate DNS provider, issue cert via ACME DNS-01 (wildcard-capable), and sync LAN A records."""
    base = home or db.home()
    hostname = normalize_hostname(cfg.hostname)
    ip = (lan_ip or db.lan_ip()).strip()
    if not ip:
        raise DomainError("未检测到本机局域网私有 IPv4，请先连接局域网后重试")
    addr = ipaddress.ip_address(ip)
    if addr.version != 4 or not any(addr in net for net in db.PRIVATE_LAN):
        raise DomainError(f"局域网 IP 无效（需要 RFC 1918 私有 IPv4）：{ip}")

    # Prevent conflict with already-configured Cloudflare external Access hostname.
    try:
        with db.connect() as conn:
            cf = db.cloud(conn)
            if cf and cf.hostname.lower() == hostname:
                raise DomainError(
                    f"{hostname} 已用于外网入口（Cloudflare Access），不能同时作为局域网 A 记录域名；"
                    "请为局域网使用独立子域名（例如 lan 开头）"
                )
    except DomainError:
        raise
    except Exception:
        pass

    dns = provider or provider_for(cfg)
    _ensure_private_dir(cert_dir(base))
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        zone_name, zone_id = dns.resolve_zone(hostname)
        final_cfg = DomainConfig(
            provider=cfg.provider,
            hostname=hostname,
            zone_name=zone_name,
            zone_id=zone_id,
            access_key_id=cfg.access_key_id,
            access_key_secret=cfg.access_key_secret,
            api_token=cfg.api_token,
            acme_email=cfg.acme_email,
            wildcard=cfg.wildcard,
            aliases=cfg.aliases,
            fallback_prefix=normalize_fallback_prefix(cfg.fallback_prefix),
        )
        acct_key = _load_or_create_account_key(account_key_path(base))
        with AcmeClient(acct_key, directory_url=directory_url) as acme:
            fullchain_pem, privkey_pem = acme.issue_dns01(
                hostname,
                dns,
                zone_name=zone_name,
                zone_id=zone_id,
                email=final_cfg.acme_email,
                wildcard=final_cfg.wildcard,
                wait_dns=wait_dns,
            )
        save_config(final_cfg, base)
        _atomic_write(privkey_path(base), privkey_pem, 0o600)
        _atomic_write(fullchain_path(base), fullchain_pem, 0o644)
        # Reset base metadata when base hostname changes so stale aliases/ephemerals from another domain are cleared.
        prev_state = load_state(base)
        reset_patch: dict[str, object] = {
            "hostname": hostname,
            "provider": final_cfg.provider,
            "zone_name": zone_name,
            "wildcard": final_cfg.wildcard,
            "last_renew_at": db.now(),
            "last_attempt_at": int(time.time()),
            "last_error": "",
        }
        if str(prev_state.get("hostname", "")).strip().lower() != hostname:
            reset_patch.update(
                {
                    "active_hostname": hostname,
                    "pending_alias": "",
                    "alias_ips": {},
                    "lan_seq": 0,
                    "ephemeral_records": [],
                    "last_ip": "",
                }
            )
        save_state(reset_patch, base)
        resolved_gw_mac = gateway_mac or ""
        if gateway_mac is None and provider is None:
            ident = detect_live_network(ip)
            resolved_gw_mac = ident.gateway_mac if ident else ""
        _sync_records_locked(
            final_cfg,
            dns,
            zone_name,
            zone_id,
            ip,
            base=base,
            use_wildcard=final_cfg.wildcard,
            gateway_mac=resolved_gw_mac,
            check_local_cache=check_local_cache,
            wait_a=wait_a_propagation if provider is None else None,
        )
    info = inspect_cert(base)
    if info is None or not info.valid:
        raise DomainError("新签发的证书未通过本地完整性校验")
    if reload_caddy:
        _reload_managed_caddy(base)
    return info


def renew_domain(
    *,
    home: Path | None = None,
    provider: DnsProvider | None = None,
    directory_url: str = LETSENCRYPT_DIRECTORY,
    wait_dns: Callable[[str, str], bool] = wait_txt_propagation,
    reload_caddy: bool = True,
) -> CertInfo:
    """Force renew the configured custom LAN domain certificate via ACME DNS-01."""
    base = home or db.home()
    cfg = load_config(base)
    if cfg is None:
        raise DomainError("尚未配置局域网自有域名，请先运行 bugpilot domain set")
    dns = provider or provider_for(cfg)
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        zone_name = cfg.zone_name
        zone_id = cfg.zone_id
        if not zone_name or (cfg.provider == "cloudflare" and not zone_id):
            zone_name, zone_id = dns.resolve_zone(cfg.hostname)
        acct_key = _load_or_create_account_key(account_key_path(base))
        save_state({"last_attempt_at": int(time.time())}, base)
        try:
            with AcmeClient(acct_key, directory_url=directory_url) as acme:
                fullchain_pem, privkey_pem = acme.issue_dns01(
                    cfg.hostname,
                    dns,
                    zone_name=zone_name,
                    zone_id=zone_id,
                    email=cfg.acme_email,
                    wildcard=cfg.wildcard,
                    wait_dns=wait_dns,
                )
        except Exception as exc:
            save_state({"last_error": str(exc)[:300]}, base)
            raise
        _atomic_write(privkey_path(base), privkey_pem, 0o600)
        _atomic_write(fullchain_path(base), fullchain_pem, 0o644)
        save_state(
            {
                "hostname": cfg.hostname,
                "provider": cfg.provider,
                "zone_name": zone_name,
                "wildcard": cfg.wildcard,
                "last_renew_at": db.now(),
                "last_attempt_at": int(time.time()),
                "last_error": "",
            },
            base,
        )
    info = inspect_cert(base)
    if info is None or not info.valid:
        raise DomainError("续期后的证书未通过本地完整性校验")
    if reload_caddy:
        _reload_managed_caddy(base)
    return info


def sync_dns_detail(
    ip: str | None = None,
    *,
    gateway_mac: str | None = None,
    home: Path | None = None,
    provider: DnsProvider | None = None,
    check_local_cache: bool = True,
) -> SyncResult:
    """Update the configured LAN domain (alias / ephemeral lanN / base) A record for `ip`."""
    base = home or db.home()
    cfg = load_config(base)
    if cfg is None:
        raise DomainError("尚未配置局域网自有域名")
    target_ip = (ip or db.lan_ip()).strip()
    if not target_ip:
        raise DomainError("未检测到本机局域网私有 IPv4")
    addr = ipaddress.ip_address(target_ip)
    if addr.version != 4 or not any(addr in net for net in db.PRIVATE_LAN):
        raise DomainError(f"无效的私有 IPv4：{target_ip}")
    info = inspect_cert(base)
    use_wildcard = bool(cfg.wildcard and (info is None or info.wildcard))
    resolved_gw_mac = gateway_mac or ""
    if gateway_mac is None and provider is None:
        ident = detect_live_network(target_ip)
        resolved_gw_mac = ident.gateway_mac if ident else ""
    dns = provider or provider_for(cfg)
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        zone_name = cfg.zone_name
        zone_id = cfg.zone_id
        if not zone_name or (cfg.provider == "cloudflare" and not zone_id):
            zone_name, zone_id = dns.resolve_zone(cfg.hostname)
        return _sync_records_locked(
            cfg,
            dns,
            zone_name,
            zone_id,
            target_ip,
            base=base,
            use_wildcard=use_wildcard,
            gateway_mac=resolved_gw_mac,
            check_local_cache=check_local_cache,
            wait_a=wait_a_propagation if provider is None else None,
        )


def sync_dns(
    ip: str | None = None,
    *,
    gateway_mac: str | None = None,
    home: Path | None = None,
    provider: DnsProvider | None = None,
) -> str:
    """Update the configured LAN domain A record to `ip` (or current private LAN IPv4)."""
    return sync_dns_detail(ip, gateway_mac=gateway_mac, home=home, provider=provider).ip


def set_alias(
    alias: str,
    cidr: str | None = None,
    *,
    gateway_mac: str | None = None,
    home: Path | None = None,
    provider: DnsProvider | None = None,
    sync_now: bool = True,
) -> tuple[str, str, SyncResult | None]:
    """Bind current router gateway MAC (preferred) or a private CIDR to a subdomain alias."""
    base = home or db.home()
    cfg = load_config(base)
    if cfg is None:
        raise DomainError("尚未配置局域网自有域名，请先运行 bugpilot domain set")
    info = inspect_cert(base)
    if not cfg.wildcard or (info is not None and not info.wildcard):
        raise DomainError(
            "当前证书不是通配符证书，无法使用子域别名；请先重新运行 bugpilot domain set 签发通配符证书"
        )
    live_ident = (
        detect_live_network(db.lan_ip())
        if (cidr is None and gateway_mac is None and provider is None)
        else None
    )
    if gateway_mac:
        target_key = normalize_gateway_mac(gateway_mac)
    elif cidr:
        target_key = normalize_alias_key(cidr)
    elif live_ident and live_ident.gateway_mac:
        target_key = live_ident.gateway_mac
    else:
        target_key = normalize_cidr(db.lan_ip())
    label = normalize_alias(alias, fallback_prefix=cfg.fallback_prefix)
    updated = dict(cfg.aliases)
    # One alias label maps to one network key to avoid two routers overwriting the same subdomain.
    for existing_key, existing_label in list(updated.items()):
        if existing_label == label and existing_key != target_key:
            del updated[existing_key]
    updated[target_key] = label
    new_cfg = DomainConfig(
        provider=cfg.provider,
        hostname=cfg.hostname,
        zone_name=cfg.zone_name,
        zone_id=cfg.zone_id,
        access_key_id=cfg.access_key_id,
        access_key_secret=cfg.access_key_secret,
        api_token=cfg.api_token,
        acme_email=cfg.acme_email,
        wildcard=cfg.wildcard,
        aliases=tuple(sorted(updated.items())),
        fallback_prefix=cfg.fallback_prefix,
    )
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        save_config(new_cfg, base)
    sync_res: SyncResult | None = None
    active_ip = (live_ident.ip if live_ident else "") or db.lan_ip()
    active_gw = (
        normalize_gateway_mac(gateway_mac)
        if gateway_mac
        else (live_ident.gateway_mac if live_ident else "")
    )
    if sync_now and active_ip:
        matched = match_alias(new_cfg, active_ip, gateway_mac=active_gw)
        if matched and matched[0] == target_key:
            sync_res = sync_dns_detail(
                active_ip,
                gateway_mac=active_gw,
                home=base,
                provider=provider,
            )
    return target_key, f"{label}.{cfg.hostname}", sync_res


def remove_alias(
    target: str,
    *,
    home: Path | None = None,
) -> tuple[str, str] | None:
    """Remove an alias mapping by alias label (e.g. `home`), gateway MAC, or CIDR."""
    base = home or db.home()
    cfg = load_config(base)
    if cfg is None:
        raise DomainError("尚未配置局域网自有域名")
    clean = target.strip().lower().strip(".")
    clean_gw = ""
    if is_gateway_key(clean):
        try:
            clean_gw = normalize_gateway_mac(clean)
        except DomainError:
            clean_gw = ""
    updated = dict(cfg.aliases)
    removed_pair: tuple[str, str] | None = None
    for existing_key, existing_label in list(updated.items()):
        fqdn = f"{existing_label}.{cfg.hostname}"
        candidates = {existing_label, fqdn, existing_key.lower()}
        if clean_gw:
            candidates.add(clean_gw)
        if clean in candidates or (clean_gw and existing_key.lower() == clean_gw):
            removed_pair = (existing_key, existing_label)
            del updated[existing_key]
            break
    if removed_pair is None:
        return None
    new_cfg = DomainConfig(
        provider=cfg.provider,
        hostname=cfg.hostname,
        zone_name=cfg.zone_name,
        zone_id=cfg.zone_id,
        access_key_id=cfg.access_key_id,
        access_key_secret=cfg.access_key_secret,
        api_token=cfg.api_token,
        acme_email=cfg.acme_email,
        wildcard=cfg.wildcard,
        aliases=tuple(sorted(updated.items())),
        fallback_prefix=cfg.fallback_prefix,
    )
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        save_config(new_cfg, base)
    return removed_pair


def remove_domain(*, home: Path | None = None, reload_caddy: bool = True) -> bool:
    """Remove local custom LAN domain configuration & certs and revert to local CA."""
    base = home or db.home()
    removed = False
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path in (
            config_path(base),
            fullchain_path(base),
            privkey_path(base),
            state_path(base),
        ):
            if os.path.lexists(path) and not path.is_symlink():
                path.unlink()
                removed = True
        _persist_domain_setting("")
    if removed and reload_caddy:
        _reload_managed_caddy(base)
    return removed


def maintain_if_needed(
    *,
    home: Path | None = None,
    provider: DnsProvider | None = None,
    directory_url: str = LETSENCRYPT_DIRECTORY,
    wait_dns: Callable[[str, str], bool] = wait_txt_propagation,
    reload_caddy: bool = True,
) -> dict[str, bool]:
    """Scheduled lightweight tick: renew cert if <=30 days left (with 6h backoff), sync IP & promote pending alias."""
    base = home or db.home()
    if not os.path.lexists(config_path(base)):
        return {"renewed": False, "dns_synced": False}
    try:
        cfg = load_config(base)
    except DomainError:
        return {"renewed": False, "dns_synced": False}
    if cfg is None:
        return {"renewed": False, "dns_synced": False}

    state = load_state(base)
    dns_synced = False
    renewed = False

    current_ip = db.lan_ip()
    current_gw = ""
    if current_ip and provider is None:
        ident = detect_live_network(current_ip)
        current_gw = ident.gateway_mac if ident else ""
    router_changed = bool(
        current_gw and current_gw != str(state.get("last_gateway_mac", "")).strip()
    )
    if current_ip and (state.get("last_ip") != current_ip or router_changed):
        try:
            sync_dns_detail(
                current_ip,
                gateway_mac=current_gw if provider is None else None,
                home=base,
                provider=provider,
            )
            dns_synced = True
            state = load_state(base)
        except Exception as exc:
            with _lock_path(base).open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                save_state({"last_error": f"同步 DNS 失败：{exc}"[:300]}, base)
    elif current_ip:
        # If we temporarily switched to a zero-cache lanN while an alias's old TTL expired,
        # promote back to the friendly alias once local resolution confirms the new IP.
        pending_alias = str(state.get("pending_alias", "")).strip().lower()
        if pending_alias:
            ok_now, _ = verify_dns_resolution(pending_alias, current_ip)
            if ok_now:
                with _lock_path(base).open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    save_state(
                        {"active_hostname": pending_alias, "pending_alias": ""},
                        base,
                    )
                    _persist_domain_setting(pending_alias)

    if needs_renewal(base):
        last_attempt = int(state.get("last_attempt_at") or 0)
        if time.time() - last_attempt >= RETRY_BACKOFF_SECONDS:
            try:
                renew_domain(
                    home=base,
                    provider=provider,
                    directory_url=directory_url,
                    wait_dns=wait_dns,
                    reload_caddy=reload_caddy,
                )
                renewed = True
            except Exception:
                # Error recorded in state.json by renew_domain; existing cert stays active.
                pass

    return {"renewed": renewed, "dns_synced": dns_synced}


def status_summary(home: Path | None = None) -> dict[str, object]:
    """Structured status for `bugpilot domain show` and `bugpilot doctor` (never includes secrets)."""
    base = home or db.home()
    try:
        cfg = load_config(base)
    except DomainError as exc:
        return {"configured": False, "error": str(exc)}
    if cfg is None:
        return {"configured": False}
    info = inspect_cert(base)
    state = load_state(base)
    ip = db.lan_ip()
    active = active_hostname(base) or cfg.hostname
    live_gw = str(state.get("last_gateway_mac", "")).strip()
    matched = match_alias(cfg, ip, gateway_mac=live_gw) if ip else None
    ephemeral_records = _load_ephemeral_records(state)
    return {
        "configured": True,
        "provider": cfg.provider,
        "hostname": cfg.hostname,
        "active_hostname": active,
        "wildcard": bool(info.wildcard if info else cfg.wildcard),
        "zone_name": cfg.zone_name,
        "url": f"https://{active}:{db.lan_port()}",
        "lan_ip": ip,
        "last_ip": state.get("last_ip", ""),
        "gateway_mac": live_gw,
        "aliases": [
            {
                "key": key,
                "kind": "gateway" if is_gateway_key(key) else "cidr",
                "cidr": key,
                "alias": label,
                "hostname": f"{label}.{cfg.hostname}",
                "last_ip": (
                    (state.get("alias_ips") or {}).get(label, "")
                    if isinstance(state.get("alias_ips"), dict)
                    else ""
                ),
            }
            for key, label in cfg.aliases
        ],
        "matched_alias": f"{matched[1]}.{cfg.hostname}" if matched else "",
        "pending_alias": str(state.get("pending_alias", "")).strip().lower(),
        "fallback_prefix": cfg.fallback_prefix,
        "lan_seq": int(state.get("lan_seq") or 0),
        "ephemeral_hosts": [str(item["host"]) for item in ephemeral_records],
        "cert_ready": bool(info and info.valid),
        "issuer": info.issuer if info else "",
        "not_before": info.not_before if info else "",
        "not_after": info.not_after if info else "",
        "days_left": info.days_left if info else -1,
        "needs_renewal": needs_renewal(base),
        "last_renew_at": state.get("last_renew_at", ""),
        "last_error": state.get("last_error", ""),
    }


def add_caddy_domain_block(
    base_caddyfile: str,
    *,
    domain_host: str,
    port: int,
    lan_ip: str,
    cert_file: Path,
    key_file: Path,
    wildcard: bool = False,
) -> str:
    """Append a trusted-cert site block for `https://{domain_host}:{port}` (and `*.` when wildcard)."""
    # Extract the body of the existing `https://{lan_ip}:{port}, https://127.0.0.1:{port} { ... }` block.
    marker = f"https://{lan_ip}:{port}, https://127.0.0.1:{port} {{\n"
    idx = base_caddyfile.find(marker)
    if idx < 0:
        return base_caddyfile
    tail = base_caddyfile[idx + len(marker) :]
    if "\ttls internal\n" not in tail:
        return base_caddyfile
    safe_cert = str(cert_file).replace('"', "")
    safe_key = str(key_file).replace('"', "")
    domain_tail = tail.replace(
        "\ttls internal\n", f'\ttls "{safe_cert}" "{safe_key}"\n', 1
    )
    sites = (
        f"https://{domain_host}:{port}, https://*.{domain_host}:{port}"
        if wildcard
        else f"https://{domain_host}:{port}"
    )
    return base_caddyfile + f"{sites} {{\n" + domain_tail
