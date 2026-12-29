"""Short-lived LAN direct-install tokens & standalone mobile install landing page.

Issues 30-minute read-only tokens scoped strictly to a single offered Android APK or
iOS IPA run. Allows phones on the LAN to download APKs or trigger iOS wireless OTA
installation without signing in to the BugPilot workspace, while never exposing bug
descriptions, comments, screenshots, or other projects.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
import hmac
import html
import secrets
import sqlite3
from typing import Literal
from urllib.parse import quote

from .. import cert, db
from . import ios
from .shared import PreviewError

INSTALL_TOKEN_SECONDS = 1800
MAX_TOKENS_PER_USER_RUN = 5

Platform = Literal["android", "ios"]


@dataclass(frozen=True)
class ResolvedPackage:
    project_id: str
    number: int | None
    run_id: int
    platform: Platform
    label: str
    version_name: str
    version_code: int
    build_number: str
    identifier: str
    size: int
    sha256: str
    export_method: str
    device_count: int
    profile_expires_at: str
    ready_at: str
    expires_at: str


def _digest(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("ascii", "ignore")).hexdigest()


def _package_number(row: sqlite3.Row) -> int | None:
    value = row["number"]
    return None if value is None else int(value)


def _format_size(size: int) -> str:
    if size <= 0:
        return "—"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


def _offered_apk(conn: sqlite3.Connection, pid: str, run_id: int):
    return conn.execute(
        "SELECT r.number, a.label, a.version_name, a.version_code, a.package_name, "
        "a.size, a.sha256, a.ready_at "
        "FROM apks a JOIN runs r ON r.id=a.run_id "
        "WHERE a.run_id=? AND r.project_id=? AND a.removed_at='' "
        "AND ((r.stage='release' AND r.result='released') OR (r.stage='build' AND r.result='ready'))",
        (run_id, pid),
    ).fetchone()


def _offered_ipa(conn: sqlite3.Connection, pid: str, run_id: int):
    return conn.execute(
        "SELECT r.number, i.label, i.version_name, i.build_number, i.bundle_id, "
        "i.size, i.sha256, i.export_method, i.device_count, i.profile_expires_at, i.ready_at "
        "FROM ipas i JOIN runs r ON r.id=i.run_id "
        "WHERE i.run_id=? AND r.project_id=? AND i.removed_at='' "
        "AND ((r.stage='release' AND r.result='released') OR (r.stage='build' AND r.result='ready'))",
        (run_id, pid),
    ).fetchone()


def issue_token(
    conn: sqlite3.Connection,
    pid: str,
    run_id: int,
    user_id: int,
    *,
    platform: Platform | None = None,
    revoke_previous: bool = False,
    ttl_seconds: int = INSTALL_TOKEN_SECONDS,
) -> tuple[str, str, Platform, int | None]:
    """Create a 30-minute read-only install token bound to `(pid, run_id, platform)`."""
    apk_row = _offered_apk(conn, pid, run_id) if platform in (None, "android") else None
    ipa_row = _offered_ipa(conn, pid, run_id) if platform in (None, "ios") else None

    if platform == "android":
        if apk_row is None:
            raise PreviewError("Android 安装包不存在或已移除")
        chosen: Platform = "android"
        number = _package_number(apk_row)
    elif platform == "ios":
        if ipa_row is None:
            raise PreviewError("iOS 安装包不存在或已移除")
        chosen = "ios"
        number = _package_number(ipa_row)
    else:
        if apk_row is not None and ipa_row is not None:
            raise PreviewError("该发布同时包含 Android 与 iOS 安装包，请指定目标端")
        if apk_row is not None:
            chosen = "android"
            number = _package_number(apk_row)
        elif ipa_row is not None:
            chosen = "ios"
            number = _package_number(ipa_row)
        else:
            raise PreviewError("安装包不存在或已移除")

    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat(timespec="milliseconds")
    exp_iso = (now_dt + timedelta(seconds=ttl_seconds)).isoformat(
        timespec="milliseconds"
    )

    conn.execute("DELETE FROM install_tokens WHERE expires_at<?", (now_iso,))
    if revoke_previous:
        # 管理员可以作废该端全部链接。成员只能轮换自己签发的链接。
        conn.execute(
            "DELETE FROM install_tokens WHERE project_id=? AND run_id=? AND platform=? "
            "AND (user_id=? OR EXISTS (SELECT 1 FROM users WHERE id=? AND admin=1))",
            (pid, run_id, chosen, user_id, user_id),
        )
    else:
        # Cap active tokens per (user, run, platform) so repeated page refreshes stay bounded.
        stale_hashes = [
            row[0]
            for row in conn.execute(
                "SELECT token_hash FROM install_tokens "
                "WHERE project_id=? AND run_id=? AND platform=? AND user_id=? "
                "ORDER BY created_at DESC LIMIT -1 OFFSET ?",
                (pid, run_id, chosen, user_id, MAX_TOKENS_PER_USER_RUN - 1),
            )
        ]
        for h in stale_hashes:
            conn.execute("DELETE FROM install_tokens WHERE token_hash=?", (h,))

    raw_token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO install_tokens(token_hash,project_id,number,platform,run_id,user_id,"
        "created_at,expires_at) VALUES(?,?,?,?,?,?,?,?)",
        (_digest(raw_token), pid, number, chosen, run_id, user_id, now_iso, exp_iso),
    )
    return raw_token, exp_iso, chosen, number


def resolve_token(
    conn: sqlite3.Connection,
    raw_token: str,
    *,
    expected_platform: Platform | None = None,
) -> ResolvedPackage | None:
    """Validate token in constant time and verify the bound package is still offered."""
    if not raw_token or not (24 <= len(raw_token) <= 96) or not raw_token.isascii():
        return None
    digest = _digest(raw_token)
    now_iso = db.now()
    row = conn.execute(
        "SELECT token_hash, project_id, number, platform, run_id, expires_at "
        f"FROM install_tokens t WHERE token_hash=? AND expires_at>=? AND {db.INSTALL_GRANT}",
        (digest, now_iso),
    ).fetchone()
    if row is None or not hmac.compare_digest(row["token_hash"], digest):
        return None
    plat: Platform = row["platform"]
    if expected_platform is not None and plat != expected_platform:
        return None
    pid = str(row["project_id"])
    run_id = int(row["run_id"])
    if plat == "android":
        pkg = _offered_apk(conn, pid, run_id)
        if pkg is None:
            return None
        return ResolvedPackage(
            project_id=pid,
            number=_package_number(pkg),
            run_id=run_id,
            platform="android",
            label=str(pkg["label"] or pkg["package_name"]),
            version_name=str(pkg["version_name"] or ""),
            version_code=int(pkg["version_code"] or 0),
            build_number="",
            identifier=str(pkg["package_name"] or ""),
            size=int(pkg["size"] or 0),
            sha256=str(pkg["sha256"] or ""),
            export_method="",
            device_count=0,
            profile_expires_at="",
            ready_at=str(pkg["ready_at"] or ""),
            expires_at=str(row["expires_at"]),
        )
    pkg = _offered_ipa(conn, pid, run_id)
    if pkg is None:
        return None
    return ResolvedPackage(
        project_id=pid,
        number=_package_number(pkg),
        run_id=run_id,
        platform="ios",
        label=str(pkg["label"] or pkg["bundle_id"]),
        version_name=str(pkg["version_name"] or ""),
        version_code=0,
        build_number=str(pkg["build_number"] or ""),
        identifier=str(pkg["bundle_id"] or ""),
        size=int(pkg["size"] or 0),
        sha256=str(pkg["sha256"] or ""),
        export_method=str(pkg["export_method"] or "development"),
        device_count=int(pkg["device_count"] or 0),
        profile_expires_at=str(pkg["profile_expires_at"] or ""),
        ready_at=str(pkg["ready_at"] or ""),
        expires_at=str(row["expires_at"]),
    )


def revoke_run_tokens(
    conn: sqlite3.Connection, run_ids: list[int], *, platform: Platform | None = None
) -> None:
    for run_id in run_ids:
        if platform is not None:
            conn.execute(
                "DELETE FROM install_tokens WHERE run_id=? AND platform=?",
                (run_id, platform),
            )
        else:
            conn.execute("DELETE FROM install_tokens WHERE run_id=?", (run_id,))


def render_page_js() -> str:
    """Static same-origin client script served from /install/page.js under strict CSP."""
    return """(function () {
  var body = document.body;
  var platform = body ? body.getAttribute('data-platform') || '' : '';
  var autoDownload = body ? body.getAttribute('data-auto-download') || '' : '';
  var ua = navigator.userAgent || '';
  var isWechat = /MicroMessenger|wxwork|QQ\\/|DingTalk/i.test(ua);
  var isIos = /iPhone|iPad|iPod/i.test(ua) || (/Macintosh/i.test(ua) && navigator.maxTouchPoints > 1);
  var isAndroid = /Android|HarmonyOS/i.test(ua);

  var banner = document.getElementById('inapp-banner');
  var browserName = document.getElementById('open-browser-name');
  if (isWechat && banner) {
    if (browserName) {
      browserName.textContent = (isIos || platform === 'ios') ? '在 Safari 中打开' : '在浏览器中打开';
    }
    banner.hidden = false;
  }

  var mismatch = document.getElementById('device-mismatch');
  if (mismatch) {
    if (platform === 'android' && isIos) {
      mismatch.textContent = '检测到当前为 iPhone/iPad：本二维码是 Android 安装包，请返回问题详情切换到 iOS 标签页扫码。';
      mismatch.hidden = false;
    } else if (platform === 'ios' && isAndroid) {
      mismatch.textContent = '检测到当前为 Android 设备：本二维码是 iOS 安装包，请返回问题详情切换到 Android 标签页扫码。';
      mismatch.hidden = false;
    }
  }

  var copyBtn = document.getElementById('copy-link-btn');
  if (copyBtn) {
    copyBtn.addEventListener('click', function () {
      var orig = copyBtn.getAttribute('data-label') || copyBtn.textContent || '复制安装链接';
      copyBtn.setAttribute('data-label', orig);
      var text = window.location.href;
      function done(ok) {
        copyBtn.textContent = ok ? '已复制链接' : '请从地址栏复制链接';
        window.setTimeout(function () { copyBtn.textContent = orig; }, 2200);
      }
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); });
      } else {
        try {
          var input = document.createElement('input');
          input.value = text;
          document.body.appendChild(input);
          input.select();
          var ok = document.execCommand('copy');
          document.body.removeChild(input);
          done(ok);
        } catch (_e) {
          done(false);
        }
      }
    });
  }

  if (platform === 'android' && autoDownload && isAndroid && !isWechat) {
    window.setTimeout(function () {
      var anchor = document.createElement('a');
      anchor.href = autoDownload;
      anchor.setAttribute('download', '');
      document.body.appendChild(anchor);
      anchor.click();
      document.body.removeChild(anchor);
    }, 600);
  }
})();
"""


def render_expired_html() -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>安装链接已失效 · BugPilot</title>
  <style>
    :root { --paper:#FFF8E7; --card:#FFFFFF; --ink:#111111; --dim:#6B6B6B; --yellow:#FFD60A; --r:6px; }
    * { box-sizing:border-box; }
    body { margin:0; padding:28px 16px; background:var(--paper); color:var(--ink); font:15px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
    .wrap { max-width:520px; margin:0 auto; }
    .card { background:var(--card); border:2px solid var(--ink); border-radius:var(--r); box-shadow:4px 4px 0 var(--ink); padding:22px; display:grid; gap:12px; }
    h1 { margin:0; font-size:21px; }
    p { margin:0; color:var(--dim); }
    .dot { display:inline-block; width:12px; height:12px; border:2px solid var(--ink); background:var(--yellow); margin-right:8px; vertical-align:middle; }
  </style>
</head>
<body>
  <main class="wrap">
    <section class="card">
      <h1><span class="dot" aria-hidden="true"></span>安装链接已过期或已更新</h1>
      <p>直装二维码有效期为 30 分钟，或该测试安装包已被替换、移除或关闭。请回到 BugPilot 问题详情页重新扫码。</p>
    </section>
  </main>
</body>
</html>
"""


def render_install_html(
    pkg: ResolvedPackage,
    *,
    raw_token: str,
    https_base: str,
    trusted_cert: bool,
) -> str:
    """Render the standalone mobile install landing page (strict CSP, zero external assets)."""
    esc = html.escape
    q_token = quote(raw_token, safe="")
    clean_base = https_base.rstrip("/")
    title = f"{pkg.label} {pkg.version_name}".strip()
    size_text = _format_size(pkg.size)
    exp_short = pkg.expires_at[11:16] + " UTC" if len(pkg.expires_at) >= 16 else ""

    if pkg.platform == "android":
        apk_url = f"/api/install/{q_token}/apk"
        platform_badge = "Android 安装包"
        action_html = f"""
        <div class="actions">
          <a class="btn btn-primary btn-big" href="{esc(apk_url, quote=True)}" download>
            下载并安装 APK（{esc(size_text)}）
          </a>
          <button type="button" class="btn btn-secondary" id="copy-link-btn">复制安装链接</button>
        </div>
        <p class="quiet">Android 浏览器打开后会自动尝试开始下载；如未弹出，请点击上方按钮。</p>
        """
        meta_rows = f"""
        <dt>包名</dt><dd class="mono">{esc(pkg.identifier)}</dd>
        <dt>版本</dt><dd class="mono">{esc(pkg.version_name)}{f" (code {pkg.version_code})" if pkg.version_code else ""}</dd>
        <dt>大小</dt><dd class="mono">{esc(size_text)}</dd>
        <dt>SHA-256</dt><dd class="mono">{esc(pkg.sha256)}</dd>
        """
        steps_html = """
        <section class="card">
          <h2>安装步骤</h2>
          <ol class="steps">
            <li>下载完成后点开 <code>.apk</code> 文件；浏览器提示风险时选择<strong>「仍要打开 / 保留」</strong>。</li>
            <li>首次安装请允许当前浏览器<strong>「安装未知来源应用」</strong>，授权后点<strong>「安装」</strong>。</li>
            <li>会覆盖已安装的同包名应用并保留数据；若设备已有更高版本，请先卸载旧版。</li>
          </ol>
        </section>
        """
        auto_attr = esc(apk_url, quote=True)
    else:
        manifest_url = f"{clean_base}/api/install/{q_token}/manifest.plist"
        ota_url = f"itms-services://?action=download-manifest&url={quote(manifest_url, safe='')}"
        ipa_url = f"/api/install/{q_token}/ipa"
        method_label = ios.EXPORT_METHOD_LABELS.get(
            pkg.export_method, pkg.export_method
        )
        platform_badge = f"iOS 安装包 · {method_label}"
        action_html = f"""
        <div class="actions">
          <a class="btn btn-primary btn-big" href="{esc(ota_url, quote=True)}">
            在 iPhone 上无线安装（{esc(size_text)}）
          </a>
          <a class="btn btn-secondary" href="{esc(ipa_url, quote=True)}" download>下载 IPA</a>
          <button type="button" class="btn btn-secondary" id="copy-link-btn">复制安装链接</button>
        </div>
        <p class="quiet">点击后在系统弹窗点<strong>「安装」</strong>，返回主屏幕即可看到应用正在下载安装。</p>
        """
        extra_meta = ""
        if pkg.device_count:
            extra_meta += f"<dt>已登记设备</dt><dd>{pkg.device_count} 台（需包含当前 iPhone 的 UDID）</dd>"
        if pkg.profile_expires_at:
            extra_meta += f'<dt>描述文件有效至</dt><dd class="mono">{esc(pkg.profile_expires_at[:10])}</dd>'
        meta_rows = f"""
        <dt>Bundle ID</dt><dd class="mono">{esc(pkg.identifier)}</dd>
        <dt>版本</dt><dd class="mono">{esc(pkg.version_name)}{f" ({esc(pkg.build_number)})" if pkg.build_number else ""}</dd>
        <dt>分发方式</dt><dd>{esc(method_label)}</dd>
        {extra_meta}
        <dt>大小</dt><dd class="mono">{esc(size_text)}</dd>
        <dt>SHA-256</dt><dd class="mono">{esc(pkg.sha256)}</dd>
        """
        if trusted_cert:
            steps_html = """
            <section class="card">
              <h2>安装说明</h2>
              <ol class="steps">
                <li>当前已启用受信任的局域网真实 HTTPS 证书，<strong>无需安装任何根证书</strong>，直接点上方按钮安装。</li>
                <li>Development / Ad Hoc 包仅限描述文件已登记 UDID 的测试设备安装。</li>
                <li>首次打开若提示未受信任的开发者或需启用开发者模式，按 iOS「设置」提示授权即可。</li>
              </ol>
            </section>
            """
        else:
            root_cert = cert.load_root_cert()
            code_note = (
                f'（核对码 <code class="mono">{esc(root_cert.short_code)}</code>）'
                if root_cert is not None
                else ""
            )
            steps_html = f"""
            <section class="card">
              <h2>首次安装？先信任局域网根证书（仅需一次）</h2>
              <p class="quiet">iOS 无线安装要求系统信任当前局域网 HTTPS 根证书{code_note}；如果这台 iPhone 已信任过，可直接点上方按钮安装。</p>
              <div class="actions">
                <a class="btn btn-secondary" href="/cert/bugpilot-root-ca.mobileconfig">下载 Apple 描述文件 (.mobileconfig)</a>
                <a class="btn btn-secondary" href="/cert">查看完整信任步骤 →</a>
              </div>
              <ol class="steps">
                <li>点击下载描述文件后，在 Safari 弹窗点<strong>「允许」</strong>。</li>
                <li>打开<strong>「设置 → 已下载描述文件」</strong>安装，再到<strong>「设置 → 通用 → 关于本机 → 证书信任设置」</strong>打开完全信任。</li>
                <li>回到本页点击<strong>「在 iPhone 上无线安装」</strong>并在弹窗确认即可。</li>
              </ol>
            </section>
            """
        auto_attr = ""

    cert_pill = (
        '<span class="pill pill-lime">公共受信任证书 · 免装根证书</span>'
        if trusted_cert
        else '<span class="pill">局域网直装</span>'
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{esc(title)} · BugPilot 安装</title>
  <style>
    :root {{
      --paper:#FFF8E7; --card:#FFFFFF; --ink:#111111; --dim:#6B6B6B;
      --line:#E5DFD2; --yellow:#FFD60A; --yellow-soft:#FFF3C4; --lime:#C6F432; --r:6px;
    }}
    * {{ box-sizing:border-box; }}
    body {{
      margin:0; padding:18px 14px 44px; background:var(--paper); color:var(--ink);
      font:15px/1.6 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
    }}
    .wrap {{ max-width:600px; margin:0 auto; display:grid; gap:14px; }}
    .brand {{ display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; }}
    .brand-title {{ display:flex; align-items:center; gap:9px; font-weight:800; font-size:17px; }}
    .brand-dot {{ width:14px; height:14px; border:2px solid var(--ink); background:var(--yellow); display:inline-block; }}
    .card {{
      background:var(--card); border:2px solid var(--ink); border-radius:var(--r);
      box-shadow:4px 4px 0 var(--ink); padding:18px; display:grid; gap:14px;
    }}
    .banner-inapp {{
      background:var(--yellow); border:2px solid var(--ink); border-radius:var(--r);
      box-shadow:4px 4px 0 var(--ink); padding:14px 16px; display:grid; gap:6px;
    }}
    .banner-top {{ display:flex; align-items:center; justify-content:space-between; font-weight:800; font-size:16px; }}
    .banner-arrow {{ font-size:20px; line-height:1; }}
    .banner-warn {{
      background:var(--yellow-soft); border:2px solid var(--ink); border-radius:var(--r);
      padding:11px 14px; font-weight:700; font-size:14px;
    }}
    .pills {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
    .pill {{
      display:inline-block; padding:2px 9px; border:1.5px solid var(--ink); border-radius:4px;
      background:var(--yellow-soft); font-size:12px; font-weight:800;
    }}
    .pill-lime {{ background:var(--lime); }}
    h1 {{ margin:0; font-size:22px; line-height:1.3; overflow-wrap:anywhere; }}
    h2 {{ margin:0; font-size:16px; line-height:1.35; }}
    p {{ margin:0; }}
    .quiet {{ color:var(--dim); font-size:13px; }}
    .actions {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
    .btn {{
      display:inline-flex; align-items:center; justify-content:center; gap:6px;
      min-height:42px; padding:0 16px; border:2px solid var(--ink); border-radius:4px;
      font:700 14px/1.2 inherit; text-decoration:none; cursor:pointer;
    }}
    .btn-primary {{ background:var(--ink); color:var(--paper); box-shadow:3px 3px 0 var(--yellow); }}
    .btn-big {{ width:100%; min-height:48px; font-size:16px; }}
    .btn-secondary {{ background:var(--card); color:var(--ink); }}
    .meta {{
      display:grid; grid-template-columns:max-content minmax(0,1fr); gap:8px 14px; margin:0;
      padding:12px; background:var(--paper); border:1.5px solid var(--line); border-radius:4px;
    }}
    .meta dt {{ color:var(--dim); font-size:13px; font-weight:700; }}
    .meta dd {{ margin:0; overflow-wrap:anywhere; font-size:13px; }}
    .mono {{ font-family:"SF Mono",Menlo,Consolas,"Liberation Mono",monospace; }}
    .steps {{ margin:0; padding-left:20px; display:grid; gap:8px; font-size:14px; }}
    .foot {{ text-align:center; color:var(--dim); font-size:12px; }}
  </style>
</head>
<body data-platform="{esc(pkg.platform, quote=True)}" data-auto-download="{auto_attr}">
  <main class="wrap">
    <header class="brand">
      <div class="brand-title"><span class="brand-dot" aria-hidden="true"></span>BugPilot 扫码安装</div>
      <span class="quiet mono">运行 #{pkg.run_id}</span>
    </header>

    <div id="inapp-banner" class="banner-inapp" role="alert" hidden>
      <div class="banner-top">
        <span>请点击右上角「···」</span>
        <span class="banner-arrow" aria-hidden="true">↗</span>
      </div>
      <p>当前内置浏览器不支持直接下载或无线安装应用。请点右上角菜单选择<strong id="open-browser-name">在浏览器中打开</strong>，或点下方「复制安装链接」粘贴到系统浏览器。</p>
    </div>

    <div id="device-mismatch" class="banner-warn" role="status" hidden></div>

    <section class="card">
      <div class="pills">
        <span class="pill">{esc(platform_badge)}</span>
        {cert_pill}
      </div>
      <h1>{esc(title)}</h1>
      {action_html}
      <dl class="meta">
        {meta_rows}
      </dl>
    </section>

    {steps_html}

    <p class="foot">此直装链接仅限当前测试版本使用（30 分钟内有效{f" · 截止 {esc(exp_short)}" if exp_short else ""}），版本更新或关闭后自动失效。</p>
  </main>
  <script src="/install/page.js" defer></script>
</body>
</html>
"""
