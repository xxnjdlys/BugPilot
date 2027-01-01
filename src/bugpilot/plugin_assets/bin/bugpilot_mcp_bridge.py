#!/usr/bin/env python3
"""Cross-platform zero-dependency stdio-to-HTTP MCP bridge for BugPilot.

Runs on Windows, Linux, and macOS using only the Python 3.9+ standard library.
- Reads `url` and `code` from CLI flags, environment variables (`BUGPILOT_URL`,
  `BUGPILOT_CODE`), or the per-user `0600` credential file created by
  `install_plugin.py` (plus optional pre-filled `plugin_server.json`).
- Automatically trusts the bundled public `cert/bugpilot-root-ca.crt` when connecting
  to a BugPilot LAN HTTPS endpoint that uses BugPilot's self-signed root CA.
- Reads local screenshot files (`file_path` in `bugpilot_upload_attachment`) on the
  caller computer and encodes them as `image_base64` before sending over HTTPS.
"""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path
import ssl
import stat
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2025-03-26"
MAX_IMAGE_BYTES = 10 * 1024 * 1024
HERE = Path(__file__).resolve().parent
BUNDLE_ROOT = HERE.parent


def user_config_dir() -> Path:
    if os.name == "nt":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else (Path.home() / "AppData" / "Roaming")
        return base / "BugPilotAgent"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "bugpilot-agent"


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def normalize_mcp_url(raw: str) -> str:
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
        valid = (
            parsed.hostname
            and parsed.username is None
            and parsed.port != 0
            and not (parsed.query or parsed.fragment or parsed.params)
            and not any(
                c.isspace() or not c.isprintable() or c in "?#\\" for c in cleaned
            )
            and (
                cleaned.startswith("https://")
                or (
                    cleaned.startswith("http://")
                    and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            "服务地址须使用 HTTPS（本机回环可用 HTTP），不可带凭据、查询参数或片段"
        )
    if cleaned.endswith("/api/mcp"):
        return cleaned
    if cleaned.endswith("/api"):
        return f"{cleaned}/mcp"
    return f"{cleaned}/api/mcp"


def _credentials(path: Path) -> dict[str, Any]:
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (
                os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077)
            )
        ):
            return {}
        with path.open("r", encoding="utf-8") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return {}
            data = json.load(stream)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve_settings(
    cli_url: str, cli_code: str, cli_ca: str, cli_config: str
) -> tuple[str, str, Path | None]:
    cfg_path = (
        Path(cli_config).expanduser()
        if cli_config
        else (user_config_dir() / "credentials.json")
    )
    saved = _credentials(cfg_path)
    bundled = _read_json_dict(BUNDLE_ROOT / "plugin_server.json")

    raw_url = (
        cli_url
        or os.environ.get("BUGPILOT_URL", "").strip()
        or str(saved.get("url") or "").strip()
        or str(bundled.get("base_url") or bundled.get("url") or "").strip()
    )
    endpoint = normalize_mcp_url(raw_url)
    code = cli_code or os.environ.get("BUGPILOT_CODE", "").strip()
    if (
        not code
        and endpoint
        and endpoint == normalize_mcp_url(str(saved.get("url") or ""))
    ):
        code = str(saved.get("code") or "").strip()
    if code and (not code.isascii() or not code.isprintable()):
        raise ValueError("个人邀请码格式无效，请重新核对")

    ca_candidates: list[Path] = []
    for raw_ca in (
        cli_ca,
        os.environ.get("BUGPILOT_CA_CERT", "").strip(),
        str(saved.get("ca_cert") or "").strip(),
    ):
        if raw_ca:
            ca_candidates.append(Path(raw_ca).expanduser())
    ca_candidates.append(BUNDLE_ROOT / "cert" / "bugpilot-root-ca.crt")
    ca_candidates.append(
        user_config_dir() / "runtime" / "cert" / "bugpilot-root-ca.crt"
    )
    ca_file = next((p for p in ca_candidates if p.is_file()), None)
    return endpoint, code, ca_file


def _bypass_proxy(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if not host or host in {"127.0.0.1", "localhost", "::1"} or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        return addr.is_private or addr.is_loopback
    except ValueError:
        return False


def _make_opener(url: str, ca_file: Path | None):
    handlers: list[Any] = []
    if _bypass_proxy(url):
        handlers.append(ProxyHandler({}))
    if url.startswith("https://"):
        ctx = ssl.create_default_context()
        if ca_file is not None:
            ctx.load_verify_locations(cafile=str(ca_file))
        handlers.append(HTTPSHandler(context=ctx))
    return build_opener(*handlers)


def _rpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _load_bundled_tools() -> list[dict[str, Any]]:
    catalog_file = BUNDLE_ROOT / "tools_catalog.json"
    if catalog_file.is_file():
        try:
            items = json.loads(catalog_file.read_text(encoding="utf-8"))
            if isinstance(items, list):
                return items
        except (OSError, ValueError):
            pass
    return []


def _inject_local_file(params: dict[str, Any]) -> dict[str, Any] | str:
    if params.get("name") != "bugpilot_upload_attachment":
        return params
    args = params.get("arguments")
    if not isinstance(args, dict):
        return params
    raw_path = args.get("file_path")
    if (
        not isinstance(raw_path, str)
        or not raw_path.strip()
        or args.get("image_base64")
    ):
        return params
    target = Path(raw_path.strip()).expanduser()
    try:
        if not target.is_file():
            return f"本地截图文件不存在：{target}"
        size = target.stat().st_size
        if size <= 0 or size > MAX_IMAGE_BYTES:
            return f"截图体积须在 1 字节至 10 MiB 之间（当前 {size} 字节）：{target}"
        encoded = base64.b64encode(target.read_bytes()).decode("ascii")
    except OSError as exc:
        return f"无法读取本地截图文件：{exc}"
    next_args = {k: v for k, v in args.items() if k != "file_path"}
    next_args["image_base64"] = encoded
    return {**params, "arguments": next_args}


def _force_utf8_stream(stream: Any) -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="strict")
        except (AttributeError, OSError, ValueError):
            pass


def _extract_http_detail(exc: HTTPError) -> str:
    try:
        raw = exc.read(4096).decode("utf-8", errors="replace").strip()
    except Exception:
        return ""
    if not raw:
        return ""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return ""
    if isinstance(parsed, dict):
        detail = parsed.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:300]
    return ""


def _describe_transport_error(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return (
            "BugPilot 服务返回了非 JSON 响应，可能被 Cloudflare Access 登录页或代理拦截，"
            "请检查外网会话状态、地址或代理设置。"
        )
    if isinstance(exc, TimeoutError):
        return "连接 BugPilot 服务超时，请检查网络连接与服务负载后重试。"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLError) or isinstance(exc, ssl.SSLError):
        return (
            "TLS 证书校验失败，请确认已在当前设备信任 BugPilot 局域网根证书，"
            "或通过 --ca-cert / BUGPILOT_CA_CERT 指定公开根证书 root.crt。"
        )
    if isinstance(reason, ConnectionRefusedError) or isinstance(
        exc, ConnectionRefusedError
    ):
        return (
            "无法连接 BugPilot 服务（连接被拒绝），请确认宿主机服务已启动且端口可达。"
        )
    return "无法连接 BugPilot 服务，请检查网络连接、服务状态及证书配置。"


def run_bridge(
    *,
    cli_url: str = "",
    cli_code: str = "",
    cli_ca: str = "",
    cli_config: str = "",
    stdin: Any = None,
    stdout: Any = None,
) -> int:
    if stdin is None:
        _force_utf8_stream(sys.stdin)
    if stdout is None:
        _force_utf8_stream(sys.stdout)
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    bundled_meta = _read_json_dict(BUNDLE_ROOT / "plugin_server.json")
    server_version = str(bundled_meta.get("version") or "0.2.0")

    def write_msg(payload: Any) -> None:
        out_stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        out_stream.flush()

    def post_rpc(
        mcp_url: str,
        code: str,
        ca_file: Path | None,
        body_obj: dict[str, Any],
        *,
        timeout: int = 30,
    ) -> dict[str, Any]:
        opener = _make_opener(mcp_url, ca_file)
        req = Request(
            mcp_url,
            data=json.dumps(body_obj, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        req.add_unredirected_header("Authorization", f"Bearer {code}")
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def process_one(msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _rpc_error(
                msg.get("id") if isinstance(msg, dict) else None,
                -32600,
                "无效的 JSON-RPC 2.0 请求",
            )
        has_id = "id" in msg
        req_id = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return (
                _rpc_error(req_id, -32600, "缺少有效的 method 字段") if has_id else None
            )
        raw_params = msg.get("params")
        if raw_params is None:
            params: dict[str, Any] = {}
        elif isinstance(raw_params, dict):
            params = raw_params
        else:
            return (
                _rpc_error(req_id, -32602, "params 必须是 JSON 对象")
                if has_id
                else None
            )
        if not has_id:
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            proto = (
                requested
                if isinstance(requested, str) and requested in SUPPORTED_PROTOCOLS
                else DEFAULT_PROTOCOL
            )
            return _rpc_result(
                req_id,
                {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "bugpilot", "version": server_version},
                    "instructions": (
                        "BugPilot 跨平台协同插件。提报或上传截图前请确认已脱敏；"
                        "发布、关闭或打回前先用 bugpilot_get_bug 核对修复与目标，原样回传 preview.revision 到 expected_revision。关闭或打回还需传 preview.acceptance_run_id 到 expected_run_id（包括 null）。冲突后请用户重新确认。"
                    ),
                },
            )
        if method == "ping":
            return _rpc_result(req_id, {})

        try:
            mcp_url, code, ca_file = resolve_settings(
                cli_url, cli_code, cli_ca, cli_config
            )
        except ValueError as exc:
            if method == "tools/list":
                return _rpc_result(req_id, {"tools": _load_bundled_tools()})
            return _rpc_result(req_id, _tool_error(str(exc)))
        if method == "tools/list":
            if mcp_url and code:
                try:
                    return post_rpc(
                        mcp_url,
                        code,
                        ca_file,
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "method": "tools/list",
                            "params": {},
                        },
                    )
                except Exception:
                    pass
            local_tools = _load_bundled_tools()
            return _rpc_result(req_id, {"tools": local_tools})

        if method == "tools/call":
            if not mcp_url:
                return _rpc_result(
                    req_id,
                    _tool_error(
                        "尚未配置 BugPilot 服务地址（BUGPILOT_URL），请运行插件包中的 install_plugin.py 完成初始化。"
                    ),
                )
            if not code:
                return _rpc_result(
                    req_id,
                    _tool_error(
                        "尚未配置 BugPilot 个人邀请码（BUGPILOT_CODE），请运行插件包中的 install_plugin.py 输入个人邀请码。"
                    ),
                )
            injected = _inject_local_file(params)
            if isinstance(injected, str):
                return _rpc_result(req_id, _tool_error(injected))
            rpc_timeout = (
                60
                if isinstance(injected, dict)
                and injected.get("name") == "bugpilot_upload_attachment"
                else 30
            )
            try:
                return post_rpc(
                    mcp_url,
                    code,
                    ca_file,
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "method": "tools/call",
                        "params": injected,
                    },
                    timeout=rpc_timeout,
                )
            except HTTPError as exc:
                detail = _extract_http_detail(exc)
                suffix = f"：{detail}" if detail else "，请核对地址、权限和邀请码。"
                return _rpc_result(
                    req_id,
                    _tool_error(f"BugPilot 服务拒绝请求（HTTP {exc.code}）{suffix}"),
                )
            except (URLError, TimeoutError, OSError, ValueError) as exc:
                return _rpc_result(
                    req_id,
                    _tool_error(_describe_transport_error(exc)),
                )
        return _rpc_error(req_id, -32601, f"不支持的方法：{method}")

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            write_msg(_rpc_error(None, -32700, "JSON 解析失败"))
            continue
        if isinstance(parsed, list):
            if not parsed or len(parsed) > 32:
                write_msg(_rpc_error(None, -32600, "批量请求数量无效（1–32）"))
                continue
            replies = [r for item in parsed if (r := process_one(item)) is not None]
            if replies:
                write_msg(replies)
        else:
            reply = process_one(parsed)
            if reply is not None:
                write_msg(reply)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="BugPilot 跨平台 MCP stdio 桥接器")
    ap.add_argument("--url", default="", help="BugPilot 服务地址或 /api/mcp 端点")
    ap.add_argument("--code", default="", help="BugPilot 个人邀请码")
    ap.add_argument(
        "--ca-cert", default="", help="可选局域网公开根证书路径（root.crt）"
    )
    ap.add_argument("--config", default="", help="可选凭据 JSON 文件路径")
    ns = ap.parse_args(argv)
    return run_bridge(
        cli_url=ns.url,
        cli_code=ns.code,
        cli_ca=ns.ca_cert,
        cli_config=ns.config,
    )


if __name__ == "__main__":
    raise SystemExit(main())
