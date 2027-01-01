"""BugPilot LAN root CA inspection, packaging (.mobileconfig/.crt/.cer) and setup guide.

Only ever reads the public CA certificate file at the fixed managed Caddy PKI path
(`caddy/data/caddy/pki/authorities/local/root.crt`); never touches `root.key` or accepts
caller-supplied paths.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import html
import io
import os
from pathlib import Path
import plistlib
import re
import shlex
import ssl
import stat
import subprocess
import uuid

from . import db

CA_RELATIVE_PATH = Path("caddy/data/caddy/pki/authorities/local/root.crt")
MAX_CERT_BYTES = 64 * 1024
_PEM_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----\s+[A-Za-z0-9+/=\s]+?\s+-----END CERTIFICATE-----",
    re.ASCII,
)
_OPENSSL = "/usr/bin/openssl"


class CertUnavailableError(RuntimeError):
    """Raised when the managed Caddy local root CA certificate is missing or invalid."""


@dataclass(frozen=True)
class RootCert:
    path: Path
    pem_bytes: bytes
    der_bytes: bytes
    sha256: str
    fingerprint: str
    short_code: str
    subject: str
    not_before: str
    not_after: str

    @property
    def pem_sha256(self) -> str:
        return hashlib.sha256(self.pem_bytes).hexdigest().lower()


def cert_path() -> Path:
    return db.home() / CA_RELATIVE_PATH


def _parse_openssl_metadata(pem_bytes: bytes) -> tuple[str, str, str]:
    if not Path(_OPENSSL).is_file():
        return "", "", ""
    try:
        res = subprocess.run(
            [_OPENSSL, "x509", "-noout", "-subject", "-dates"],
            input=pem_bytes,
            capture_output=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", "", ""
    if res.returncode != 0:
        return "", "", ""
    text = res.stdout.decode("utf-8", "replace")
    subject = ""
    not_before = ""
    not_after = ""
    for line in text.splitlines():
        if line.startswith("subject="):
            raw = line.split("=", 1)[1].strip()
            cn = re.search(r"CN\s*=\s*([^,/]+)", raw)
            subject = cn.group(1).strip() if cn else raw
        elif line.startswith("notBefore="):
            not_before = line.split("=", 1)[1].strip()
        elif line.startswith("notAfter="):
            not_after = line.split("=", 1)[1].strip()
    return subject, not_before, not_after


def load_root_cert() -> RootCert | None:
    """Safely read the public Caddy root CA certificate; returns None when absent/invalid."""
    path = cert_path()
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    if info.st_size <= 0 or info.st_size > MAX_CERT_BYTES:
        return None
    # Verify no symlinked parent inside BUGPILOT_HOME -> root.crt.
    root = db.home().resolve()
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_relative_to(root):
        return None
    try:
        raw = resolved.read_bytes()
    except OSError:
        return None
    if len(raw) > MAX_CERT_BYTES:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    match = _PEM_RE.search(text)
    if not match:
        return None
    pem_text = match.group(0).strip() + "\n"
    try:
        der = ssl.PEM_cert_to_DER_cert(pem_text)
    except ValueError:
        return None
    if not der:
        return None
    pem_bytes = pem_text.encode("ascii")
    sha256 = hashlib.sha256(der).hexdigest().lower()
    upper = sha256.upper()
    fingerprint = ":".join(upper[i : i + 2] for i in range(0, len(upper), 2))
    short_code = f"{upper[:4]}·{upper[4:8]}"
    subject, not_before, not_after = _parse_openssl_metadata(pem_bytes)
    return RootCert(
        path=resolved,
        pem_bytes=pem_bytes,
        der_bytes=der,
        sha256=sha256,
        fingerprint=fingerprint,
        short_code=short_code,
        subject=subject or "BugPilot Local CA",
        not_before=not_before,
        not_after=not_after,
    )


def require_root_cert() -> RootCert:
    item = load_root_cert()
    if item is None:
        raise CertUnavailableError(
            "局域网根证书尚未生成或不可读，请先启动 BugPilot 局域网服务（Caddy）"
        )
    return item


def build_mobileconfig(item: RootCert, *, lan_label: str = "") -> bytes:
    """Build an unsigned Apple .mobileconfig embedding the public root CA certificate."""
    short_id = item.sha256[:12]
    root_uuid = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"bugpilot:ca:{item.sha256}:root")
    ).upper()
    profile_uuid = str(
        uuid.uuid5(uuid.NAMESPACE_URL, f"bugpilot:ca:{item.sha256}:profile")
    ).upper()
    host_note = f"（{lan_label}）" if lan_label else ""
    payload = {
        "PayloadContent": [
            {
                "PayloadCertificateFileName": "bugpilot-root-ca.cer",
                "PayloadContent": item.der_bytes,
                "PayloadDescription": (
                    f"BugPilot 局域网 HTTPS 根证书（核对码：{item.short_code}）"
                ),
                "PayloadDisplayName": "BugPilot 局域网根证书",
                "PayloadIdentifier": f"local.bugpilot.ca.root.{short_id}",
                "PayloadType": "com.apple.security.root",
                "PayloadUUID": root_uuid,
                "PayloadVersion": 1,
            }
        ],
        "PayloadDescription": (
            f"用于信任本机 BugPilot{host_note} 签发的局域网 HTTPS 与预览证书。"
            f"安装前请核对 SHA-256 指纹：{item.fingerprint}"
        ),
        "PayloadDisplayName": "BugPilot 局域网 HTTPS 根证书",
        "PayloadIdentifier": f"local.bugpilot.ca.profile.{short_id}",
        "PayloadOrganization": "BugPilot",
        "PayloadRemovalDisallowed": False,
        "PayloadType": "Configuration",
        "PayloadUUID": profile_uuid,
        "PayloadVersion": 1,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def qr_png(url: str) -> bytes:
    import qrcode

    code = qrcode.QRCode(border=3, box_size=9)
    code.add_data(url)
    buf = io.BytesIO()
    code.make_image().save(buf, format="PNG")
    return buf.getvalue()


def mac_trust_command(base_url: str, sha256: str) -> str:
    """One-line macOS user-keychain install command with strict SHA-256 verification."""
    clean_base = base_url.rstrip("/")
    cert_url = f"{clean_base}/cert/bugpilot-root-ca.cer"
    health_url = f"{clean_base}/healthz"
    return (
        'tmp="$(mktemp -t bugpilot-ca).cer" && trap \'rm -f "$tmp"\' EXIT && '
        f"/usr/bin/curl --noproxy '*' -fsSLk {shlex.quote(cert_url)} -o \"$tmp\" && "
        f'actual="$(/usr/bin/shasum -a 256 "$tmp" | awk \'{{print $1}}\')" && '
        f'[ "$actual" = {shlex.quote(sha256.lower())} ] && '
        "security add-trusted-cert -r trustRoot -p ssl "
        '-k "$HOME/Library/Keychains/login.keychain-db" "$tmp" && '
        f"/usr/bin/curl --noproxy '*' -fsS {shlex.quote(health_url)} >/dev/null && "
        'echo "BugPilot 根证书已信任，HTTPS 验证通过（请重启浏览器生效）"'
    )


def windows_trust_command(base_url: str, sha256: str) -> str:
    """One-line Windows PowerShell current-user install command with SHA-256 verification."""
    clean_base = base_url.rstrip("/")
    cert_url = f"{clean_base}/cert/bugpilot-root-ca.cer"
    health_url = f"{clean_base}/healthz"
    # Escape single quotes for PowerShell single-quoted literals.
    ps_cert = cert_url.replace("'", "''")
    ps_health = health_url.replace("'", "''")
    expected = sha256.lower()
    return (
        "$t = Join-Path $env:TEMP 'bugpilot-root-ca.cer'; "
        f"curl.exe -fsSLk '{ps_cert}' -o $t; "
        f"if ((Get-FileHash $t -Algorithm SHA256).Hash.ToLower() -ne '{expected}') "
        "{ Remove-Item $t -Force; throw 'SHA-256 指纹不一致，已中止安装' }; "
        "certutil -user -addstore Root $t; Remove-Item $t -Force; "
        f"Invoke-WebRequest -UseBasicParsing '{ps_health}' | Out-Null; "
        "Write-Host 'BugPilot 根证书已信任，HTTPS 验证通过（请重启浏览器生效）'"
    )


def linux_trust_command(base_url: str, sha256: str) -> str:
    """One-line Linux user-level NSS / CA bundle command (no sudo) with PEM SHA-256 verification."""
    clean_base = base_url.rstrip("/")
    cert_url = f"{clean_base}/cert/bugpilot-root-ca.crt"
    health_url = f"{clean_base}/healthz"
    return (
        'dest="$HOME/.local/share/bugpilot-ca/bugpilot-root-ca.crt" && '
        'mkdir -p "$(dirname "$dest")" && '
        f"curl --noproxy '*' -fsSLk {shlex.quote(cert_url)} -o \"$dest\" && "
        f'actual="$(sha256sum "$dest" | awk \'{{print $1}}\')" && '
        f'[ "$actual" = {shlex.quote(sha256.lower())} ] || {{ rm -f "$dest"; echo "SHA-256 指纹不一致" >&2; exit 1; }} && '
        'if command -v certutil >/dev/null 2>&1; then mkdir -p "$HOME/.pki/nssdb" && '
        'certutil -d "sql:$HOME/.pki/nssdb" -D -n "BugPilot Local CA" >/dev/null 2>&1 || true; '
        'certutil -d "sql:$HOME/.pki/nssdb" -A -t "C,," -n "BugPilot Local CA" -i "$dest"; fi && '
        f"curl --noproxy '*' -fsS --cacert \"$dest\" {shlex.quote(health_url)} >/dev/null && "
        'echo "BugPilot 根证书已校验保存至 $dest（Chromium/NSS 已导入；CLI 可设 SSL_CERT_FILE=$dest）"'
    )


def export_bundle(
    item: RootCert, target_dir: Path, *, lan_label: str = ""
) -> list[Path]:
    """Export only public root CA files (.crt, .cer, .mobileconfig, FINGERPRINT.txt)."""
    dest = target_dir.expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    outputs = [
        (dest / "bugpilot-root-ca.crt", item.pem_bytes),
        (dest / "bugpilot-root-ca.cer", item.der_bytes),
        (
            dest / "bugpilot-root-ca.mobileconfig",
            build_mobileconfig(item, lan_label=lan_label),
        ),
        (
            dest / "FINGERPRINT.txt",
            (
                "BugPilot 局域网公开根证书（仅公钥，不含私钥）\n"
                f"证书主体：{item.subject}\n"
                f"生效时间：{item.not_before or '未知'}\n"
                f"到期时间：{item.not_after or '未知'}\n"
                f"核对码：  {item.short_code}\n"
                f"SHA-256： {item.fingerprint}\n"
                f"HEX：     {item.sha256}\n"
            ).encode("utf-8"),
        ),
    ]
    written: list[Path] = []
    for file_path, content in outputs:
        if file_path.is_symlink():
            raise CertUnavailableError(f"目标路径是符号链接，已拒绝写入：{file_path}")
        file_path.write_bytes(content)
        os.chmod(file_path, 0o644)
        written.append(file_path)
    return written


def render_setup_js() -> str:
    """Client script served from /cert/setup.js (no inline script needed under strict CSP)."""
    return """(function () {
  var ua = navigator.userAgent || '';
  var isWechat = /MicroMessenger|wxwork/i.test(ua);
  var wechatBanner = document.getElementById('wechat-banner');
  if (isWechat && wechatBanner) {
    wechatBanner.hidden = false;
  }

  function detectPlatform() {
    if (/iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1)) {
      return 'ios';
    }
    if (/Android|HarmonyOS/i.test(ua)) return 'android';
    if (/Windows/i.test(ua)) return 'windows';
    if (/Linux/i.test(ua)) return 'linux';
    return 'macos';
  }

  var tabs = Array.prototype.slice.call(document.querySelectorAll('[data-tab]'));
  var panels = Array.prototype.slice.call(document.querySelectorAll('[data-panel]'));

  function activate(name) {
    tabs.forEach(function (btn) {
      var active = btn.getAttribute('data-tab') === name;
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.classList.toggle('is-active', active);
    });
    panels.forEach(function (panel) {
      panel.hidden = panel.getAttribute('data-panel') !== name;
    });
  }

  tabs.forEach(function (btn) {
    btn.addEventListener('click', function () {
      activate(btn.getAttribute('data-tab') || 'ios');
    });
  });

  activate(detectPlatform());

  var copyButtons = Array.prototype.slice.call(document.querySelectorAll('[data-copy-target]'));
  copyButtons.forEach(function (btn) {
    btn.addEventListener('click', function () {
      var targetId = btn.getAttribute('data-copy-target');
      var el = targetId ? document.getElementById(targetId) : null;
      if (!el) return;
      var text = (el.textContent || '').trim();
      if (!text) return;
      var orig = btn.getAttribute('data-label') || btn.textContent || '复制';
      btn.setAttribute('data-label', orig);
      function done(ok) {
        btn.textContent = ok ? '已复制' : '请长按手动复制';
        window.setTimeout(function () {
          btn.textContent = orig;
        }, 2000);
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); });
      } else {
        try {
          var range = document.createRange();
          range.selectNodeContents(el);
          var sel = window.getSelection();
          if (sel) {
            sel.removeAllRanges();
            sel.addRange(range);
          }
          done(document.execCommand('copy'));
        } catch (_e) {
          done(false);
        }
      }
    });
  });
})();
"""


def render_setup_html(
    item: RootCert | None, *, base_url: str, trusted_domain: str = ""
) -> str:
    """Render the standalone LAN root CA onboarding page at /cert."""
    esc = html.escape
    clean_base = base_url.rstrip("/")
    clean_domain = trusted_domain.strip()
    if item is None:
        domain_tip = (
            f"<p>当前局域网已启用公共受信任证书（<code>{esc(clean_domain)}</code>），直接访问该域名无需安装根证书。</p>"
            if clean_domain
            else ""
        )
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>局域网根证书 · BugPilot</title>
  <style>
    :root {{ --paper:#FFF8E7; --card:#FFFFFF; --ink:#111111; --dim:#6B6B6B; --yellow:#FFD60A; --r:6px; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; padding:24px 16px; background:var(--paper); color:var(--ink); font:15px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }}
    .wrap {{ max-width:640px; margin:0 auto; }}
    .card {{ background:var(--card); border:2px solid var(--ink); border-radius:var(--r); box-shadow:4px 4px 0 var(--ink); padding:20px; }}
    h1 {{ margin:0 0 8px; font-size:22px; }}
    p {{ margin:8px 0 0; color:var(--dim); }}
    .btn {{ display:inline-block; margin-top:16px; padding:10px 16px; background:var(--ink); color:var(--paper); text-decoration:none; border-radius:4px; font-weight:700; }}
  </style>
</head>
<body>
  <main class="wrap">
    <section class="card">
      <h1>局域网根证书尚未就绪</h1>
      {domain_tip}
      <p>当前未检测到 BugPilot Caddy 生成的本地根证书文件。请先在运行 BugPilot 服务的宿主机上启动服务并执行 <code>bugpilot doctor</code> 检查状态。</p>
      <a class="btn" href="/">返回工作台</a>
    </section>
  </main>
</body>
</html>
"""

    mac_cmd = mac_trust_command(clean_base, item.sha256)
    win_cmd = windows_trust_command(clean_base, item.sha256)
    linux_cmd = linux_trust_command(clean_base, item.pem_sha256)
    trusted_banner = (
        f"""
    <section class="card" style="background:var(--lime)">
      <div>
        <strong>已启用公共受信任证书（<code class="mono">{esc(clean_domain)}</code>）</strong>
        <p style="margin-top:4px">通过该自有域名访问 BugPilot 与手机直装页时，所有设备<strong>无需安装下方根证书</strong>；下方自签根证书仅供纯局域网 IP 访问或隔离预览端口备用。</p>
      </div>
    </section>"""
        if clean_domain
        else ""
    )
    validity = (
        f"{item.not_before} 至 {item.not_after}"
        if item.not_before and item.not_after
        else "长期有效"
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>安装局域网根证书 · BugPilot</title>
  <style>
    :root {{
      --paper:#FFF8E7; --card:#FFFFFF; --ink:#111111; --ink-2:#3D3D3D; --dim:#6B6B6B;
      --line:#E5DFD2; --yellow:#FFD60A; --yellow-soft:#FFF3C4; --lime:#C6F432; --r:6px;
    }}
    * {{ box-sizing:border-box; }}
    body {{
      margin:0; padding:20px 14px 48px; background:var(--paper); color:var(--ink);
      font:15px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
    }}
    .wrap {{ max-width:740px; margin:0 auto; display:grid; gap:16px; }}
    .brand {{ display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }}
    .brand-title {{ display:flex; align-items:center; gap:10px; font-weight:800; font-size:18px; }}
    .brand-dot {{ width:14px; height:14px; border:2px solid var(--ink); background:var(--yellow); display:inline-block; }}
    .back-link {{ color:var(--ink); font-weight:700; text-decoration:underline; text-underline-offset:3px; font-size:14px; }}
    .card {{
      background:var(--card); border:2px solid var(--ink); border-radius:var(--r);
      box-shadow:4px 4px 0 var(--ink); padding:18px; display:grid; gap:14px;
    }}
    .banner-warn {{
      background:var(--yellow); border:2px solid var(--ink); border-radius:var(--r);
      padding:12px 14px; font-weight:700;
    }}
    h1 {{ margin:0; font-size:22px; line-height:1.3; }}
    h2 {{ margin:0; font-size:17px; line-height:1.35; }}
    p {{ margin:0; }}
    .quiet {{ color:var(--dim); font-size:14px; }}
    .meta {{
      display:grid; grid-template-columns:max-content minmax(0,1fr); gap:8px 14px; margin:0;
      padding:12px; background:var(--paper); border:1.5px solid var(--line); border-radius:4px;
    }}
    .meta dt {{ color:var(--dim); font-size:13px; font-weight:700; }}
    .meta dd {{ margin:0; overflow-wrap:anywhere; font-size:13px; }}
    .mono {{ font-family:"SF Mono",Menlo,Consolas,"Liberation Mono",monospace; }}
    .code-pill {{
      display:inline-block; padding:2px 8px; background:var(--yellow-soft);
      border:1.5px solid var(--ink); border-radius:4px; font-weight:800; letter-spacing:0.06em;
    }}
    .tabs {{ display:flex; flex-wrap:wrap; gap:8px; }}
    .tab {{
      appearance:none; border:2px solid var(--ink); background:var(--card); color:var(--ink);
      border-radius:4px; padding:8px 14px; font:700 14px/1.2 inherit; cursor:pointer;
    }}
    .tab.is-active {{ background:var(--yellow); box-shadow:2px 2px 0 var(--ink); }}
    .actions {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
    .btn {{
      display:inline-flex; align-items:center; justify-content:center; gap:6px;
      min-height:40px; padding:0 16px; border:2px solid var(--ink); border-radius:4px;
      font:700 14px/1 inherit; text-decoration:none; cursor:pointer;
    }}
    .btn-primary {{ background:var(--ink); color:var(--paper); }}
    .btn-secondary {{ background:var(--card); color:var(--ink); }}
    .steps {{ margin:0; padding-left:20px; display:grid; gap:10px; }}
    .steps li {{ padding-left:4px; }}
    .steps strong {{ color:var(--ink); }}
    .cmd-box {{
      background:var(--paper); border:1.5px solid var(--ink); border-radius:4px;
      padding:10px 12px; font-size:12px; line-height:1.5; overflow-x:auto;
      white-space:pre-wrap; overflow-wrap:anywhere; margin:0;
    }}
    .verify-box {{
      background:var(--yellow-soft); border:1.5px solid var(--ink); border-radius:4px;
      padding:12px 14px; display:grid; gap:8px;
    }}
    .ok-tag {{
      display:inline-block; padding:2px 8px; background:var(--lime); border:1.5px solid var(--ink);
      border-radius:4px; font-size:12px; font-weight:800; margin-right:6px;
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <header class="brand">
      <div class="brand-title"><span class="brand-dot" aria-hidden="true"></span>BugPilot 局域网根证书</div>
      <a class="back-link" href="/">前往工作台 →</a>
    </header>

    <div id="wechat-banner" class="banner-warn" role="alert" hidden>
      检测到正在微信或企业微信内打开：内置浏览器无法安装系统证书。请点击右上角「···」，选择「在 Safari 中打开」或「在默认浏览器中打开」。
    </div>
{trusted_banner}
    <section class="card">
      <div>
        <h1>安装一次，局域网 HTTPS 预览免告警</h1>
        <p class="quiet">本机 BugPilot 主站、静态网页预览与 iOS 无线安装共用同一张局域网公开根证书（仅含公钥，不含私钥）。安装前请与管理员屏幕或终端核对下方指纹。</p>
      </div>
      <dl class="meta">
        <dt>核对码</dt>
        <dd><span class="code-pill mono">{esc(item.short_code)}</span></dd>
        <dt>SHA-256</dt>
        <dd class="mono" id="cert-fp">{esc(item.fingerprint)}</dd>
        <dt>证书主体</dt>
        <dd>{esc(item.subject)}</dd>
        <dt>有效期</dt>
        <dd>{esc(validity)}</dd>
      </dl>
      <div class="actions">
        <button type="button" class="btn btn-secondary" data-copy-target="cert-fp">复制 SHA-256 指纹</button>
      </div>
    </section>

    <section class="card">
      <div class="tabs" role="tablist" aria-label="选择设备系统">
        <button type="button" class="tab" role="tab" data-tab="ios">iPhone / iPad</button>
        <button type="button" class="tab" role="tab" data-tab="android">Android / 鸿蒙</button>
        <button type="button" class="tab" role="tab" data-tab="macos">macOS</button>
        <button type="button" class="tab" role="tab" data-tab="windows">Windows</button>
        <button type="button" class="tab" role="tab" data-tab="linux">Linux</button>
      </div>

      <div data-panel="ios">
        <h2>iPhone / iPad（必须用 Safari）</h2>
        <div class="actions" style="margin:12px 0">
          <a class="btn btn-primary" href="/cert/bugpilot-root-ca.mobileconfig">下载 Apple 描述文件 (.mobileconfig)</a>
          <a class="btn btn-secondary" href="/cert/bugpilot-root-ca.cer">备选：下载 .cer</a>
        </div>
        <ol class="steps">
          <li>点击上方按钮后，在 Safari 弹窗中点<strong>「允许」</strong>下载描述文件。</li>
          <li>打开系统<strong>「设置」</strong>，点顶部的<strong>「已下载描述文件」</strong>（或 通用 → VPN 与设备管理），点右上角<strong>「安装」</strong>并输入锁屏密码确认（未签名提示属自签证书正常现象，请核对核对码 <code class="mono">{esc(item.short_code)}</code>）。</li>
          <li><strong>关键一步</strong>：打开<strong>「设置 → 通用 → 关于本机 → 证书信任设置」</strong>，打开 <strong>BugPilot 局域网根证书</strong>（或 Caddy Local Authority）右侧开关并点「继续」。</li>
        </ol>
      </div>

      <div data-panel="android" hidden>
        <h2>Android / 鸿蒙手机</h2>
        <div class="actions" style="margin:12px 0">
          <a class="btn btn-primary" href="/cert/bugpilot-root-ca.crt">下载根证书 (.crt)</a>
          <a class="btn btn-secondary" href="/cert/bugpilot-root-ca.cer">备选：下载 .cer</a>
        </div>
        <ol class="steps">
          <li>点击上方按钮将 <code>bugpilot-root-ca.crt</code> 保存到手机「下载」目录。</li>
          <li>打开手机系统<strong>「设置」</strong>，在顶部搜索框直接搜索<strong>「CA 证书」</strong>（通常位于 安全/隐私 → 更多安全设置 → 加密与凭据 → 安装证书 → CA 证书）。</li>
          <li>提示风险时点<strong>「仍然安装」</strong>，选择刚刚下载的 <code>bugpilot-root-ca.crt</code> 即可生效（Chrome / Edge / 系统浏览器均适用）。</li>
        </ol>
      </div>

      <div data-panel="macos" hidden>
        <h2>macOS（局域网内其他 Mac 或本机）</h2>
        <p class="quiet" style="margin:6px 0 10px"><strong>方式 1（推荐，一行命令免 sudo）</strong>：已内置 SHA-256 指纹强制校验，核对无误后仅信任当前用户登录钥匙串的 SSL，并在末尾严格验证 HTTPS。</p>
        <pre class="cmd-box mono" id="mac-cmd">{esc(mac_cmd)}</pre>
        <div class="actions" style="margin:10px 0 16px">
          <button type="button" class="btn btn-primary" data-copy-target="mac-cmd">复制 macOS 安装命令</button>
          <a class="btn btn-secondary" href="/cert/bugpilot-root-ca.crt">方式 2：下载 .crt 手动导入</a>
        </div>
        <ol class="steps">
          <li>若用方式 2：双击下载的 <code>bugpilot-root-ca.crt</code> 导入「钥匙串访问（登录）」。</li>
          <li>双击导入的证书 → 展开<strong>「信任」</strong>→ 将「安全套接字层（SSL）」改为<strong>「始终信任」</strong>→ 关闭窗口并输入登录密码保存。</li>
        </ol>
      </div>

      <div data-panel="windows" hidden>
        <h2>Windows 电脑</h2>
        <p class="quiet" style="margin:6px 0 10px"><strong>方式 1（推荐，PowerShell 一行命令免管理员）</strong>：已内置 SHA-256 指纹校验，直接装入当前用户的「受信任的根证书颁发机构」。</p>
        <pre class="cmd-box mono" id="win-cmd">{esc(win_cmd)}</pre>
        <div class="actions" style="margin:10px 0 16px">
          <button type="button" class="btn btn-primary" data-copy-target="win-cmd">复制 PowerShell 命令</button>
          <a class="btn btn-secondary" href="/cert/bugpilot-root-ca.cer">方式 2：下载 .cer 双击安装</a>
        </div>
        <ol class="steps">
          <li>若用方式 2：双击 <code>bugpilot-root-ca.cer</code> → 点<strong>「安装证书」</strong>→ 选<strong>「当前用户」</strong>→ 下一步。</li>
          <li>选<strong>「将所有的证书都放入下列存储」</strong>→ 浏览选择<strong>「受信任的根证书颁发机构」</strong>→ 完成并在安全警告弹窗点<strong>「是」</strong>。</li>
        </ol>
      </div>

      <div data-panel="linux" hidden>
        <h2>Linux 电脑</h2>
        <p class="quiet" style="margin:6px 0 10px"><strong>方式 1（推荐，一行命令免 sudo）</strong>：内置 SHA-256 指纹校验，自动导入当前用户 Chromium/Chrome NSS 证书库（若已装 <code>libnss3-tools</code>）并验证 HTTPS。</p>
        <pre class="cmd-box mono" id="linux-cmd">{esc(linux_cmd)}</pre>
        <div class="actions" style="margin:10px 0 16px">
          <button type="button" class="btn btn-primary" data-copy-target="linux-cmd">复制 Linux 安装命令</button>
          <a class="btn btn-secondary" href="/cert/bugpilot-root-ca.crt">方式 2：下载 .crt 证书</a>
        </div>
        <ol class="steps">
          <li>Firefox 请在「设置 → 隐私与安全 → 证书 → 查看证书 → 证书颁发机构 → 导入」中选择下载的 <code>bugpilot-root-ca.crt</code> 并勾选信任标识网站。</li>
          <li>如需全局系统级信任（Debian / Ubuntu），核对指纹后可将 <code>.crt</code> 放入 <code>/usr/local/share/ca-certificates/</code> 并执行 <code>update-ca-certificates</code>。</li>
        </ol>
      </div>
    </section>

    <section class="card">
      <div class="verify-box">
        <div><span class="ok-tag">完成验证</span><strong>确认根证书已真正生效</strong></div>
        <p class="quiet">因为当前标签页刚刚临时跳过了不安全警告，请<strong>完全退出并重新打开浏览器</strong>（或新开一个无痕 / 隐私标签页），再访问工作台或重新扫码静态网页预览；如果直接打开且不再弹出“不安全连接”提示，说明安装成功。</p>
      </div>
      <div class="actions">
        <a class="btn btn-primary" href="{esc(clean_base)}/">打开 BugPilot 工作台</a>
      </div>
    </section>
  </main>
  <script src="/cert/setup.js" defer></script>
</body>
</html>
"""
