"""LAN custom domain (ACME DNS-01) and local root CA certificate CLI commands."""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
from pathlib import Path

from .. import cert, db, domain
from ..cli_ui import Option, UI, shorten_path
from .diagnostics import _LOOPBACK_HINT, refresh_qr_codes


def _confirm(question: str, *, default: bool = False, ui: UI | None = None) -> bool:
    return (ui or UI()).confirm(question, default=default)


confirm = _confirm


def _print_ascii_qr(url: str) -> None:
    import qrcode

    code = qrcode.QRCode(border=2)
    code.add_data(url)
    code.make(fit=True)
    buf = io.StringIO()
    code.print_ascii(out=buf, invert=True)
    for line in buf.getvalue().splitlines():
        print(f"  {line}")


def _prompt_secret(prompt_text: str) -> str:
    import getpass
    import warnings

    if not sys.stdin.isatty():
        raise domain.DomainError("请在本机交互终端隐藏输入凭据")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            value = getpass.getpass(prompt_text).strip()
        except (getpass.GetPassWarning, EOFError):
            raise domain.DomainError("无法隐藏读取凭据，请使用本机交互终端") from None
    if not value:
        raise domain.DomainError("凭据不能为空")
    return value


def _render_domain_status(
    summary: dict[str, object], ui: UI, *, as_json: bool = False
) -> None:
    if as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if not summary.get("configured"):
        if summary.get("error"):
            ui.warn(f"局域网自有域名配置异常：{summary['error']}")
        else:
            ui.note(
                "尚未配置局域网自有域名（当前使用 Caddy 局域网自签根证书）。"
                "运行 bugpilot domain set 可接入阿里云 DNS 或 Cloudflare DNS 自动签发受信任的 HTTPS 证书。"
            )
        return
    provider_label = (
        "阿里云 DNS (Alidns)"
        if summary.get("provider") == "aliyun"
        else "Cloudflare DNS"
    )
    cert_ready = bool(summary.get("cert_ready"))
    days = int(summary.get("days_left") or 0)
    is_wild = bool(summary.get("wildcard"))
    base_host = str(summary.get("hostname") or "")
    active_host = str(summary.get("active_hostname") or base_host)
    aliases = summary.get("aliases") if isinstance(summary.get("aliases"), list) else []
    pending_alias = str(summary.get("pending_alias") or "")
    prefix = str(summary.get("fallback_prefix") or domain.DEFAULT_FALLBACK_PREFIX)
    if ui.styled:
        scope_label = f"*.{base_host} + {base_host}" if is_wild else base_host
        ui.section("局域网域名受信任的 HTTPS 证书", scope_label)
        ui.kv(
            "当前生效入口",
            ui.cyan(str(summary.get("url") or "")),
            status="ok" if cert_ready else "warn",
            label_width=12,
        )
        ui.kv(
            "DNS 服务商",
            f"{provider_label}（主域 {summary.get('zone_name') or '—'}）",
            label_width=12,
        )
        ui.kv(
            "当前私网 IP",
            str(summary.get("lan_ip") or summary.get("last_ip") or "—"),
            label_width=12,
        )
        if aliases:
            alias_lines = []
            for item in aliases:
                if not isinstance(item, dict):
                    continue
                raw_key = str(item.get("key") or item.get("cidr") or "")
                key_label = (
                    f"路由器 {raw_key.removeprefix('gw:')}"
                    if raw_key.startswith("gw:")
                    else raw_key
                )
                tail = f"（{item['last_ip']}）" if item.get("last_ip") else ""
                alias_lines.append(f"{key_label} → {item['hostname']}{tail}")
            ui.kv(
                "网络别名",
                "  |  ".join(alias_lines),
                label_width=12,
            )
        elif is_wild:
            ui.kv(
                "网络别名",
                ui.dim(
                    "未设置（切换 Wi-Fi 后运行 bugpilot restart 可一键绑定 office / home）"
                ),
                label_width=12,
            )
        if is_wild:
            seq = int(summary.get("lan_seq") or 0)
            ui.kv(
                "递增零缓存代号",
                f"{prefix}1、{prefix}2…（当前计数 {seq}）",
                label_width=12,
            )
        if pending_alias and pending_alias != active_host:
            ui.kv(
                "缓存过渡中",
                ui.yellow(
                    f"临时使用零缓存入口 {active_host}，待 {pending_alias} 缓存过期后自动切回"
                ),
                status="warn",
                label_width=12,
            )
        ui.kv(
            "证书状态",
            ui.green(
                f"{'通配符' if is_wild else '单域名'}有效 · 剩余 {days} 天（到期 {str(summary.get('not_after') or '')[:10]}）"
            )
            if cert_ready
            else ui.red("无效或缺失，请运行 bugpilot domain renew"),
            status="ok" if cert_ready else "err",
            label_width=12,
        )
        if summary.get("issuer"):
            ui.kv("签发机构", str(summary["issuer"]), label_width=12)
        if summary.get("last_error"):
            ui.kv(
                "最近错误",
                ui.yellow(str(summary["last_error"])),
                status="warn",
                label_width=12,
            )
    else:
        print(
            f"局域网自有域名：{base_host}{'（含通配符 *.' + base_host + '）' if is_wild else ''}（{provider_label}）"
        )
        print(f"当前访问地址：{summary.get('url')}")
        print(f"私网 IP：{summary.get('lan_ip') or summary.get('last_ip') or '—'}")
        if aliases:
            for item in aliases:
                if isinstance(item, dict):
                    tail = f" -> {item['last_ip']}" if item.get("last_ip") else ""
                    print(f"网段别名：{item['cidr']} => {item['hostname']}{tail}")
        if pending_alias and pending_alias != active_host:
            print(
                f"缓存过渡：当前使用 {active_host}，待 {pending_alias} 缓存过期后自动切回"
            )
        print(
            f"证书状态：{'有效' if cert_ready else '无效'}（剩余 {days} 天，到期 {summary.get('not_after') or '—'}）"
        )
        if summary.get("last_error"):
            print(f"最近错误：{summary['last_error']}")


def _domain_set_wizard(
    ui: UI,
    *,
    provider: str | None = None,
    hostname: str | None = None,
    email: str = "",
    lan_ip: str = "",
    wildcard: bool = True,
    alias: str = "",
    cidr: str = "",
    fallback_prefix: str = domain.DEFAULT_FALLBACK_PREFIX,
) -> domain.CertInfo:
    existing_cfg: domain.DomainConfig | None = None
    try:
        existing_cfg = domain.load_config()
    except domain.DomainError:
        existing_cfg = None

    if ui.styled and ui.raw_tty:
        ui.section(
            "配置局域网域名受信任的 HTTPS 证书",
            "自动维护私网 A 记录 + Let's Encrypt ACME DNS-01 通配符证书（免装根证书）",
        )
    chosen_provider = provider
    if not chosen_provider:
        if ui.interactive:
            chosen_provider = ui.select(
                "选择域名所在的 DNS 服务商",
                [
                    Option(
                        "aliyun",
                        "阿里云 DNS（Alidns）",
                        "支持单域名最小权限 RAM 子账号 AccessKey（无需迁至 Cloudflare）",
                    ),
                    Option(
                        "cloudflare",
                        "Cloudflare DNS",
                        "支持单域名 Zone:DNS:Edit 最小权限 API Token（自动设灰云 DNS-Only）",
                    ),
                ],
                allow_cancel=True,
            )
            if not chosen_provider:
                raise KeyboardInterrupt
        elif existing_cfg is not None:
            chosen_provider = existing_cfg.provider
        else:
            raise domain.DomainError("非交互模式下请指定 --provider aliyun|cloudflare")

    target_host = hostname
    if not target_host:
        if not ui.interactive:
            raise domain.DomainError("非交互模式下请指定 --hostname <域名>")
        target_host = ui.text_input("局域网基准域名（例如 bugpilot.example.com）：")
    clean_host = domain.normalize_hostname(target_host)

    reuse_existing = (
        existing_cfg is not None and existing_cfg.provider == chosen_provider
    )
    access_key_id = ""
    access_key_secret = ""
    api_token = ""
    if chosen_provider == "aliyun":
        access_key_id = os.getenv("BUGPILOT_ALIYUN_ACCESS_KEY_ID", "").strip()
        access_key_secret = os.getenv("BUGPILOT_ALIYUN_ACCESS_KEY_SECRET", "").strip()
        if (
            not access_key_id
            and not access_key_secret
            and reuse_existing
            and existing_cfg
        ):
            access_key_id = existing_cfg.access_key_id
            access_key_secret = existing_cfg.access_key_secret
        else:
            if not ui.can_confirm and not (access_key_id and access_key_secret):
                raise domain.DomainError(
                    "非交互模式需要 BUGPILOT_ALIYUN_ACCESS_KEY_ID 和 BUGPILOT_ALIYUN_ACCESS_KEY_SECRET"
                )
            ui.note(
                "请使用仅授权该单域名 alidns 记录读写的 RAM 子账号 AccessKey（勿用主账号密钥）。"
            )
            if not access_key_id:
                access_key_id = ui.text_input("阿里云 RAM AccessKey ID：").strip()
            if not access_key_secret:
                access_key_secret = _prompt_secret(
                    "阿里云 RAM AccessKey Secret（隐藏输入）："
                )
    else:
        api_token = os.getenv("BUGPILOT_CF_DNS_TOKEN", "").strip()
        if not api_token and reuse_existing and existing_cfg:
            api_token = existing_cfg.api_token
        else:
            if not ui.can_confirm and not api_token:
                raise domain.DomainError("非交互模式需要 BUGPILOT_CF_DNS_TOKEN")
            ui.note(
                "请使用仅授予目标域名 Zone → DNS → Edit 单一权限的 Cloudflare API Token。"
            )
            if not api_token:
                api_token = _prompt_secret("Cloudflare DNS API Token（隐藏输入）：")

    clean_prefix = domain.normalize_fallback_prefix(fallback_prefix)
    merged_aliases: dict[str, str] = (
        dict(existing_cfg.aliases) if (existing_cfg is not None and wildcard) else {}
    )
    if alias.strip():
        if not wildcard:
            raise domain.DomainError(
                "使用 --alias 子域别名时须启用通配符证书（不能传 --no-wildcard）"
            )
        target_cidr = domain.normalize_cidr(cidr or lan_ip or db.lan_ip())
        alias_label = domain.normalize_alias(alias, fallback_prefix=clean_prefix)
        for old_cidr, old_label in list(merged_aliases.items()):
            if old_label == alias_label and old_cidr != target_cidr:
                del merged_aliases[old_cidr]
        merged_aliases[target_cidr] = alias_label

    cfg = domain.DomainConfig(
        provider=chosen_provider,  # type: ignore[arg-type]
        hostname=clean_host,
        access_key_id=access_key_id,
        access_key_secret=access_key_secret,
        api_token=api_token,
        acme_email=email.strip() or (existing_cfg.acme_email if existing_cfg else ""),
        wildcard=bool(wildcard),
        aliases=tuple(sorted(merged_aliases.items())),
        fallback_prefix=clean_prefix,
    )
    cert_label = f"{clean_host} + *.{clean_host}" if wildcard else clean_host
    with ui.spinner(
        f"正在通过 Let's Encrypt DNS-01 签发 {cert_label} 证书并同步局域网解析…"
    ):
        cert_info = domain.setup_domain(cfg, lan_ip=lan_ip or None, reload_caddy=True)
    refresh_qr_codes()
    ip = lan_ip or db.lan_ip()
    active_host = domain.active_hostname() or clean_host
    dns_diag = domain.diagnose_dns(active_host, ip)
    ui.ok(
        f"受信任的证书已就绪：https://{active_host}:{db.lan_port()}（{'通配符' if cert_info.wildcard else '单域名'} · 剩余 {cert_info.days_left} 天，自动续期已启用）"
    )
    if dns_diag.get("ok"):
        ui.ok(f"本机 DNS 解析自检通过：{active_host} → {ip}")
    else:
        ui.warn(str(dns_diag.get("detail") or f"本机当前尚未解析到私网 IP {ip}"))
    return cert_info


def _run_domain_cli(args: argparse.Namespace, ui: UI) -> int:
    action = getattr(args, "domain_action", None) or "show"
    as_json = bool(getattr(args, "as_json", False))
    try:
        if action == "show":
            _render_domain_status(domain.status_summary(), ui, as_json=as_json)
            return 0
        if action == "set":
            cert_info = _domain_set_wizard(
                ui,
                provider=getattr(args, "provider", None),
                hostname=getattr(args, "hostname", None),
                email=str(getattr(args, "email", "") or ""),
                lan_ip=str(getattr(args, "ip", "") or ""),
                wildcard=bool(getattr(args, "wildcard", True)),
                alias=str(getattr(args, "alias", "") or ""),
                cidr=str(getattr(args, "cidr", "") or ""),
                fallback_prefix=str(
                    getattr(args, "fallback_prefix", domain.DEFAULT_FALLBACK_PREFIX)
                    or domain.DEFAULT_FALLBACK_PREFIX
                ),
            )
            if as_json:
                print(json.dumps(domain.status_summary(), ensure_ascii=False, indent=2))
            else:
                del cert_info
            return 0
        if action == "alias":
            sub = getattr(args, "alias_action", None) or "list"
            if sub == "list":
                summary = domain.status_summary()
                aliases = (
                    summary.get("aliases")
                    if isinstance(summary.get("aliases"), list)
                    else []
                )
                if as_json:
                    print(
                        json.dumps(
                            {
                                "hostname": summary.get("hostname", ""),
                                "wildcard": bool(summary.get("wildcard", False)),
                                "aliases": aliases,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                elif not summary.get("configured"):
                    ui.note("尚未配置局域网自有域名，请先运行 bugpilot domain set。")
                elif not aliases:
                    ui.note(
                        "尚未配置网段别名。示例：bugpilot domain alias set home（或加 --cidr 192.168.202.0/24）。"
                    )
                else:
                    for item in aliases:
                        if isinstance(item, dict):
                            last = (
                                f"（最近 IP {item['last_ip']}）"
                                if item.get("last_ip")
                                else ""
                            )
                            ui.write(f"{item['cidr']}  →  {item['hostname']}{last}")
                return 0
            if sub == "set":
                cidr_val, fqdn, sync_res = domain.set_alias(
                    str(getattr(args, "alias", "") or ""),
                    str(getattr(args, "cidr", "") or "") or None,
                )
                if sync_res is not None:
                    refresh_qr_codes()
                payload = {
                    "cidr": cidr_val,
                    "hostname": fqdn,
                    "synced": sync_res is not None,
                    "active_hostname": sync_res.active_hostname
                    if sync_res is not None
                    else domain.active_hostname(),
                }
                if as_json:
                    print(json.dumps(payload, ensure_ascii=False, indent=2))
                else:
                    ui.ok(f"已绑定网段别名：{cidr_val} → {fqdn}")
                    if sync_res is not None:
                        ui.ok(
                            f"当前生效入口：https://{sync_res.active_hostname}:{db.lan_port()}（{sync_res.ip}）"
                        )
                return 0
            if sub == "remove":
                removed_pair = domain.remove_alias(
                    str(getattr(args, "target", "") or "")
                )
                if as_json:
                    print(
                        json.dumps(
                            {
                                "removed": removed_pair is not None,
                                "cidr": removed_pair[0] if removed_pair else "",
                                "alias": removed_pair[1] if removed_pair else "",
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                elif removed_pair is not None:
                    ui.ok(f"已移除网段别名：{removed_pair[0]}（{removed_pair[1]}）")
                else:
                    ui.note("未找到匹配的网段别名。")
                return 0
            return 0
        if action == "renew":
            with ui.spinner("正在通过 ACME DNS-01 续期局域网域名证书…"):
                info = domain.renew_domain(reload_caddy=True)
            if as_json:
                print(json.dumps(domain.status_summary(), ensure_ascii=False, indent=2))
            else:
                ui.ok(
                    f"证书续期成功：{info.hostname}（{'通配符' if info.wildcard else '单域名'} · 剩余 {info.days_left} 天）"
                )
            return 0
        if action == "sync-dns":
            quiet = bool(getattr(args, "quiet", False))
            if domain.load_config() is None:
                if not quiet and not as_json:
                    ui.note("尚未配置局域网自有域名，已跳过 DNS 同步。")
                elif as_json:
                    print(
                        json.dumps(
                            {"synced": False, "configured": False}, ensure_ascii=False
                        )
                    )
                return 0
            res = domain.sync_dns_detail(getattr(args, "ip", "") or None)
            if as_json:
                print(
                    json.dumps(
                        {
                            "synced": True,
                            "ip": res.ip,
                            "active_hostname": res.active_hostname,
                            "alias_hostname": res.alias_hostname,
                            "ephemeral_hostname": res.ephemeral_hostname,
                            "used_ephemeral": res.used_ephemeral,
                            "cleaned_hosts": list(res.cleaned_hosts),
                        },
                        ensure_ascii=False,
                    )
                )
            elif not quiet:
                url = f"https://{res.active_hostname}:{db.lan_port()}"
                if res.used_ephemeral and res.alias_hostname:
                    ui.ok(
                        f"已同步 {res.alias_hostname} → {res.ip}，同时启用零缓存入口 {url}（缓存过期后自动切回别名）"
                    )
                else:
                    ui.ok(f"已同步局域网域名 {url} → {res.ip}")
            return 0
        if action == "remove":
            if not getattr(args, "yes", False) and (as_json or not ui.can_confirm):
                raise domain.DomainError(
                    "移除自有域名和本地证书需要明确同意，非交互模式请传 --yes"
                )
            if not getattr(args, "yes", False) and not confirm(
                "确认移除本机自有域名配置与 Let's Encrypt 证书，并切回 Caddy 局域网自签根证书？",
                default=False,
                ui=ui,
            ):
                return 0
            removed = domain.remove_domain(reload_caddy=True)
            if removed:
                refresh_qr_codes()
            if as_json:
                print(json.dumps({"removed": removed}, ensure_ascii=False))
            elif removed:
                ui.ok(
                    "已移除自有域名配置并切回局域网自签根证书（云端旧 A 记录可按需手动清理）。"
                )
            else:
                ui.note("本机尚未配置自有局域网域名。")
            return 0
    except domain.DomainError as exc:
        raise RuntimeError(str(exc)) from None
    return 0


def _run_cert_cli(args: argparse.Namespace, ui: UI) -> int:
    action = getattr(args, "cert_action", None) or "show"
    as_json = bool(getattr(args, "as_json", False))
    base_url = db.lan_url()
    setup_url = db.lan_cert_url()
    loopback_only = not bool(db.lan_ip())

    if action == "export":
        item = cert.require_root_cert()
        label = db.lan_ip() or db.lan_host()
        dest = Path(getattr(args, "target", "bugpilot-cert") or "bugpilot-cert")
        written = cert.export_bundle(item, dest, lan_label=label)
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dir": str(dest.expanduser().resolve()),
                        "files": [str(p) for p in written],
                        "sha256": item.sha256,
                        "fingerprint": item.fingerprint,
                        "short_code": item.short_code,
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if ui.styled:
            ui.banner("已导出局域网公开根证书", item.short_code)
            ui.kv("导出目录", str(dest.expanduser().resolve()), label_width=10)
            ui.kv("核对码", item.short_code, label_width=10)
            ui.kv("SHA-256", item.fingerprint, label_width=10)
            for file_path in written:
                ui.ok(file_path.name)
            ui.note(
                "仅包含公开 CA 证书，未包含私钥；可通过 AirDrop 或企业微信发送给测试设备。"
            )
            ui.end()
        else:
            print(f"导出目录：{dest.expanduser().resolve()}")
            print(f"核对码：{item.short_code}")
            print(f"SHA-256：{item.fingerprint}")
            for file_path in written:
                print(f"- {file_path}")
        return 0

    if action == "trust-mac":
        if sys.platform != "darwin":
            raise RuntimeError("trust-mac 仅适用于 macOS")
        item = cert.require_root_cert()
        if not ui.can_confirm:
            raise ValueError(
                "修改本机登录钥匙串证书信任必须在交互终端核对指纹并手动确认"
            )
        keychain = Path.home() / "Library/Keychains/login.keychain-db"
        if ui.styled:
            ui.banner("信任 BugPilot 局域网根证书", item.short_code)
            ui.kv("证书路径", shorten_path(str(item.path)), label_width=10)
            ui.kv("证书主体", item.subject, label_width=10)
            ui.kv("核对码", item.short_code, label_width=10)
            ui.kv("SHA-256", item.fingerprint, label_width=10)
            ui.kv("目标钥匙串", shorten_path(str(keychain)), label_width=10)
            ui.note(
                "仅添加当前用户的 SSL 信任（不使用 sudo），完成后请重启浏览器生效。"
            )
            ui.bar()
        else:
            print(f"证书路径：{item.path}")
            print(f"核对码：{item.short_code}")
            print(f"SHA-256：{item.fingerprint}")
        if not ui.confirm(
            "确认指纹无误并将该根证书加入当前用户 SSL 信任？", default=False
        ):
            raise KeyboardInterrupt
        res = subprocess.run(
            [
                "/usr/bin/security",
                "add-trusted-cert",
                "-r",
                "trustRoot",
                "-p",
                "ssl",
                "-k",
                str(keychain),
                str(item.path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip() or f"exit {res.returncode}"
            raise RuntimeError(f"添加钥匙串信任失败：{detail}")
        verify_url = f"https://127.0.0.1:{db.lan_port()}/healthz"
        check = subprocess.run(
            ["/usr/bin/curl", "--noproxy", "*", "-fsS", verify_url],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        verified = check.returncode == 0
        if ui.styled:
            if verified:
                ui.ok(f"已添加信任并通过严格 HTTPS 校验：{verify_url}")
            else:
                ui.warn(
                    f"已添加钥匙串信任，但 {verify_url} 校验未通过（请确认 BugPilot Caddy 已启动）"
                )
            ui.note("请完全退出并重新打开浏览器以使新信任生效。")
            ui.end()
        else:
            print(
                "已添加信任并通过 HTTPS 校验。"
                if verified
                else "已添加信任，但本机 HTTPS 校验未通过，请检查服务状态。"
            )
        return 0 if verified else 1

    item = cert.load_root_cert()
    if as_json:
        if item is None:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "available": False,
                        "loopback_only": loopback_only,
                        "setup_url": setup_url,
                        "error_kind": "unavailable",
                        "error": "局域网根证书尚未生成，请先启动 BugPilot 服务",
                    },
                    ensure_ascii=False,
                )
            )
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "available": True,
                    "loopback_only": loopback_only,
                    "path": str(item.path),
                    "subject": item.subject,
                    "not_before": item.not_before,
                    "not_after": item.not_after,
                    "sha256": item.sha256,
                    "fingerprint": item.fingerprint,
                    "short_code": item.short_code,
                    "setup_url": setup_url,
                    "mac_command": cert.mac_trust_command(base_url, item.sha256),
                    "windows_command": cert.windows_trust_command(
                        base_url, item.sha256
                    ),
                },
                ensure_ascii=False,
            )
        )
        return 0

    if item is None:
        raise cert.CertUnavailableError(
            "局域网根证书尚未生成或不可读，请先启动 BugPilot 服务（bugpilot start）"
        )

    validity = (
        f"{item.not_before} 至 {item.not_after}"
        if item.not_before and item.not_after
        else "长期有效"
    )
    if ui.styled:
        ui.banner("局域网根证书与设备安装", item.short_code)
        ui.kv("引导页", setup_url, label_width=10)
        ui.kv("核对码", item.short_code, label_width=10)
        ui.kv("SHA-256", item.fingerprint, label_width=10)
        ui.kv("证书主体", item.subject, label_width=10)
        ui.kv("有效期", validity, label_width=10)
        ui.kv("证书路径", shorten_path(str(item.path)), label_width=10)
        if loopback_only:
            ui.warn(_LOOPBACK_HINT)
        else:
            ui.note(
                "手机或其他电脑打开上方引导页（首次遇浏览器不安全提示，点「显示详细信息→访问此网站」或「高级→继续前往」即可进入），按平台提示安装一次即可免告警预览。"
            )
        ui.note(
            "本机快捷信任：bugpilot cert trust-mac ｜ 离线导出文件：bugpilot cert export"
        )
        ui.end()
    else:
        print(f"引导页：{setup_url}")
        print(f"核对码：{item.short_code}")
        print(f"SHA-256：{item.fingerprint}")
        print(f"证书主体：{item.subject}")
        print(f"有效期：{validity}")
        print(f"证书路径：{item.path}")
    if not getattr(args, "no_qr", False) and not loopback_only:
        print()
        _print_ascii_qr(setup_url)
    return 0
