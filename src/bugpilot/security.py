import ipaddress
import os
import re
import time
from functools import lru_cache

import jwt
from fastapi import HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from . import db
from .models import Cloudflare


@lru_cache(maxsize=2)
def keys(issuer: str) -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{issuer}/cdn-cgi/access/certs", timeout=5)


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
    if host in {"localhost", db.lan_host().lower()}:
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def require_identity(request: Request, email: str, admin: bool) -> None:
    if request.app.state.external:
        expected = request.state.config.admin_email if admin else email
        if request.state.access_email != expected.casefold():
            raise HTTPException(403, "Access 邮箱与邀请身份不一致")


async def guard(request: Request, call_next) -> Response:
    host = request.url.hostname or ""
    external = request.app.state.external
    if external:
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
        # 安装包上传单独放宽到 android.MAX_APK（512 MiB）；其余写请求保持 200 KB，附件 11 MiB。
        limit = (
            512 * 1024 * 1024 + 4096
            if request.url.path.endswith("/apk")
            else 11 * 1024 * 1024
            if request.url.path.endswith("/attachments")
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
