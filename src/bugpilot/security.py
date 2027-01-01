from collections import deque
import ipaddress
import os
import re
import threading
import time
from functools import lru_cache

import httpx
import jwt
from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from . import db
from .models import Cloudflare

_AUTH_RATE_WINDOW = 60.0
_AUTH_RATE_LIMIT = 20
_AUTH_RATE_LOCK = threading.Lock()
_AUTH_FAILURES: dict[tuple[str, str], deque[float]] = {}


def _auth_rate_key(bucket: str, request: Request) -> tuple[str, str]:
    access = getattr(request.state, "access_email", "")
    if isinstance(access, str) and access:
        return bucket, f"email:{access}"
    client = (
        request.client.host if request.client and request.client.host else "unknown"
    )
    return bucket, f"ip:{client}"


def check_auth_rate_limit(bucket: str, request: Request) -> None:
    key = _auth_rate_key(bucket, request)
    now = time.monotonic()
    cutoff = now - _AUTH_RATE_WINDOW
    with _AUTH_RATE_LOCK:
        hits = _AUTH_FAILURES.get(key)
        if not hits:
            return
        while hits and hits[0] <= cutoff:
            hits.popleft()
        if not hits:
            _AUTH_FAILURES.pop(key, None)
            return
        if len(hits) >= _AUTH_RATE_LIMIT:
            raise HTTPException(429, "认证失败次数过多，请稍后重试")


def record_auth_failure(bucket: str, request: Request) -> None:
    key = _auth_rate_key(bucket, request)
    now = time.monotonic()
    cutoff = now - _AUTH_RATE_WINDOW
    with _AUTH_RATE_LOCK:
        hits = _AUTH_FAILURES.setdefault(key, deque())
        while hits and hits[0] <= cutoff:
            hits.popleft()
        hits.append(now)
        if len(_AUTH_FAILURES) > 1024:
            for stale_key in list(_AUTH_FAILURES):
                bucket_hits = _AUTH_FAILURES[stale_key]
                while bucket_hits and bucket_hits[0] <= cutoff:
                    bucket_hits.popleft()
                if not bucket_hits:
                    _AUTH_FAILURES.pop(stale_key, None)


def clear_auth_rate_limit(bucket: str, request: Request) -> None:
    key = _auth_rate_key(bucket, request)
    with _AUTH_RATE_LOCK:
        _AUTH_FAILURES.pop(key, None)


def reset_auth_rate_limits() -> None:
    with _AUTH_RATE_LOCK:
        _AUTH_FAILURES.clear()


class _NoProxyJWKClient(jwt.PyJWKClient):
    """Fetch Cloudflare Access JWKS directly without inheriting host proxy env."""

    def fetch_data(self):
        with httpx.Client(trust_env=False, timeout=self.timeout) as client:
            resp = client.get(self.uri, headers=self.headers)
            resp.raise_for_status()
            return resp.json()


@lru_cache(maxsize=2)
def keys(issuer: str) -> jwt.PyJWKClient:
    return _NoProxyJWKClient(f"{issuer}/cdn-cgi/access/certs", timeout=5)


def access_email(config: Cloudflare, token: str) -> str:
    issuer = f"https://{config.team}.cloudflareaccess.com"
    try:
        if (
            not token
            or len(token) > 16000
            or jwt.get_unverified_header(token).get("alg") != "RS256"
        ):
            raise ValueError
        key = keys(issuer).get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=config.aud,
            issuer=issuer,
            options={"require": ["iss", "aud", "exp", "iat", "sub", "email"]},
        )
        email = claims["email"]
        if not isinstance(email, str) or not email.strip():
            raise ValueError
        return email.strip().casefold()
    except (jwt.PyJWTError, ValueError, TypeError, OSError) as exc:
        raise HTTPException(403, "Access 身份验证失败") from exc


def lan_hostname(host: str) -> bool:
    from . import domain

    allowed = {"localhost", db.lan_host().lower()}
    env_host = os.getenv("BUGPILOT_LAN_HOST", "").strip().lower()
    if env_host:
        allowed.add(env_host)
    custom = db.active_lan_domain().lower()
    if custom:
        allowed.add(custom)
    if host.lower() in allowed or domain.is_trusted_host(host):
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def session_cookie_domain(request: Request) -> str | None:
    """Share LAN login session across sibling aliases/lanN under a wildcard custom domain."""
    if request.app.state.external:
        return None
    host = (request.url.hostname or "").strip().lower()
    if not host:
        return None
    from . import domain

    info = domain.inspect_cert()
    if info is None or not info.valid or not info.wildcard:
        return None
    if domain.is_trusted_host(host):
        return f".{info.hostname}"
    return None


def require_identity(request: Request, email: str, admin: bool) -> None:
    if request.app.state.external:
        expected = request.state.config.admin_email if admin else email
        if request.state.access_email != expected.casefold():
            raise HTTPException(403, "Access 邮箱与邀请身份不一致")


async def guard(request: Request, call_next) -> Response:
    host = request.url.hostname or ""
    external = request.app.state.external
    if external:
        path = request.url.path
        if path in {"/cert", "/install"} or path.startswith(
            ("/cert/", "/install/", "/api/install/")
        ):
            return JSONResponse({"detail": "不存在该资源"}, 404)
        with db.connect() as conn:
            config = db.cloud(conn)
        if not config or host != config.hostname:
            return JSONResponse({"detail": "外网入口未配置或主机不匹配"}, 403)
        token = request.headers.get("cf-access-jwt-assertion", "")
        try:
            request.state.access_email = await run_in_threadpool(
                access_email, config, token
            )
        except HTTPException as exc:
            return JSONResponse({"detail": exc.detail}, exc.status_code)
        request.state.config = config
    elif not lan_hostname(host) or "cf-access-jwt-assertion" in request.headers:
        return JSONResponse({"detail": "仅限本机或局域网入口"}, 403)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        local = not external and host in {"127.0.0.1", "localhost", "::1"}
        expected = {"https://" + request.headers["host"]}
        if local:
            expected.add("http://" + request.headers["host"])
        if (origin and origin not in expected) or request.headers.get(
            "sec-fetch-site", "same-origin"
        ) not in {"same-origin", "none"}:
            return JSONResponse({"detail": "拒绝跨站写入"}, 403)
        size = request.headers.get("content-length", "0")
        if (
            not size.isdecimal()
            or len(size) > 12
            or "transfer-encoding" in request.headers
        ):
            return JSONResponse({"detail": "请求需要明确的长度"}, 411)
        # 安装包上传单独放宽到 512 MiB（/apk 与 /ipa）；MCP JSON-RPC 放宽到 16 MiB（兼容 10 MiB 截图 Base64）；
        # 附件 11 MiB，企微二维码 6 MiB（兼容 5 MiB 图片）；其余写请求保持 200 KB。
        limit = (
            512 * 1024 * 1024 + 4096
            if request.url.path.endswith(("/apk", "/ipa"))
            else 16 * 1024 * 1024
            if request.url.path == "/api/mcp"
            else 11 * 1024 * 1024
            if request.url.path.endswith("/attachments")
            else 6 * 1024 * 1024
            if request.url.path == "/api/notify/bot-qr"
            else 200000
        )
        if int(size) > limit:
            return JSONResponse({"detail": "请求过大"}, 413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; "
        "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; form-action 'self'"
    )
    if external or request.url.path.startswith("/api"):
        response.headers["Cache-Control"] = "private, no-store"
    return response


def session_cookie() -> str:
    name = os.getenv("BUGPILOT_SESSION_COOKIE", "bugpilot")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
        raise ValueError("会话 Cookie 名称无效")
    return name


def authenticate(conn, request: Request):
    token = request.cookies.get(session_cookie(), "")
    entry = "external" if request.app.state.external else "lan"
    row = conn.execute(
        "SELECT u.id,u.name,u.email,u.admin FROM sessions s JOIN users u ON u.id=s.user_id "
        "WHERE s.key=? AND s.expires>? AND s.entry=? AND (u.admin=1 OR EXISTS "
        "(SELECT 1 FROM members m WHERE m.user_id=u.id))",
        (db.digest(token), time.time(), entry),
    ).fetchone()
    if not row:
        raise HTTPException(401, "请使用个人邀请码登录")
    require_identity(request, row["email"], bool(row["admin"]))
    return row


def authenticate_bearer(conn, request: Request):
    check_auth_rate_limit("bearer", request)
    auth = request.headers.get("authorization", "")
    scheme, _, raw = auth.partition(" ")
    token = raw.strip()
    if scheme.lower() != "bearer" or not token or len(token) > 256:
        record_auth_failure("bearer", request)
        raise HTTPException(401, "请提供有效的个人邀请码 Bearer 凭证")
    entry = "external" if request.app.state.external else "lan"
    row = conn.execute(
        "SELECT u.id,u.name,u.email,u.admin FROM users u "
        "WHERE u.code_hash=? AND (u.admin=1 OR EXISTS ("
        "SELECT 1 FROM members m JOIN projects p ON p.id=m.project_id "
        "WHERE m.user_id=u.id AND (?='lan' OR p.access='both')))",
        (db.digest(token), entry),
    ).fetchone()
    if not row:
        record_auth_failure("bearer", request)
        raise HTTPException(401, "邀请码无效或不适用于当前入口")
    try:
        require_identity(request, row["email"], bool(row["admin"]))
    except HTTPException:
        record_auth_failure("bearer", request)
        raise
    clear_auth_rate_limit("bearer", request)
    return row
