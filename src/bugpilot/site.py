"""Provision a dedicated workers.dev site and manage its Access email policy."""

import argparse
import base64
import fcntl
import getpass
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import warnings
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import Field, SecretStr, ValidationError

from . import db
from .models import Cloudflare, Input


SERVICES = "connectivity/directory/services"
WORKERS = "workers/workers"
LOGIN_SUFFIX = ".cloudflareaccess.com"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


class SiteOptions(Input):
    account_id: str = ""
    admin_email: str = ""
    allow_emails: list[str] = Field(default_factory=list)
    workers_subdomain: str = ""
    team: str = ""
    api_token: SecretStr = SecretStr("")


def init_config(path: Path) -> None:
    template = Path(__file__).with_name("site.example.toml").read_bytes()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise RuntimeError(f"配置已存在，拒绝覆盖：{path}") from None
    with os.fdopen(fd, "wb") as stream:
        stream.write(template)
    print(f"已创建私有配置：{path}")


def require_private(info: os.stat_result, path: Path) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise RuntimeError(f"{path.name} 必须是当前用户私有的普通文件（权限 0600）")


def read_options() -> SiteOptions:
    path = db.home() / "site.toml"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        require_private(os.fstat(fd), path)
        try:
            return SiteOptions.model_validate(tomllib.load(stream))
        except (tomllib.TOMLDecodeError, UnicodeDecodeError, ValidationError):
            raise ValueError(
                "site.toml 格式错误，请检查 TOML 语法、字段名和类型"
            ) from None


def site_options(args: argparse.Namespace) -> SiteOptions:
    # Explicit CLI arguments never borrow credentials or permissions from a file.
    if args.account_id is not None or args.admin_email is not None or args.allow_email:
        options = SiteOptions(
            account_id=args.account_id or "",
            admin_email=args.admin_email or "",
            allow_emails=args.allow_email,
        )
    else:
        try:
            options = read_options()
        except FileNotFoundError:
            raise RuntimeError(
                "请先运行 bugpilot site --init-config 创建 site.toml"
            ) from None
    return validate_options(options)


def valid_email(email: str) -> bool:
    return len(email) <= 254 and bool(
        re.fullmatch(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", email)
    )


def valid_account_id(value: str) -> bool:
    return bool(re.fullmatch(r"[a-fA-F0-9]{32}", value))


def validate_options(options: SiteOptions) -> SiteOptions:
    if not valid_account_id(options.account_id):
        raise ValueError("请填写 account_id（32 位 Cloudflare 账号 ID）")
    for email in [options.admin_email, *options.allow_emails]:
        if not valid_email(email):
            raise ValueError("请检查 admin_email 和 allow_emails，需填写具体邮箱")
    options.workers_subdomain = options.workers_subdomain.lower().removesuffix(
        ".workers.dev"
    )
    options.team = options.team.lower().removesuffix(LOGIN_SUFFIX)
    for field in (options.workers_subdomain, options.team):
        if field and not re.fullmatch(LABEL, field):
            raise ValueError("请检查 workers_subdomain 和 team，不要填写协议或路径")
    secret = options.api_token.get_secret_value()
    if secret and (not secret.isascii() or not secret.isprintable() or " " in secret):
        raise ValueError("api_token 格式无效")
    return options


class UnknownResult(RuntimeError):
    """A write may have reached Cloudflare even though no ID came back."""


def api(client: httpx.Client, method: str, path: str, data=None):
    # Never echo API error bodies, headers or the tunnel token to the terminal.
    try:
        response = client.request(method, path, json=data)
        if response.is_success:
            if method == "DELETE" and not response.content:
                return None
            payload = response.json()
            if payload.get("success") is True:
                return payload.get("result")
    except (httpx.HTTPError, ValueError, AttributeError):
        error = RuntimeError if method == "GET" else UnknownResult
        raise error(f"Cloudflare {method} {path} 请求失败或响应无效") from None
    error = (
        UnknownResult if response.is_server_error and method != "GET" else RuntimeError
    )
    raise error(f"Cloudflare {method} {path} 失败（HTTP {response.status_code}）")


def _exact_email(email: object) -> bool:
    if not isinstance(email, str) or len(email) > 254 or not email.isascii():
        return False
    local, _, domain = email.lower().partition("@")
    return (
        len(local) <= 64
        and re.fullmatch(r"[a-z0-9_+-]+(?:\.[a-z0-9_+-]+)*", local) is not None
        and re.fullmatch(rf"{LABEL}(?:\.{LABEL})+", domain) is not None
    )


def _access_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value):
        raise ValueError
    return value


def _member_policy_id(client: httpx.Client, config: Cloudflare, name: str) -> str:
    apps = api(client, "GET", "access/apps?" + str(httpx.QueryParams(aud=config.aud)))
    if not isinstance(apps, list) or any(not isinstance(app, dict) for app in apps):
        raise ValueError
    matches = [app for app in apps if app.get("aud") == config.aud]
    if len(matches) != 1:
        raise ValueError
    app_id = _access_id(matches[0].get("id"))
    app = api(client, "GET", f"access/apps/{app_id}")
    if (
        not isinstance(app, dict)
        or app.get("id") != app_id
        or app.get("aud") != config.aud
        or app.get("name") != name
        or app.get("type", "self_hosted") != "self_hosted"
    ):
        raise ValueError
    destinations = app.get("destinations")
    policies = app.get("policies")
    if (
        not isinstance(destinations, list)
        or len(destinations) != 1
        or not isinstance(destinations[0], dict)
        or destinations[0].keys() != {"type", "worker_id"}
        or destinations[0]["type"] != "worker"
        or not isinstance(policies, list)
        or len(policies) != 1
        or not isinstance(policies[0], dict)
    ):
        raise ValueError
    _access_id(destinations[0]["worker_id"])
    return _access_id(policies[0].get("id"))


def _policy_emails(policy: object, policy_id: str, name: str, admin: str) -> list[str]:
    if (
        not isinstance(policy, dict)
        or policy.get("id") != policy_id
        or policy.get("name") != name
        or policy.get("decision") != "allow"
        or policy.get("reusable") is not True
        or type(policy.get("app_count")) is not int
        or policy["app_count"] != 1
        or policy.get("require") not in (None, [])
        or policy.get("exclude") not in (None, [])
        or not isinstance(policy.get("include"), list)
    ):
        raise ValueError
    metadata = {
        "id",
        "name",
        "decision",
        "reusable",
        "app_count",
        "require",
        "exclude",
        "include",
        "uid",
        "created_at",
        "updated_at",
    }
    if any(
        value is not False and value is not None
        for key, value in policy.items()
        if key not in metadata
    ):
        raise ValueError
    emails = []
    for rule in policy["include"]:
        if not isinstance(rule, dict) or rule.keys() != {"email"}:
            raise ValueError
        value = rule["email"]
        if (
            not isinstance(value, dict)
            or value.keys() != {"email"}
            or not _exact_email(value["email"])
        ):
            raise ValueError
        emails.append(value["email"])
    if not any(email.lower() == admin.lower() for email in emails):
        raise ValueError
    return emails


def allow_member(config: Cloudflare, email: str) -> None:
    """Add a concrete email to a locally provisioned site's Access policy."""
    if not _exact_email(email):
        raise RuntimeError("请填写有效的具体邮箱地址，不得使用通配符")
    match = re.fullmatch(
        rf"(bugpilot-[0-9a-f]{{12}})\.{LABEL}\.workers\.dev", config.hostname
    )
    if not match:
        raise RuntimeError("仅支持同步本机开通的 workers.dev 站点")
    name = match[1]
    try:
        options = read_options()
        secret = options.api_token.get_secret_value()
        if not valid_account_id(options.account_id) or not re.fullmatch(
            r"[!-~]+", secret
        ):
            raise ValueError
        # Don't unlink the lock: all processes must contend for the same inode.
        lock = db.home() / "site-members.lock"
        fd = os.open(
            lock, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600
        )
        with (
            os.fdopen(fd, "wb") as stream,
            httpx.Client(
                base_url=f"https://api.cloudflare.com/client/v4/accounts/{options.account_id}/",
                headers={"Authorization": f"Bearer {secret}"},
                trust_env=False,
                follow_redirects=False,
                timeout=3,  # At most five requests in the web request path.
            ) as client,
        ):
            require_private(os.fstat(stream.fileno()), lock)
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            policy_id = _member_policy_id(client, config, name)
            path = f"access/policies/{policy_id}"
            emails = _policy_emails(
                api(client, "GET", path), policy_id, name, config.admin_email
            )
            if email.lower() in map(str.lower, emails):
                return
            emails.append(email)
            api(
                client,
                "PUT",
                path,
                {
                    "name": name,
                    "decision": "allow",
                    "include": [{"email": {"email": address}} for address in emails],
                    "require": [],
                    "exclude": [],
                },
            )
            saved = _policy_emails(
                api(client, "GET", path), policy_id, name, config.admin_email
            )
            if sorted(map(str.lower, saved)) != sorted(map(str.lower, emails)):
                raise ValueError
    except (OSError, RuntimeError, ValueError, httpx.HTTPError):
        raise RuntimeError(
            "无法同步本站 Cloudflare Access 白名单，请稍后重试或检查站点配置和权限"
        ) from None


@contextmanager
def attempt(name: str):
    # Reserve the name before remote writes, not the final credentials file.
    pending = db.home() / "site.pending"
    with pending.open("x") as marker:
        marker.write(name + "\n")
    undo = ExitStack()
    try:
        yield undo
    except BaseException as exc:
        with db.connect() as conn:
            committed = db.setting(conn, "site_host").startswith(name + ".")
        if not committed:
            try:
                undo.close()
            except (RuntimeError, OSError) as failure:
                raise RuntimeError(f"回滚未完成，请按 {name} 核查：{failure}") from None
            if isinstance(exc, (UnknownResult, KeyboardInterrupt)):
                raise RuntimeError(
                    f"开通结果不明，请核查 Cloudflare 资源 {name}，详见 {pending}"
                ) from None
        pending.unlink()
        raise
    pending.unlink()


def check_login(config: Cloudflare) -> None:
    # Never reuse the API client (or its bearer token) for public probes.
    with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as public:
        for attempt in range(10):
            if attempt:
                time.sleep(2)
            try:
                response = public.get(f"https://{config.hostname}/healthz")
            except httpx.HTTPError:
                continue
            dest = urlsplit(response.headers.get("location", ""))
            if (
                response.is_redirect
                and dest.scheme == "https"
                and dest.netloc == config.team + LOGIN_SUFFIX
                and dest.path.startswith("/cdn-cgi/access/login/")
            ):
                return
            if response.is_success:
                break
    raise RuntimeError("未验证到指定团队的 Access 登录重定向，拒绝启用")


def _deploy_worker_gateway(
    client: httpx.Client,
    *,
    worker_id: str,
    name: str,
    service_id: str,
    config: Cloudflare,
) -> None:
    source = Path(__file__).with_suffix(".mjs").read_bytes()
    version = api(
        client,
        "POST",
        f"{WORKERS}/{worker_id}/versions",
        {
            "compatibility_date": "2026-12-01",
            "main_module": "site.mjs",
            "modules": [
                {
                    "name": "site.mjs",
                    "content_type": "application/javascript+module",
                    "content_base64": base64.b64encode(source).decode(),
                }
            ],
            "bindings": [
                {
                    "name": "BUGPILOT",
                    "type": "vpc_service",
                    "service_id": service_id,
                },
                {"name": "SITE_HOST", "type": "plain_text", "text": config.hostname},
                {"name": "ACCESS_AUD", "type": "plain_text", "text": config.aud},
            ],
        },
    )
    api(
        client,
        "POST",
        f"workers/scripts/{name}/deployments",
        {
            "strategy": "percentage",
            "versions": [{"version_id": version["id"], "percentage": 100}],
        },
    )


def _prompt_api_token(existing: str) -> str:
    secret = existing
    if not secret:
        if not sys.stdin.isatty():
            raise RuntimeError("请在本机交互终端授权")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                secret = getpass.getpass(
                    "Cloudflare API Token（仅本次使用，不保存）："
                ).strip()
            except (getpass.GetPassWarning, EOFError):
                raise RuntimeError("无法隐藏读取令牌，请使用本机交互终端") from None
    if not secret or not secret.isascii() or not secret.isprintable() or " " in secret:
        raise ValueError("API Token 格式无效")
    return secret


def _managed_worker_and_service(
    client: httpx.Client, config: Cloudflare, name: str
) -> tuple[str, str]:
    apps = api(client, "GET", "access/apps?" + str(httpx.QueryParams(aud=config.aud)))
    if not isinstance(apps, list) or any(not isinstance(app, dict) for app in apps):
        raise RuntimeError("无法读取本站 Cloudflare Access 应用配置")
    matches = [app for app in apps if app.get("aud") == config.aud]
    if len(matches) != 1:
        raise RuntimeError("未找到唯一匹配的 Cloudflare Access 应用")
    app_id = _access_id(matches[0].get("id"))
    app = api(client, "GET", f"access/apps/{app_id}")
    destinations = app.get("destinations") if isinstance(app, dict) else None
    if (
        not isinstance(app, dict)
        or app.get("name") != name
        or not isinstance(destinations, list)
        or len(destinations) != 1
        or not isinstance(destinations[0], dict)
        or destinations[0].get("type") != "worker"
    ):
        raise RuntimeError("Access 应用绑定与受管 Worker 不一致，拒绝更新")
    worker_id = _access_id(destinations[0].get("worker_id"))

    services = api(client, "GET", SERVICES + "?" + str(httpx.QueryParams(name=name)))
    items = (
        services.get("items")
        if isinstance(services, dict)
        else (services if isinstance(services, list) else None)
    )
    if not isinstance(items, list):
        raise RuntimeError("无法查询本站 Workers VPC 服务绑定")
    svc_matches = [
        item for item in items if isinstance(item, dict) and item.get("name") == name
    ]
    if len(svc_matches) != 1:
        raise RuntimeError("未找到唯一匹配的受管 Workers VPC 服务，拒绝更新")
    service_id = _access_id(svc_matches[0].get("service_id"))
    return worker_id, service_id


def provision(client: httpx.Client, name: str, options: SiteOptions, undo: ExitStack):
    emails = list(dict.fromkeys([options.admin_email, *options.allow_emails]))
    subdomain = api(client, "GET", "workers/subdomain")["subdomain"]
    domain = api(client, "GET", "access/organizations")["auth_domain"]
    if not re.fullmatch(LABEL, subdomain) or not re.fullmatch(
        LABEL + re.escape(LOGIN_SUFFIX), domain
    ):
        raise RuntimeError("请先在 Cloudflare 开通 workers.dev 子域和 Zero Trust 团队")
    if options.workers_subdomain and options.workers_subdomain != subdomain:
        raise RuntimeError("workers_subdomain 与该账号不一致，未创建资源")
    if options.team and options.team + LOGIN_SUFFIX != domain:
        raise RuntimeError("team 与该账号不一致，未创建资源")
    providers = api(client, "GET", "access/identity_providers")
    otp = next((p["id"] for p in providers if p["type"] == "onetimepin"), None)
    if not otp:
        raise RuntimeError("请先在 Zero Trust 身份提供方中启用 One-time PIN")

    print(f"将创建专用资源：{name}（异常中断时请按此名称核查）")

    def create(path, body, key="id"):
        result = api(client, "POST", path, body)
        identifier = result.get(key) if isinstance(result, dict) else None
        if not isinstance(identifier, str) or not re.fullmatch(
            r"[a-zA-Z0-9_-]+", identifier
        ):
            raise UnknownResult(f"{path} 未返回有效资源 ID")
        undo.callback(api, client, "DELETE", f"{path}/{identifier}")
        return result

    tunnel = create("cfd_tunnel", {"name": name, "config_src": "cloudflare"})["id"]
    token = api(client, "GET", f"cfd_tunnel/{tunnel}/token")
    if not isinstance(token, str) or not token.strip():
        raise RuntimeError("未取得 Tunnel 连接凭据")
    service = create(
        SERVICES,
        {
            "name": name,
            "type": "http",
            "host": {"ipv4": "127.0.0.1", "network": {"tunnel_id": tunnel}},
            "http_port": db.external_port(),
        },
        "service_id",
    )
    worker = create(
        WORKERS,
        {"name": name, "subdomain": {"enabled": False, "previews_enabled": False}},
    )["id"]
    policy = create(
        "access/policies",
        {
            "name": name,
            "decision": "allow",
            "include": [{"email": {"email": email}} for email in emails],
        },
    )
    app = create(
        "access/apps",
        {
            "name": name,
            "type": "self_hosted",
            "destinations": [{"type": "worker", "worker_id": worker}],
            "allowed_idps": [otp],
            "policies": [{"id": policy["id"], "precedence": 1}],
        },
    )
    config = Cloudflare(
        team=domain.removesuffix(LOGIN_SUFFIX),
        hostname=f"{name}.{subdomain}.workers.dev",
        aud=app["aud"],
        admin_email=emails[0],
    )
    _deploy_worker_gateway(
        client,
        worker_id=worker,
        name=name,
        service_id=service["service_id"],
        config=config,
    )
    api(
        client,
        "PATCH",
        f"{WORKERS}/{worker}",
        {"subdomain": {"enabled": True, "previews_enabled": False}},
    )
    check_login(config)
    return config, token


def connector() -> str:
    path = shutil.which("cloudflared")
    if not path or not os.path.isabs(path):
        raise RuntimeError("缺少 cloudflared 2025.7.0+，请自行安装后重试")
    result = subprocess.run(
        [path, "--version"], capture_output=True, text=True, timeout=5
    )
    version = re.search(r"cloudflared version (\d+)\.(\d+)\.(\d+)", result.stdout)
    if (
        result.returncode
        or not version
        or tuple(map(int, version.groups())) < (2025, 7, 0)
    ):
        raise RuntimeError("Workers VPC 需要 cloudflared 2025.7.0+")
    return path


def check_origin() -> None:
    port = db.external_port()
    try:
        with httpx.Client(timeout=3, trust_env=False) as local:
            response = local.get(f"http://127.0.0.1:{port}/healthz")
    except httpx.HTTPError:
        raise RuntimeError("本机外网服务未响应，请先检查 BugPilot 服务") from None
    if response.status_code != 403:
        raise RuntimeError(f"{port} 未按预期拒绝匿名请求，已停止")


def run_site(args: argparse.Namespace) -> None:
    update = bool(getattr(args, "update", False))
    if not (args.apply or update) and (
        args.account_id or args.admin_email or args.allow_email
    ):
        raise ValueError("账号及邮箱参数仅用于首次 --apply")
    if update and (args.admin_email or args.allow_email):
        raise ValueError("--update 仅更新外网网关脚本，不接受邮箱参数")
    config_path = db.home() / "site.toml"
    if args.init_config:
        init_config(config_path)
        return
    if not args.apply and not args.connect and not update:
        with db.connect() as conn:
            current = db.cloud(conn)
            managed = current and current.hostname == db.setting(conn, "site_host")
        print("本机检查（不访问 Cloudflare、不启用项目外网）")
        if current:
            print(f"已登记：https://{current.hostname}，不会覆盖。")
        else:
            print("首次开通需 workers.dev 子域、Zero Trust 和 One-time PIN。")
            if os.path.lexists(config_path):
                print(f"配置文件：{config_path}")
                options = site_options(args)
                print("本地格式检查通过，未验证 Cloudflare 权限。")
                if not options.api_token.get_secret_value():
                    print("api_token 留空，开通时会在终端隐藏输入。")
                print("确认开通：bugpilot site --apply")
            else:
                print("创建配置模板：bugpilot site --init-config")
        if managed:
            print("启动已有隧道：bugpilot site --connect")
            print("更新网关脚本：bugpilot site --update")
        try:
            print("cloudflared：", connector())
        except RuntimeError as exc:
            print(exc)
        return
    if args.connect:
        connect_site()
        return
    if update:
        update_site(args)
        return
    apply_site(site_options(args))
    print("运行 bugpilot site --connect 后再按项目选择“局域网及外网”。")


def update_site(args: argparse.Namespace) -> None:
    with db.connect() as conn:
        current = db.cloud(conn)
        site_host = db.setting(conn, "site_host")
    if not current or current.hostname != site_host:
        raise RuntimeError("没有本机开通的受管站点，请先运行 bugpilot site")
    match = re.fullmatch(
        rf"(bugpilot-[0-9a-f]{{6,16}})\.{LABEL}\.workers\.dev", current.hostname
    )
    if not match:
        raise RuntimeError("仅支持更新本机开通的 workers.dev 站点")
    name = match[1]
    account_id = (args.account_id or "").strip()
    token_from_file = ""
    if args.account_id is None:
        try:
            opts = read_options()
        except FileNotFoundError:
            raise RuntimeError(
                "请传入 --account-id <32位账号ID> 或在 site.toml 中保留 account_id"
            ) from None
        account_id = opts.account_id.strip()
        token_from_file = opts.api_token.get_secret_value()
    if not valid_account_id(account_id):
        raise ValueError("请填写 account_id（32 位 Cloudflare 账号 ID）")
    check_origin()
    secret = _prompt_api_token(token_from_file)
    print(f"正在更新外网网关脚本：{current.hostname}（保留现有 Access 策略与隧道）")
    with httpx.Client(
        base_url=f"https://api.cloudflare.com/client/v4/accounts/{account_id}/",
        headers={"Authorization": f"Bearer {secret}"},
        trust_env=False,
        timeout=30,
    ) as client:
        try:
            worker_id, service_id = _managed_worker_and_service(client, current, name)
            _deploy_worker_gateway(
                client,
                worker_id=worker_id,
                name=name,
                service_id=service_id,
                config=current,
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise RuntimeError(
                "Cloudflare 返回数据不完整，请检查账号配置和权限"
            ) from exc
        check_login(current)
    print(f"已更新外网网关并验证 Access 登录入口：https://{current.hostname}")


def connect_site() -> None:
    path = db.home() / "site.token"
    with db.connect() as conn:
        current = db.cloud(conn)
        if (
            not current
            or current.hostname != db.setting(conn, "site_host")
            or not path.is_file()
        ):
            raise RuntimeError("没有本机开通的站点，请先运行 bugpilot site")
    require_private(path.lstat(), path)
    binary = connector()
    check_origin()
    print(
        f"连接 https://{current.hostname}，按 Ctrl+C 停止。项目范围未改变。", flush=True
    )
    os.execve(
        binary,
        [
            binary,
            "tunnel",
            "--no-autoupdate",
            "--protocol",
            "quic",
            "run",
            "--token-file",
            str(path),
        ],
        {"HOME": str(db.home()), "PATH": os.defpath},
    )


def apply_site(options: SiteOptions) -> None:
    path = db.home() / "site.token"
    with db.connect() as conn:
        current = db.cloud(conn)
    pending = db.home() / "site.pending"
    if os.path.lexists(pending):
        raise RuntimeError(f"有未完成的开通记录，请先核查 {pending}，不要重复创建")
    if current or os.path.lexists(path):
        raise RuntimeError("已有 Access 配置或隧道凭据，拒绝覆盖")
    connector()
    check_origin()
    if not sys.stdin.isatty():
        raise RuntimeError("请在本机交互终端授权")
    print("将创建 Worker、Access 邮箱策略、VPC 服务和私有 Tunnel，不会切换项目范围。")
    secret = options.api_token.get_secret_value()
    if not secret:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                secret = getpass.getpass(
                    "Cloudflare API Token（仅本次使用，不保存）："
                ).strip()
            except (getpass.GetPassWarning, EOFError):
                raise RuntimeError("无法隐藏读取令牌，请使用本机交互终端") from None
        if (
            not secret
            or not secret.isascii()
            or not secret.isprintable()
            or " " in secret
        ):
            raise ValueError("API Token 格式无效")
    name = "bugpilot-" + secrets.token_hex(6)
    with (
        httpx.Client(
            base_url=f"https://api.cloudflare.com/client/v4/accounts/{options.account_id}/",
            headers={"Authorization": f"Bearer {secret}"},
            trust_env=False,
            timeout=30,
        ) as client,
        attempt(name) as undo,
    ):
        try:
            config, token = provision(client, name, options, undo)
        except (KeyError, TypeError, AttributeError) as exc:
            raise RuntimeError(
                "Cloudflare 返回数据不完整，请检查账号配置和权限"
            ) from exc
        with path.open("x") as stream:
            undo.callback(path.unlink, missing_ok=True)
            os.fchmod(stream.fileno(), 0o600)
            stream.write(token)
        with db.connect(write=True) as conn:
            if db.cloud(conn):
                raise RuntimeError("Access 配置已变化，拒绝覆盖")
            db.save_setting(conn, "cloudflare", config.model_dump_json())
            db.save_setting(conn, "site_host", config.hostname)
            conn.execute("DELETE FROM sessions WHERE entry='external'")
    print(f"已验证 Access 登录入口：https://{config.hostname}")
