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

_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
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
        "",
    ]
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
    return DomainConfig(
        provider=provider,
        hostname=hostname,
        zone_name=str(raw.get("zone_name", "")).strip().lower(),
        zone_id=str(raw.get("zone_id", "")).strip(),
        access_key_id=str(raw.get("access_key_id", "")).strip(),
        access_key_secret=str(raw.get("access_key_secret", "")).strip(),
        api_token=str(raw.get("api_token", "")).strip(),
        acme_email=str(raw.get("acme_email", "")).strip(),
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
    hostname = expected_host or (sans[0] if sans else "")
    if not hostname:
        return None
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
    )


def ready_cert(home: Path | None = None) -> tuple[str, Path, Path] | None:
    """Return `(hostname, fullchain_path, privkey_path)` only when a valid cert is ready."""
    info = inspect_cert(home)
    if info is None or not info.valid:
        return None
    return info.hostname, info.cert_path, info.key_path


def active_hostname(home: Path | None = None) -> str:
    """Fast, safe check returning the active custom LAN domain if its certificate is ready."""
    ready = ready_cert(home)
    return ready[0] if ready else ""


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
    ) -> None:
        raise NotImplementedError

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
    ) -> None:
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
            if str(first.get("Value", "")).strip() == ip:
                return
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
            return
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
    ) -> None:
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
            if (
                str(first.get("content", "")).strip() == ip
                and first.get("proxied") is False
            ):
                return
            self._call("PUT", f"zones/{zone_id}/dns_records/{first['id']}", body=body)
            return
        self._call("POST", f"zones/{zone_id}/dns_records", body=body)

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
        wait_dns: Callable[[str, str], bool] = wait_txt_propagation,
        poll_interval: float = 2.0,
        poll_timeout: int = 120,
    ) -> tuple[bytes, bytes]:
        """Run full ACME v2 DNS-01 order and return `(fullchain_pem, privkey_pem)`."""
        self.register(email)
        order_resp = self._post(
            self.directory()["newOrder"],
            {"identifiers": [{"type": "dns", "value": hostname}]},
        )
        if order_resp.status_code not in (200, 201):
            raise DomainError(
                f"创建 ACME 证书订单失败（HTTP {order_resp.status_code}）：{order_resp.text[:240]}"
            )
        order_url = order_resp.headers.get("Location", "")
        order = order_resp.json()
        thumbprint = _jwk_thumbprint(_ec_jwk(self.account_key))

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
            key_auth = f"{token}.{thumbprint}"
            txt_value = _b64u(hashlib.sha256(key_auth.encode("ascii")).digest())
            fqdn = f"_acme-challenge.{hostname}"
            record_id = dns.create_txt_record(zone_name, zone_id, fqdn, txt_value)
            try:
                wait_dns(fqdn, txt_value)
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
                x509.SubjectAlternativeName([x509.DNSName(hostname)]),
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
        return fullchain_pem, privkey_pem


# ---- High-level workflows (setup / renew / sync-dns / remove / maintain) ------------------------------


def verify_dns_resolution(hostname: str, expected_ip: str) -> tuple[bool, list[str]]:
    """Verify whether local resolver resolves `hostname` to `expected_ip` (detects DNS rebind blocks)."""
    try:
        infos = socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return False, []
    ips = sorted({str(info[4][0]) for info in infos})
    return (expected_ip in ips), ips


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


def setup_domain(
    cfg: DomainConfig,
    *,
    lan_ip: str | None = None,
    home: Path | None = None,
    provider: DnsProvider | None = None,
    directory_url: str = LETSENCRYPT_DIRECTORY,
    wait_dns: Callable[[str, str], bool] = wait_txt_propagation,
    reload_caddy: bool = True,
) -> CertInfo:
    """Validate DNS provider, upsert A record to private LAN IP, issue cert via ACME DNS-01."""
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
        )
        dns.upsert_a_record(zone_name, zone_id, hostname, ip)
        acct_key = _load_or_create_account_key(account_key_path(base))
        with AcmeClient(acct_key, directory_url=directory_url) as acme:
            fullchain_pem, privkey_pem = acme.issue_dns01(
                hostname,
                dns,
                zone_name=zone_name,
                zone_id=zone_id,
                email=final_cfg.acme_email,
                wait_dns=wait_dns,
            )
        save_config(final_cfg, base)
        _atomic_write(privkey_path(base), privkey_pem, 0o600)
        _atomic_write(fullchain_path(base), fullchain_pem, 0o644)
        save_state(
            {
                "hostname": hostname,
                "provider": final_cfg.provider,
                "zone_name": zone_name,
                "last_ip": ip,
                "last_renew_at": db.now(),
                "last_attempt_at": int(time.time()),
                "last_error": "",
            },
            base,
        )
        _persist_domain_setting(hostname)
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


def sync_dns(
    ip: str | None = None,
    *,
    home: Path | None = None,
    provider: DnsProvider | None = None,
) -> str:
    """Update the configured LAN domain A record to `ip` (or current private LAN IPv4)."""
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
    dns = provider or provider_for(cfg)
    with _lock_path(base).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        zone_name = cfg.zone_name
        zone_id = cfg.zone_id
        if not zone_name or (cfg.provider == "cloudflare" and not zone_id):
            zone_name, zone_id = dns.resolve_zone(cfg.hostname)
        dns.upsert_a_record(zone_name, zone_id, cfg.hostname, target_ip)
        save_state({"last_ip": target_ip, "last_error": ""}, base)
    return target_ip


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
    """Scheduled lightweight tick: renew cert if <=30 days left (with 6h backoff) & sync drifted LAN IP."""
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
    if current_ip and state.get("last_ip") != current_ip:
        try:
            sync_dns(current_ip, home=base, provider=provider)
            dns_synced = True
        except Exception as exc:
            save_state({"last_error": f"同步 DNS 失败：{exc}"[:300]}, base)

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
    return {
        "configured": True,
        "provider": cfg.provider,
        "hostname": cfg.hostname,
        "zone_name": cfg.zone_name,
        "url": f"https://{cfg.hostname}:{db.lan_port()}",
        "lan_ip": ip,
        "last_ip": state.get("last_ip", ""),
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
) -> str:
    """Append a trusted-cert site block for `https://{domain_host}:{port}` mirroring the LAN block."""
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
    return base_caddyfile + f"https://{domain_host}:{port} {{\n" + domain_tail
