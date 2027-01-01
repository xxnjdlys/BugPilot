"""WeChat mini-program previews: CLI configuration, the persistent queue, and the executor
that builds a repair commit in a sandbox and codes it through the locked miniprogram-ci.

The facade stays `bugpilot.preview`. Building, coding and refreshing only run inside the
hidden `wechat-worker` process; paths, keys, network egress and command arguments come from
the CLI and the data root, never from a web request."""

from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from .. import db, detect, isolation, notify, projects as projects_module, repair
from ..models import WechatPreview, WechatProject
from . import shared
from .shared import Cancelled, PreviewError
from .shared import latest_repair as _latest_repair, project_repos as _repos
from .shared import repair_fix as _fix


WORKER = shared.WORKER
APPID = re.compile(r"wx[0-9a-f]{16}\Z")
DEFAULT_ROBOTS = "1-30"
_ROBOT_SPEC = re.compile(r"(\d+)(?:-(\d+))?\Z")
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)\Z")
_KEY_BEGIN = re.compile(rb"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----")
_KEY_BYTES = 64 * 1024
TOOL_VERSION = "2.1.31"
TOOL_MARKER = ".bugpilot-tool.json"
MANIFEST = Path(__file__).resolve().parent / "miniprogram-ci"
CI_SCRIPT = Path(__file__).resolve().parent / "ci_preview.cjs"
ACTIVE = ("queued", "building", "uploading", "ready")
INSTALL_SECONDS, BUILD_SECONDS, UPLOAD_SECONDS = 900, 600, 300
RUN_SECONDS = 2100
SOURCE_FILES, SOURCE_FILE, SOURCE_TOTAL = 20000, 32 * 1024 * 1024, 256 * 1024 * 1024
DIST_FILES, DIST_FILE, DIST_TOTAL = 20000, 32 * 1024 * 1024, 128 * 1024 * 1024
REFRESH_COOLDOWN = 60
# A repair commit that touches any of these is refused: dependencies, lockfiles, Node
# declarations and package-manager configuration decide what gets built and sent.
_CONTROL = frozenset(
    (
        *detect._NODE_LOCKS,
        "package.json",
        ".node-version",
        ".nvmrc",
        ".n-node-version",
        ".npmrc",
        ".pnpmfile.cjs",
        ".pnpmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".yarnrc.yaml",
        "pnpm-workspace.yaml",
    )
)
_CONTROL_RE = re.compile(
    r"(?:^|/)(?:package\.json|package-lock\.json|npm-shrinkwrap\.json|"
    r"pnpm-lock\.yaml|yarn\.lock|bun\.lockb?|\.node-version|\.nvmrc|"
    r"\.n-node-version|\.npmrc|\.pnpmfile\.cjs|\.pnpmrc|\.yarnrc(?:\.ya?ml)?|"
    r"pnpm-workspace\.yaml|vite\.config\.[^/]+)$"
)
_SCRIPTS_RE = re.compile(r"(?:^|/)scripts/")
_HOOKS = (
    ".pnpmfile.cjs",
    ".pnpmrc",
    ".yarnrc",
    ".yarnrc.yml",
    ".yarnrc.yaml",
)
# Only harmless npm options that cannot redirect registries, inject credentials or run scripts.
_SAFE_NPMRC_KEYS = frozenset(
    (
        "save-exact",
        "engine-strict",
        "legacy-peer-deps",
        "strict-peer-deps",
        "auto-install-peers",
        "package-lock",
        "fund",
        "audit",
        "loglevel",
        "progress",
        "color",
        "prefer-offline",
    )
)
_BUILD_NETWORKS = ("none", "https")


class _StepFailed(PreviewError):
    """Non-zero exit of one sandboxed step (eligible for install retry)."""


def _is_control(rel: str, *, strict_scripts: bool = False) -> bool:
    return (
        rel in _CONTROL
        or bool(_CONTROL_RE.search(rel))
        or (strict_scripts and bool(_SCRIPTS_RE.search(rel)))
    )


# Only public HTTPS registries without credentials: npm's own and its well-known mirror.
_REGISTRIES = ("https://registry.npmjs.org/", "https://registry.npmmirror.com/")
_SETTING_KEYS = (
    "es6",
    "enhance",
    "minified",
    "minifyWXML",
    "minifyWXSS",
    "postcss",
    "bigPackageSizeSupport",
)
_IGNORE_TYPES = ("folder", "file", "suffix", "prefix")
_LIB_VERSION = re.compile(r"(?:\d+\.\d+\.\d+|latest|trial|widelyUsed)\Z")
_SKIPPED = {".DS_Store", "project.private.config.json"}
# How ci.preview learns the compile settings of the sanitized project.config.json:
# "project" passes useProjectConfig (present in the 2.1.31 types); "explicit" is the
# documented fallback mapping es6→es6, enhance→es7, minified→minify, postcss→autoPrefixWXSS.
COMPILE_SETTINGS = "project"
_UPLOAD_REASONS = {
    "ip_whitelist": "微信侧 IP 白名单拦截",
    "invalid_key": "私钥无效或与 AppID 不匹配",
    "package_too_large": "包体超过微信限制",
    "cos": "COS/网络失败",
    "network": "COS/网络失败",
    "other": "微信出码失败",
}
TARGET_LABEL = {"test": "测试构建", "prod": "正式构建"}
ORIGIN_LABEL = {"auto": "自动出码", "manual": "管理员手动"}


# ---- 占位出码 ----------------------------------------------------------------------------------------
# `bugpilot wechat placeholder off` 恢复真实出码前，须先撤回占位模式下的自动授权。
# 占位只换掉“出码子进程”这一处接缝——不联网、不加载 miniprogram-ci、不需要私钥与已安装
# 工具；父进程流水线（超时、Seatbelt、读图校验、原子替换、条件更新）两种模式共用。
# 只能由管理员在 CLI 显式开关，真实出码失败绝不回退到占位。
PLACEHOLDER = Path("tools/placeholder-qrcode.json")
PLACEHOLDER_SCRIPT = Path(__file__).resolve().parent / "placeholder_qr.py"
PLACEHOLDER_NOTE = "占位二维码：未上传微信，不可扫码"


def placeholder() -> bool:
    """数据根的受管标记；界面、show、doctor、运行摘要与时间线都直接读它。"""
    try:
        value = json.loads((db.home() / PLACEHOLDER).read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and value.get("enabled") is True


def _note() -> str:
    return f" · {PLACEHOLDER_NOTE}" if placeholder() else ""


def set_placeholder(enabled: bool) -> None:
    """切换占位模式：与 wechat set 相同的活动运行限制，并与执行器互斥。"""
    action = "切换占位出码模式"
    with db.connect() as conn:
        _refuse_active(conn, None, action)
    with _lock() as held:
        if not held:
            raise PreviewError("微信预览执行器正在运行，请稍后再切换占位模式")
        # 排队和项目授权也使用数据库写事务，切换标记之前不能放行新的请求。
        with db.connect(write=True) as conn:
            _refuse_active(conn, None, action)
            marker = db.home() / PLACEHOLDER
            shared.private_dir(marker.parent)
            if enabled:
                shared.json_write(marker, {"enabled": True, "at": db.now()})
                return
            if placeholder():
                # 已停用预览的项目仍可能保留占位模式下的自动授权。
                grants = conn.execute(
                    "SELECT project_id FROM wechat_configs WHERE auto_preview=1 ORDER BY project_id"
                )
                projects = "、".join(row[0] for row in grants)
                if projects:
                    raise PreviewError(
                        f"请先在项目设置中关闭 {projects} 的「修复后自动生成预览码」，"
                        "再关闭占位模式。如需自动向微信发送测试构建包，请在切换后重新开启。"
                    )
            marker.unlink(missing_ok=True)


# ---- 路径 --------------------------------------------------------------------------------------------


def _keys() -> Path:
    return db.home() / "wechat"


def _tools() -> Path:
    return db.home() / "tools" / "miniprogram-ci"


def _root() -> Path:
    return shared.previews_root() / "wechat"


def run_dir(pid: str, run_id: int) -> Path:
    return _root() / pid / f"run-{run_id}"


def qr_path(pid: str, run_id: int) -> Path:
    return run_dir(pid, run_id) / "qr.png"


def read_qr(pid: str, run_id: int) -> bytes:
    """Only read the ready image inside its managed directory, never through links."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    folder = os.open(shared.previews_root(), flags)
    try:
        for name in ("wechat", pid, f"run-{run_id}"):
            child = os.open(name, flags, dir_fd=folder)
            os.close(folder)
            folder = child
            info = os.fstat(folder)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise OSError("预览目录归属或权限异常")
        marker = os.stat(shared.MARKER, dir_fd=folder, follow_symlinks=False)
        if (
            not stat.S_ISREG(marker.st_mode)
            or marker.st_uid != os.getuid()
            or marker.st_nlink != 1
            or stat.S_IMODE(marker.st_mode) != 0o600
        ):
            raise OSError("预览目录受管标记异常")
        return shared.read_regular("qr.png", 1024 * 1024, dir_fd=folder)
    finally:
        os.close(folder)


def key_path(pid: str, appid: str) -> Path:
    return _keys() / pid / f"{appid}.key"


def log_path(run_id: int) -> Path:
    return db.home() / "logs" / "wechat" / f"run-{run_id}.log"


def cache_dir(pid: str) -> Path:
    return isolation.cache_home() / "wechat" / pid


# ---- 配置读取 ----------------------------------------------------------------------------------------


def config(conn: sqlite3.Connection, pid: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM wechat_configs WHERE project_id=?", (pid,)
    ).fetchone()


def enabled(conn: sqlite3.Connection, pid: str) -> bool:
    """Whether the project's WeChat preview switch is on; decides `Preview.kind`."""
    row = config(conn, pid)
    return bool(row and row["enabled"])


def _appid(cfg: sqlite3.Row, target: str) -> str:
    return cfg[f"{target}_appid"]


def _targets(cfg: sqlite3.Row) -> list[str]:
    return ["test", *(["prod"] if cfg["prod_script"] else [])]


def _path(repo) -> str:
    """Repo models from db.project() and plain dicts from the stored JSON alike."""
    return getattr(repo, "path", None) or repo["path"]


def _registered(conn) -> list[str]:
    return [
        repo["path"]
        for (raw,) in conn.execute("SELECT repos FROM projects")
        for repo in json.loads(raw)
    ]


def parse_robots(raw: str | int) -> tuple[str, list[int]]:
    """Parse a single robot (1–30) or inclusive range (e.g. 1-30) into (spec, descending pool)."""
    text = str(raw).strip()
    match = _ROBOT_SPEC.fullmatch(text)
    if not match:
        raise PreviewError("robot 必须是 1–30 的整数或区间（如 1-30）")
    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) is not None else start
    if not (1 <= start <= end <= 30):
        raise PreviewError("robot 必须是 1–30 的整数或区间（如 1-30）")
    spec = str(start) if start == end else f"{start}-{end}"
    # 优先从高编号往下分配（30 → 1），日常少量并发时天然避开外部 CI 常用的低编号。
    return spec, list(range(end, start - 1, -1))


def _config_robots(cfg: sqlite3.Row | dict | None) -> tuple[str, list[int]]:
    if cfg is None:
        return parse_robots(DEFAULT_ROBOTS)
    raw = (cfg["robots"] if "robots" in cfg.keys() else "") or cfg["robot"]
    return parse_robots(raw)


def _allocate_robot(
    conn, appid: str, pool: list[int], run_id: int, *, preferred: int = 0
) -> int:
    """Pick a robot from `pool` (high-to-low) for this AppID without ever blocking.

    On refresh, keep `preferred` when no newer ready run shares it; otherwise prefer an
    unused robot in `pool`; when every robot in `pool` is occupied by ready previews,
    reuse the least-recently generated one (LRU)."""
    rows = conn.execute(
        "SELECT w.robot, w.qr_generated_at, r.id FROM runs r "
        "JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.stage='wechat' AND r.result='ready' AND w.appid=? AND r.id<>? AND w.robot>0",
        (appid, run_id),
    ).fetchall()
    latest: dict[int, tuple[str, int]] = {}
    for item in rows:
        robot = int(item["robot"])
        stamp = (item["qr_generated_at"], int(item["id"]))
        if robot not in latest or stamp > latest[robot]:
            latest[robot] = stamp
    if preferred in pool:
        if preferred not in latest:
            return preferred
        own = conn.execute(
            "SELECT qr_generated_at FROM wechat_runs WHERE run_id=?", (run_id,)
        ).fetchone()
        own_stamp = (own["qr_generated_at"] if own else "", run_id)
        if own_stamp >= latest[preferred]:
            return preferred
    for robot in pool:
        if robot not in latest:
            return robot
    # 池已满（超出并存上限）：不阻塞，复用最近出码时间最早（LRU）的 robot。
    return min(pool, key=lambda robot: (latest[robot], -robot))


def _run_row(conn, run_id: int) -> dict | None:
    """The run with everything the executor needs; `fix` is attached from commits."""
    row = conn.execute(
        "SELECT r.*, w.target, w.origin, w.appid, w.manifest_sha256, w.robot, "
        "w.qr_refresh_requested_at FROM runs r "
        "JOIN wechat_runs w ON w.run_id=r.id WHERE r.id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    value = dict(row)
    repos = _repos(conn, value["project_id"])
    value["fix"] = _fix(value, repos[0]["name"]) if len(repos) == 1 else ""
    value["robot"] = int(value["robot"] or 0)
    return value


def _unauthorized(conn, run_id: int) -> str:
    """Why the run may not continue; "" while the project and its authorization allow it."""
    row = conn.execute(
        "SELECT r.project_id, r.result, w.origin FROM runs r "
        "JOIN wechat_runs w ON w.run_id=r.id WHERE r.id=?",
        (run_id,),
    ).fetchone()
    if row is None:
        return "运行已删除"
    cfg = config(conn, row["project_id"])
    if not cfg or not cfg["enabled"]:
        return "项目已停用微信预览"
    # 刷码由人请求，与初次出码的来源无关。
    if row["result"] != "ready" and row["origin"] == "auto" and not cfg["auto_preview"]:
        return "已关闭修复后自动生成预览码"
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return "隔离预览副本内禁止外发"
    return ""


# ---- 出码工具与 Node.js -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    ok: bool
    reason: str = ""
    node: Path | None = None
    npm: Path | None = None


_TOOL_CACHE: dict[tuple, Tool] = {}


def tool_status() -> Tool:
    """Offline check of the managed miniprogram-ci install, cached by file timestamps."""
    marker, lock = _tools() / TOOL_MARKER, _tools() / "package-lock.json"
    try:
        stamp = (marker.stat().st_mtime_ns, lock.stat().st_mtime_ns)
    except OSError:
        return Tool(False, "未安装，请在 Mac 上运行 bugpilot wechat setup")
    if stamp in _TOOL_CACHE:
        return _TOOL_CACHE[stamp]
    broken = Tool(False, "安装与内置锁定清单不一致，请重新运行 bugpilot wechat setup")
    try:
        value = json.loads(marker.read_bytes())
        installed = json.loads(
            (_tools() / "node_modules/miniprogram-ci/package.json").read_bytes()
        )
        node = Path(value["node_path"])
        npm = _npm_for(node)
        ready = (
            value.get("version") == TOOL_VERSION
            and installed.get("version") == TOOL_VERSION
            and shared.digest(lock.read_bytes())
            == shared.digest((MANIFEST / "package-lock.json").read_bytes())
            and node.is_file()
            and os.access(node, os.X_OK)
            and npm is not None
        )
    except (OSError, ValueError, KeyError, TypeError):
        return broken
    if not ready:
        return broken
    tool = Tool(True, node=node, npm=npm)
    _TOOL_CACHE[stamp] = tool
    return tool


def _npm_for(node: Path) -> Path | None:
    from ..preview import _npm_for as find

    return find(node)


def _npm(node: Path) -> Path:
    found = _npm_for(node)
    if found is None:
        raise PreviewError("所选 Node.js 没有配套的 npm")
    return found


def _npm_version(npm: Path) -> str:
    """npm's own version, read statically from its package.json; nothing is executed."""
    try:
        return str(
            json.loads((npm.parent.parent / "package.json").read_bytes())["version"]
        )
    except (OSError, ValueError, KeyError, TypeError):
        return "未知"


def _scoped_nodes() -> list[tuple]:
    """Version-scoped Node.js of the fixed trusted layout; n's mutable bin alias is skipped."""
    seen, found = set(), []
    for version, node, scope in detect.installed_nodes():
        if scope != node.parent and str(node) not in seen:
            seen.add(str(node))
            found.append((version, node, scope))
    return found


def tool_node() -> tuple[Path, str]:
    """The Node.js of the code step: BugPilot's own declared version when installed, else
    the newest installed version that satisfies the locked tool's engines."""
    from ..preview import NODE_VERSION

    engines = json.loads((MANIFEST / "package-lock.json").read_text())["packages"][
        "node_modules/miniprogram-ci"
    ]["engines"]["node"]
    tests = [detect._constraints(engines)]
    own = tuple(int(part) for part in NODE_VERSION.split("."))
    # Newest first, so the declared version is found wherever it sits in the layout.
    candidates = sorted(_scoped_nodes(), key=lambda item: item[0], reverse=True)
    for version, node, _ in candidates:
        if version == own and all(test(version) for test in tests):
            return node, ".".join(map(str, version))
    for version, node, _ in candidates:
        if all(test(version) for test in tests):
            return node, ".".join(map(str, version))
    raise PreviewError(
        f"没有满足 miniprogram-ci 要求（Node {engines}）的已安装 Node.js"
    )


def _read_key(path: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or not 0 < info.st_size <= _KEY_BYTES
            ):
                raise PreviewError("托管私钥文件异常，请重新运行 bugpilot wechat set")
            data = handle.read()
    except OSError as exc:
        raise PreviewError("托管私钥无法读取，请重新运行 bugpilot wechat set") from exc
    if not _KEY_BEGIN.search(data):
        raise PreviewError("托管私钥不是 PEM 格式，请重新运行 bugpilot wechat set")
    return data.decode("utf-8", "replace")


def key_ok(path: Path) -> bool:
    try:
        _read_key(path)
        return True
    except PreviewError:
        return False


def _work_root(source: Path, project_dir: str = "") -> Path:
    """Resolve the npm project directory inside `source`, rejecting symlinks and escapes."""
    if not project_dir:
        return source
    clean = shared.relative_paths([project_dir], "工程目录")[0]
    current = source
    for part in PurePosixPath(clean).parts:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            raise PreviewError(f"工程目录不存在或为符号链接：{clean}")
    resolved = current.resolve()
    if not resolved.is_relative_to(source.resolve()):
        raise PreviewError(f"工程目录超出仓库范围：{clean}")
    return current


def resolve_node(
    source: Path, fallback: str, project_dir: str = ""
) -> tuple[Path, Path, str, str]:
    """(node, npm, version, origin) for a snapshot.

    The repository's declaration wins: an exact pin has to be installed, a range takes the
    newest installed match. Without any declaration the registered fallback applies. Only
    the fixed trusted layout is consulted and nothing is ever installed."""
    work = _work_root(source, project_dir)
    blocks: list[str] = []
    plan = SimpleNamespace(block=blocks.append)
    pins = []
    for name in (".node-version", ".nvmrc", ".n-node-version"):
        text = _text(work / name)
        if text is None and work != source:
            text = _text(source / name)
        if text is not None:
            pins.append((name, text.strip().removeprefix("v")))
    tests = detect._pins(plan, pins)
    try:
        package = json.loads((work / "package.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise PreviewError("package.json 无法解析") from exc
    if not isinstance(package, dict):
        raise PreviewError("package.json 无法解析")
    engines = package.get("engines")
    declared = bool(pins)
    if isinstance(engines, dict) and "node" in engines:
        declared = True
        detect._range(plan, tests, "package.json engines.node", engines["node"])
    elif engines is not None and not isinstance(engines, dict):
        blocks.append("package.json 的 engines 格式无效")
    if blocks:
        raise PreviewError("无法识别仓库的 Node.js 版本声明：" + "；".join(blocks))
    if not declared:
        if not fallback:
            raise PreviewError(
                "仓库未声明 Node.js 版本，请运行 bugpilot wechat set --node 登记兜底版本"
            )
        match = _VERSION.fullmatch(fallback)
        wanted = tuple(int(part) for part in match.groups()) if match else None
        for version, node, _ in _scoped_nodes():
            if version == wanted:
                return node, _npm(node), ".".join(map(str, version)), "fallback"
        raise PreviewError("登记的兜底 Node.js 版本未安装")
    for version, node, _ in sorted(
        _scoped_nodes(), key=lambda item: item[0], reverse=True
    ):
        if all(test(version) for test in tests):
            return node, _npm(node), ".".join(map(str, version)), "repo"
    raise PreviewError("没有符合仓库声明的已安装 Node.js 版本；不会自动安装运行时")


def _text(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            data = handle.read(detect._MAX_METADATA + 1)
    except OSError:
        return None
    if len(data) > detect._MAX_METADATA:
        raise PreviewError("版本声明文件过大")
    return data.decode("utf-8-sig", "replace")


def project_info(conn, row, repos: list[dict]) -> WechatProject:
    """Admin-facing configuration and readiness; members get None from db.project()."""
    pid = row["id"]
    single = len(repos) == 1
    value = WechatProject(single_repo=single, placeholder=placeholder())
    reasons = [] if single else ["微信预览仅支持单仓库项目"]
    cfg = config(conn, pid)
    if cfg is not None:
        value.configured = True
        value.enabled = bool(cfg["enabled"])
        value.auto_preview = bool(cfg["auto_preview"])
        for field in (
            "test_script",
            "test_dist",
            "test_appid",
            "prod_script",
            "prod_dist",
            "prod_appid",
            "node_fallback",
            "project_dir",
        ):
            setattr(value, field, cfg[field])
        value.restore = shared.listed_json(cfg["restore"])
        value.build_network = (
            cfg["build_network"] if cfg["build_network"] in _BUILD_NETWORKS else "none"
        )
        value.watch = shared.listed_json(cfg["watch"])
        spec, pool = _config_robots(cfg)
        value.robot = pool[0]
        value.robots = spec
        tool = tool_status()
        value.tool_ready = tool.ok
        if not tool.ok:
            reasons.append(f"真实出码工具未就绪：{tool.reason}")
        appids = {
            cfg["test_appid"],
            *([cfg["prod_appid"]] if cfg["prod_appid"] else []),
        }
        value.key_ready = all(key_ok(key_path(pid, appid)) for appid in appids)
        if not value.key_ready:
            reasons.append("缺少可用的代码上传私钥")
        node = None
        if single:
            try:
                node = resolve_node(
                    Path(_path(repos[0])), cfg["node_fallback"], cfg["project_dir"]
                )[2]
            except (PreviewError, OSError):
                node = None
        value.node_ready = node is not None
        if node is None and single:
            reasons.append(
                "无法解析 Node.js 版本：仓库未声明且未登记兜底版本，或没有符合声明的已安装版本"
            )
    if value.placeholder:
        # 占位模式不要求真实私钥和已安装工具。
        reasons = [
            reason
            for reason in reasons
            if not reason.startswith(("真实出码工具", "缺少可用的代码上传私钥"))
        ]
    value.reasons = reasons
    return value


def _env(node: Path, home: Path, tmp: Path, cache: Path) -> dict:
    """The whole environment of a sandboxed npm step: nothing is inherited, so no proxy,
    NODE_OPTIONS, NODE_PATH or package-manager credential reaches it."""
    return {
        "PATH": f"{node.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "TMPDIR": str(tmp),
        "LANG": "en_US.UTF-8",
        "CI": "true",
        "SSL_CERT_FILE": "/private/etc/ssl/cert.pem",
        "npm_config_cache": str(cache),
        "npm_config_userconfig": str(home / ".npmrc"),
        "npm_config_globalconfig": str(home / "npmrc-global"),
        "npm_config_registry": "https://registry.npmjs.org",
        "npm_config_update_notifier": "false",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    }


def _empty_npm_config(home: Path) -> None:
    """用户级与全局 npm 配置固定指向本轮受控空文件。"""
    for name in (".npmrc", "npmrc-global"):
        (home / name).touch(mode=0o600)


def setup() -> Path:
    """Install the locked miniprogram-ci into the managed tool directory.

    npm reaches only the public registry inside a sandbox that sees neither business
    sources, hosted keys nor user credentials; the executor lock keeps builds out."""
    action = "安装出码工具"
    with db.connect() as conn:
        _refuse_pending(conn, None, action)
    with _lock() as held:
        if not held:
            raise PreviewError("微信预览执行器正在运行，请稍后再运行 setup")
        with db.connect() as conn:
            _refuse_pending(conn, None, action)
            repos = _registered(conn)
        node, version = tool_node()
        npm = _npm(node)
        tools = _tools()
        shared.private_dir(tools)
        shutil.rmtree(tools / "node_modules", ignore_errors=True)
        (tools / TOOL_MARKER).unlink(missing_ok=True)
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(MANIFEST / name, tools / name)
        work = tools / f".setup-{secrets.token_hex(4)}"
        for name in ("home", "tmp", "npm-cache"):
            shared.private_dir(work / name)
        _empty_npm_config(work / "home")
        logs = db.home() / "logs" / "wechat"
        shared.private_dir(logs)
        with shared.RunLog(logs / "setup.log", _keys()) as log:
            profile = shared.sandbox_profile(
                deny=[*shared.default_deny(repos), _keys()],
                read=[node.resolve().parent.parent, tools],
                write=[tools],
                network="https",
            )
            code, _ = shared.run_logged(
                [node, npm, "ci", "--no-audit", "--no-fund"],
                cwd=tools,
                env=_env(node, work / "home", work / "tmp", work / "npm-cache"),
                profile=profile,
                log=log,
                timeout=INSTALL_SECONDS,
                cancel=lambda: False,
            )
        shutil.rmtree(work, ignore_errors=True)
        try:
            done = (
                json.loads(
                    (tools / "node_modules/miniprogram-ci/package.json").read_bytes()
                ).get("version")
                == TOOL_VERSION
            )
        except (OSError, ValueError, AttributeError):
            done = False
        if code or not done:
            raise PreviewError(
                "miniprogram-ci 安装失败或版本不符，详见 logs/wechat/setup.log"
            )
        shared.json_write(
            tools / TOOL_MARKER,
            {
                "version": TOOL_VERSION,
                "node": version,
                "node_path": str(node.resolve()),
                "lock_sha256": shared.digest(
                    (tools / "package-lock.json").read_bytes()
                ),
                "installed_at": db.now(),
            },
        )
    return tools


def _pending(conn, pid: str | None) -> list[int]:
    """Runs that are queued, building, uploading or refreshing; for upgrade, stop and tool work."""
    sql = (
        "SELECT r.id FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.result IN ('queued','building','uploading') OR w.qr_refreshing=1"
    )
    args: tuple = ()
    if pid:
        sql += " AND r.project_id=?"
        args = (pid,)
    return [row[0] for row in conn.execute(sql + " ORDER BY r.id", args)]


def _refuse_pending(conn, pid: str | None, action: str) -> None:
    pending = _pending(conn, pid)
    if pending:
        raise PreviewError(
            f"存在进行中的微信预览任务（运行 {'、'.join(map(str, pending))}），"
            f"请先停止对应预览再{action}"
        )


def active_runs(conn, pid: str) -> list[dict]:
    """Active (pending, refreshing or ready) WeChat preview runs of one project."""
    rows = conn.execute(
        "SELECT r.id, r.project_id, r.number, r.result, w.qr_refreshing "
        "FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.project_id=? AND r.stage='wechat' AND ("
        "r.result IN ('queued','building','uploading','ready') OR w.qr_refreshing=1"
        ") ORDER BY r.id",
        (pid,),
    ).fetchall()
    return [dict(row) for row in rows]


def stop_active(pid: str, reason: str, actor: str = "管理员") -> list[int]:
    """Stop every active WeChat preview run of `pid` so config updates can proceed."""
    from ..preview import settle

    stopped: list[int] = []
    numbers: set[int] = set()
    with db.connect(write=True) as conn:
        for row in active_runs(conn, pid):
            _stop(conn, row, reason, actor)
            stopped.append(int(row["id"]))
            if row["number"] is not None:
                numbers.add(int(row["number"]))
        for number in sorted(numbers):
            settle(conn, pid, number)
    for run_id in stopped:
        stop(run_id)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and any(executor_running(rid) for rid in stopped):
        time.sleep(0.1)
    return stopped


def _refuse_active(conn, pid: str | None, action: str) -> None:
    """The stricter limit of `wechat set`/`remove`/placeholder: no ready preview either."""
    pending = _pending(conn, pid)
    sql = "SELECT r.id FROM runs r WHERE r.stage='wechat' AND r.result='ready'"
    args: tuple = ()
    if pid:
        sql += " AND r.project_id=?"
        args = (pid,)
    ready = [row[0] for row in conn.execute(sql, args)]
    if pending or ready:
        raise PreviewError(
            f"存在未结束的微信预览（运行 {'、'.join(map(str, [*pending, *ready]))}），"
            f"请先停止当前预览再{action}"
        )


# ---- 全局互斥锁、唤醒与恢复 --------------------------------------------------------------------------


@dataclass(frozen=True)
class Held:
    """Outcome of taking the executor lock: whether this process holds it, and the record
    the previous holder left behind (what it was working on when it last ran)."""

    locked: bool
    previous: dict = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.locked


@contextmanager
def _lock(*, run_id: int = 0):
    """The one lock of builds, coding, refreshing and tool installation.

    The file records PID, process start identity and the current run, so a stop request can
    verify whom it signals; a second executor finds it taken and exits at once."""
    root = _root()
    shared.private_dir(root)
    with (root / "lock").open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield Held(False)
            return
        try:
            # Read under the lock, before our own record replaces the last one.
            previous = _lock_state()
            _write_lock(handle, run_id)
            yield Held(True, previous)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _write_lock(handle, run_id: int, child: int = 0, *, requested_at: str = "") -> None:
    handle.seek(0)
    handle.truncate()
    handle.write(
        json.dumps(
            {
                "pid": os.getpid(),
                "start": shared.process_identity(os.getpid()),
                "run": run_id,
                "child": child,
                "qr_refresh_requested_at": requested_at,
            }
        )
    )
    handle.flush()


def _lock_state() -> dict:
    try:
        value = json.loads((_root() / "lock").read_bytes())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _lock_update(run_id: int, child: int = 0, *, requested_at: str = "") -> None:
    """Only the process that owns the lock rewrites its record."""
    state = _lock_state()
    if state.get("pid") == os.getpid():
        if run_id and run_id == state.get("run") and not requested_at:
            requested_at = state.get("qr_refresh_requested_at", "")
        with (_root() / "lock").open("a") as handle:
            _write_lock(handle, run_id, child, requested_at=requested_at)


def executor_running(run_id: int | None = None) -> bool:
    """Whether a live executor of this user holds the lock, optionally for one run."""
    state = _lock_state()
    pid = state.get("pid")
    if not isinstance(pid, int) or WORKER not in shared.command_line(pid):
        return False
    return (
        bool(shared.process_identity(pid))
        and state.get("start") == shared.process_identity(pid)
        and (run_id is None or state.get("run") == run_id)
    )


def _notify(run_id: int) -> None:
    """Ask the executor that holds `run_id` to re-check it at once. PID, start identity and
    command line are verified first; the executor also re-checks every two seconds anyway."""
    state = _lock_state()
    if executor_running(run_id):
        pid = state.get("pid")
        if isinstance(pid, int):
            shared.signal_pid(pid, signal.SIGUSR1)


def wake() -> subprocess.Popen | None:
    return shared.wake_executor("wechat", WORKER)


def _work() -> bool:
    """Queued work, a refresh request or a leftover state: only then is an executor started."""
    with db.connect() as conn:
        return bool(
            conn.execute(
                "SELECT 1 FROM runs WHERE stage='wechat' AND result IN "
                "('queued','building','uploading') UNION SELECT 1 FROM wechat_runs "
                "WHERE qr_refreshing=1 LIMIT 1"
            ).fetchone()
        )


def tick() -> bool:
    """The minute wake-up, before the repair Worker takes its own lock: recover what a crash
    left behind and start an executor when there is anything to do. A running executor
    drains the queue itself, so a busy lock means there is nothing to start."""
    if os.getenv("BUGPILOT_PREVIEW_ID") or not _work():
        return False
    with _lock() as held:
        if not held:
            return False
        with db.connect(write=True) as conn:
            recover(conn, held.previous)
        janitor(held.previous)
    wake()
    return True


def recover(conn, previous: dict) -> None:
    """With the lock held and no executor alive: leftover building/uploading runs failed,
    dangling refreshes are reset. A queued run or a refresh request is not evidence of a
    crash: a refresh only dangled when the dead executor's record names that request."""
    reason = "执行器中断，本轮未完成；请新建运行重试"
    for row in conn.execute(
        "SELECT project_id, number, id FROM runs WHERE stage='wechat' "
        "AND result IN ('building','uploading')"
    ).fetchall():
        conn.execute(
            "UPDATE runs SET result='failed', finished_at=?, error=? WHERE id=?",
            (db.now(), reason, row["id"]),
        )
        release_slot(conn, row["id"])
        _issue_event(
            conn,
            row,
            "Worker",
            f"微信预览 #{row['id']} {reason}",
        )
    for row in conn.execute(
        "SELECT r.project_id, r.number, w.run_id, w.qr_refresh_requested_at FROM wechat_runs w JOIN runs r "
        "ON r.id=w.run_id WHERE w.qr_refreshing=1 AND r.result='ready'"
    ).fetchall():
        if previous.get("run") != row["run_id"] or previous.get("pid") == os.getpid():
            continue
        # 旧版锁只记录运行编号。新版锁必须匹配到同一次刷新。
        if (
            "qr_refresh_requested_at" in previous
            and previous["qr_refresh_requested_at"] != row["qr_refresh_requested_at"]
        ):
            continue
        conn.execute(
            "UPDATE wechat_runs SET qr_refreshing=0, qr_refresh_member_id=NULL, qr_error=? WHERE run_id=?",
            ("重新出码中断，可稍后重试", row["run_id"]),
        )
        _issue_event(
            conn,
            row,
            "Worker",
            f"微信预览 #{row['run_id']} 重新出码中断，可稍后重试",
        )


def janitor(previous: dict) -> None:
    """Holding the lock: drop leftovers of failed, stopped, replaced or deleted runs and the
    temporary directories of ready ones; failures only reach the local log."""
    root = _root()
    if not root.is_dir():
        return
    with db.connect() as conn:
        states = {
            row["id"]: row["result"]
            for row in conn.execute(
                "SELECT r.id, r.result FROM runs r JOIN wechat_runs w ON w.run_id=r.id"
            )
        }
    child = previous.get("child")
    if isinstance(child, int) and child > 0:
        # The step a crashed executor was running; its session outlived the leader.
        shared.end_processes(shared.session_members(child), grace=1)
    notes = []
    for project in sorted(root.iterdir()):
        if not project.is_dir() or project.is_symlink():
            continue
        for run in sorted(project.iterdir()):
            if (
                not run.is_dir()
                or run.is_symlink()
                or not re.fullmatch(r"run-\d+", run.name)
            ):
                continue
            state = states.get(int(run.name[4:]))
            try:
                if not (run / shared.MARKER).is_file():
                    raise PreviewError("缺少受管标记，未清理")
                if state not in ACTIVE:
                    shutil.rmtree(run)
                elif state == "ready":
                    shared.end_processes(shared.leftovers(run), grace=1)
                    for name in ("source", "home", "tmp"):
                        shutil.rmtree(run / name, ignore_errors=True)
            except (OSError, PreviewError) as exc:
                notes.append(f"{run}: {exc}")
        try:
            next(project.iterdir())
        except StopIteration:
            project.rmdir()
        except OSError:
            pass
    if notes:
        log = db.home() / "logs" / "wechat" / "janitor.log"
        shared.private_dir(log.parent)
        with log.open("ab") as out:
            out.write(shared.scrub(f"{db.now()} 未清理：{'；'.join(notes)}\n".encode()))


def stop(run_id: int) -> None:
    """After the API wrote the target state: an executor still holding the run ends and
    cleans it; a run nobody uses is removed here. Work a freed slot unblocks is woken."""
    if executor_running(run_id):
        _notify(run_id)
    else:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT project_id FROM runs WHERE id=?", (run_id,)
            ).fetchone()
        if row:
            _remove(run_dir(row["project_id"], run_id))
    if _work():
        wake()


def _remove(run: Path) -> None:
    """Only a managed run directory with its marker is ever deleted."""
    if run.exists() and not run.is_symlink() and (run / shared.MARKER).is_file():
        shutil.rmtree(run)
    try:
        next(run.parent.iterdir())
    except StopIteration:
        run.parent.rmdir()
    except OSError:
        pass


def release_slot(conn, run_id: int) -> None:
    conn.execute(
        "UPDATE wechat_runs SET qr_refreshing=0, qr_refresh_member_id=NULL WHERE run_id=? AND qr_refreshing=1",
        (run_id,),
    )


def _issue_event(conn, row, actor: str, text: str) -> None:
    """项目级运行没有问题时间线；普通问题运行保持原有事件。"""
    if row["number"] is not None:
        db.event(conn, row["project_id"], row["number"], "wechat", actor, text)


def _issue_notification(conn, event: str, row, **kwargs) -> bool:
    """项目级运行不进入按 Bug 责任人流转的通知队列。"""
    if row["number"] is None:
        return False
    return bool(notify.enqueue(conn, event, row["project_id"], row["number"], **kwargs))


def cleanup_project(pid: str) -> None:
    """After a project's rows are gone: its previews, hosted keys and project cache."""
    for path in (run_dir(pid, 0).parent, _keys() / pid, cache_dir(pid)):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)


# ---- 入队、刷码请求与授权撤销 ------------------------------------------------------------------------


def enqueue(
    conn, pid: str, number: int, *, target: str, origin: str, actor: str
) -> int | None:
    """Persist a queued WeChat run inside the caller's write transaction.

    Only Git-free checks happen here (single repository, one repair commit, enabled and
    authorized); the executor compares the build control plane later. The issue's previous
    run is stopped and its slot released in the same transaction."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise PreviewError("隔离预览副本内不能生成微信预览")
    cfg = config(conn, pid)
    if not cfg or not cfg["enabled"]:
        raise PreviewError("项目未启用微信预览")
    if origin == "auto" and not cfg["auto_preview"]:
        return None
    repos = _repos(conn, pid)
    if len(repos) != 1:
        raise PreviewError("微信预览仅支持单仓库项目")
    if target == "prod" and not cfg["prod_script"]:
        raise PreviewError("未登记正式构建")
    bug = conn.execute(
        "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
    ).fetchone()
    states = ("modified",) if origin == "auto" else ("modified", "retest")
    if not bug or bug["status"] not in states:
        raise PreviewError("只有已修改或待复测的 Bug 可以生成预览码")
    run = _latest_repair(conn, pid, number)
    fix = _fix(run, repos[0]["name"])
    if not run or not fix or not run["branch"].startswith("bugpilot/"):
        raise PreviewError("找不到唯一的修复提交")
    now = db.now()
    old = conn.execute(
        "SELECT id FROM runs WHERE project_id=? AND number=? AND stage='wechat' "
        "AND result IN ('queued','building','uploading','ready')",
        (pid, number),
    ).fetchone()
    if old:
        conn.execute(
            "UPDATE runs SET result='stopped', finished_at=? WHERE id=?",
            (now, old["id"]),
        )
        release_slot(conn, old["id"])
        db.event(
            conn, pid, number, "wechat", actor, f"微信预览 #{old['id']} 已被新运行替换"
        )
    conn.execute(
        "UPDATE bugs SET status='modified', test_version='' "
        "WHERE project_id=? AND number=? AND status='retest'",
        (pid, number),
    )
    detail = f"{TARGET_LABEL[target]}，{ORIGIN_LABEL[origin]}，提交 {fix[:8]}"
    run_id = conn.execute(
        "INSERT INTO runs(project_id,number,stage,result,started_at,heartbeat,summary,tests,"
        "branch,commits) VALUES(?,?,'wechat','queued',?,?,?,'[]',?,?)",
        (
            pid,
            number,
            now,
            int(time.time()),
            f"{TARGET_LABEL[target]} · 提交 {fix[:8]} · {ORIGIN_LABEL[origin]}{_note()}",
            run["branch"],
            json.dumps([f"{repos[0]['name']}: {fix}"]),
        ),
    ).lastrowid
    conn.execute(
        "INSERT INTO wechat_runs(run_id,target,origin,appid) VALUES(?,?,?,?)",
        (run_id, target, origin, _appid(cfg, target)),
    )
    db.event(
        conn,
        pid,
        number,
        "wechat",
        actor,
        f"微信预览运行 #{run_id} 已加入队列（{detail}）{_note()}",
    )
    # 另一端已就绪时问题仍在待复测；只有本端时与过去一样回到已修改。
    from ..preview import settle

    settle(conn, pid, number)
    return run_id


def enqueue_auto(conn, pid: str, number: int, actor: str = "Worker") -> int | None:
    """Inside the transaction that records a finished repair; touches Git only when `--watch` is configured."""
    cfg = config(conn, pid)
    watch = shared.listed_json(cfg["watch"]) if cfg else []
    if (
        cfg
        and cfg["enabled"]
        and cfg["auto_preview"]
        and shared.repair_watch_missed(conn, pid, number, watch)
    ):
        db.event(
            conn,
            pid,
            number,
            "wechat",
            actor,
            f"已跳过微信自动出码：本次修复未改动监听路径（{'、'.join(watch)}）",
        )
        return None
    try:
        return enqueue(conn, pid, number, target="test", origin="auto", actor=actor)
    except PreviewError:
        return None


def view(conn, pid: str, number: int | None, *, admin: bool) -> WechatPreview | None:
    """问题或项目级微信预览；停用项目只保留已有就绪二维码的只读视图。"""
    cfg = config(conn, pid)
    active = bool(cfg and cfg["enabled"])
    row = conn.execute(
        "SELECT r.id, r.result, w.target, w.origin, w.appid, w.robot, w.qr_generated_at, "
        "w.qr_refresh_requested_at, w.qr_count, w.qr_refreshing, w.qr_error "
        "FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.project_id=? AND r.number IS ? AND r.stage='wechat' "
        "ORDER BY r.id DESC LIMIT 1",
        (pid, number),
    ).fetchone()
    if not active and (row is None or row["result"] != "ready"):
        return None
    value = WechatPreview(
        targets=_targets(cfg) if cfg else ["test"],
        auto_preview=bool(cfg and cfg["auto_preview"]),
        placeholder=placeholder(),
    )
    if row is None:
        return value
    value.target = row["target"]
    value.origin = row["origin"]
    value.appid = row["appid"]
    value.robot = int(row["robot"] or 0)
    value.qr_generated_at = row["qr_generated_at"]
    value.qr_refresh_requested_at = row["qr_refresh_requested_at"]
    value.qr_count = row["qr_count"]
    value.qr_refreshing = bool(row["qr_refreshing"])
    value.qr_error = row["qr_error"]
    if row["result"] == "ready":
        value.qr_url = (
            f"/api/projects/{pid}/preview/{row['id']}/qr"
            if number is None
            else f"/api/projects/{pid}/bugs/{number}/previews/{row['id']}/qr"
        )
        value.can_refresh = active and (
            admin if number is None else row["target"] == "test" or admin
        )
    return value


def request_refresh(
    conn,
    pid: str,
    number: int | None,
    run_id: int,
    *,
    admin: bool,
    project_member_id: int | None = None,
) -> str:
    """Queue an asynchronous refresh; returns the reason when the request is refused."""
    row = conn.execute(
        "SELECT r.result, w.target, w.origin, w.qr_refreshing, w.qr_generated_at, "
        "w.qr_refresh_requested_at FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.id=? AND r.project_id=? AND r.number IS ? AND r.stage='wechat'",
        (run_id, pid, number),
    ).fetchone()
    bug = (
        None
        if number is None
        else conn.execute(
            "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
        ).fetchone()
    )
    cfg = config(conn, pid)
    if not row or row["result"] != "ready":
        return "预览运行已变化，请核对当前运行后重试"
    if number is not None and (not bug or bug["status"] != "retest"):
        return "只有待复测的预览可以重新出码"
    if number is None and not admin:
        if project_member_id is None:
            return "仅管理员可刷新项目预览"
        if (
            row["origin"] != "manual"
            or row["target"] != "test"
            or not conn.execute(
                "SELECT 1 FROM members WHERE project_id=? AND user_id=?",
                (pid, project_member_id),
            ).fetchone()
        ):
            return "无权刷新此项目预览"
    if not cfg or not cfg["enabled"]:
        return "项目已停用微信预览，不能继续刷码"
    if row["target"] == "prod" and not admin:
        return "仅管理员可刷新正式构建"
    if row["qr_refreshing"]:
        return "正在重新出码，请稍候"
    if not _cooldown_over(row["qr_generated_at"], row["qr_refresh_requested_at"]):
        return "距离上次出码或请求不足 60 秒，请稍候"
    changed = conn.execute(
        "UPDATE wechat_runs SET qr_refreshing=1, qr_refresh_requested_at=?, "
        "qr_refresh_member_id=?, qr_error='' "
        "WHERE run_id=? AND qr_refreshing=0",
        (db.now(), project_member_id if number is None and not admin else None, run_id),
    ).rowcount
    return "" if changed else "正在重新出码，请稍候"


def _require_refresh(conn, row: dict) -> None:
    """同一运行能反复刷码，按请求时间区分前后两次，外发及换图前复核成员权限。"""
    pending = conn.execute(
        "SELECT 1 FROM wechat_runs w JOIN runs r ON r.id=w.run_id "
        "WHERE w.run_id=? AND r.result='ready' AND w.qr_refreshing=1 "
        "AND w.qr_refresh_requested_at=? AND (w.qr_refresh_member_id IS NULL OR EXISTS ("
        "SELECT 1 FROM members m WHERE m.project_id=r.project_id AND m.user_id=w.qr_refresh_member_id))",
        (row["id"], row["qr_refresh_requested_at"]),
    ).fetchone()
    if not pending or _unauthorized(conn, row["id"]):
        raise Cancelled("授权已撤销或运行已变化")
    if not _source_current(conn, row):
        raise Cancelled("项目主分支或头提交已变化")


def _cooldown_over(generated: str, requested: str) -> bool:
    """Successful and failed requests alike count from the last generation or request."""
    floor = datetime(1970, 1, 1, tzinfo=UTC)
    stamps = []
    for raw in (generated, requested):
        try:
            stamps.append(datetime.fromisoformat(raw) if raw else floor)
        except ValueError:
            stamps.append(floor)
    return (datetime.now(UTC) - max(stamps)).total_seconds() >= REFRESH_COOLDOWN


def cancel_pending(
    conn, pid: str, *, origin: str | None, reason: str, actor: str
) -> list[int]:
    """Authorization revoked: stop the runs that have not reached ready (one origin or
    all) and drop pending refreshes; ready previews stay viewable."""
    sql = (
        "SELECT r.id, r.project_id, r.number FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
        "WHERE r.project_id=? AND r.stage='wechat' "
        "AND r.result IN ('queued','building','uploading')"
    )
    args: tuple = (pid,)
    if origin:
        sql += " AND w.origin=?"
        args = (pid, origin)
    stopped = []
    for row in conn.execute(sql, args).fetchall():
        conn.execute(
            "UPDATE runs SET result='stopped', finished_at=?, error=? WHERE id=?",
            (db.now(), reason, row["id"]),
        )
        _issue_event(
            conn,
            row,
            actor,
            f"微信预览 #{row['id']} 已取消：{reason}",
        )
        stopped.append(row["id"])
    if origin is None:
        conn.execute(
            "UPDATE wechat_runs SET qr_refreshing=0, qr_refresh_member_id=NULL, qr_error=? "
            "WHERE qr_refreshing=1 AND run_id IN ("
            "SELECT id FROM runs WHERE project_id=? AND stage='wechat' AND result='ready')",
            (reason, pid),
        )
    return stopped


def set_enabled(conn, pid: str, value: bool, actor: str) -> None:
    """Inside the API's write transaction: the project switch of WeChat previews."""
    cfg = config(conn, pid)
    if value:
        if cfg is None:
            raise PreviewError("请先在 Mac 上运行 bugpilot wechat set 登记构建与私钥")
        if cfg["enabled"]:
            return
        info = project_info(conn, {"id": pid}, _repos(conn, pid))
        if info.reasons:
            raise PreviewError("；".join(info.reasons))
        conn.execute(
            "UPDATE wechat_configs SET enabled=1, updated_at=? WHERE project_id=?",
            (db.now(), pid),
        )
        return
    if cfg is not None and cfg["enabled"]:
        conn.execute(
            "UPDATE wechat_configs SET enabled=0, updated_at=? WHERE project_id=?",
            (db.now(), pid),
        )
        cancel_pending(conn, pid, origin=None, reason="项目已停用微信预览", actor=actor)


def set_auto_preview(conn, pid: str, value: bool, actor: str) -> None:
    """修复后自动生成预览码：默认关闭，与确认后自动合入分别授权。"""
    cfg = config(conn, pid)
    if cfg is None or (value and not cfg["enabled"]):
        raise PreviewError("请先启用微信预览")
    conn.execute(
        "UPDATE wechat_configs SET auto_preview=?, updated_at=? WHERE project_id=?",
        (int(value), db.now(), pid),
    )
    if not value:
        cancel_pending(
            conn, pid, origin="auto", reason="已关闭修复后自动生成预览码", actor=actor
        )


# ---- 快照、工具链与产物 --------------------------------------------------------------------------------


def _repo(row: dict, git_home: Path) -> repair.Repo:
    """三端共用仓库核验：问题运行绑定修复分支；项目运行绑定登记主分支的固定头提交。"""
    with db.connect() as conn:
        repos = _repos(conn, row["project_id"])
        latest = (
            None
            if row["number"] is None
            else _latest_repair(conn, row["project_id"], row["number"])
        )
        cfg = config(conn, row["project_id"])
    strict_scripts = bool(
        cfg
        and (
            shared.listed_json(cfg["restore"])
            or (cfg["build_network"] and cfg["build_network"] != "none")
        )
    )
    if len(repos) != 1:
        raise PreviewError("微信预览仅支持单仓库项目")
    item = repos[0]
    if row["number"] is None:
        if row.get("origin") != "manual":
            raise PreviewError("项目级预览只能由管理员手动发起")
        if row.get("stage") == "wechat" and row.get("target") != "test":
            raise PreviewError("项目级微信预览仅支持测试构建")
        try:
            repo = shared.project_repo(repos, git_home)
        except repair.RepairError as exc:
            raise PreviewError(f"仓库 Git 检查未通过：{exc}") from exc
        if repo.branch != row["branch"] or repo.base != row["fix"]:
            raise PreviewError("项目主分支或头提交已变化，请重新生成预览")
        # 项目运行以当前主分支固定 OID 为源，不是修复提交；首笔与合并提交都没有
        # “唯一修复父提交”的前提，也不做修复差异或控制面父提交比较。
        return repo
    if not latest or _fix(latest, item["name"]) != row["fix"]:
        raise PreviewError("修复提交已变化，请重新生成预览")
    source = Path(item["path"]).resolve()
    if source.is_relative_to(shared.previews_root()):
        raise PreviewError("业务仓库不能位于预览受管目录内")
    try:
        repo = repair.Repo(
            name=item["name"],
            source=source,
            worktree=Path("/nonexistent"),
            branch=item["branch"],
            stack=item.get("stack", ""),
            checks=[],
            guides=[],
            work_branch=row["branch"],
        )
        repair._baseline(repo, git_home)

        def git(*args: str) -> bytes:
            return repair._git(repo.source, git_home, *args)

        branch = row["branch"]
        ref = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
        if not ref.startswith("refs/heads/bugpilot/"):
            raise PreviewError("修复分支不在 bugpilot/ 前缀内")
        head = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        if head.decode().strip() != row["fix"]:
            raise PreviewError("修复分支已变化，不能生成与修复不同的提交")
        from .. import preview

        with db.connect() as conn:
            candidate = preview.validate_candidate(
                conn, row["project_id"], row["number"], repo, row["fix"], git_home
            )
        if not candidate and (
            len(git("rev-list", "--parents", "-n", "1", row["fix"]).decode().split())
            != 2
        ):
            raise PreviewError("修复提交必须只有一个基线父提交")
        changed = (
            git(
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-z",
                f"{row['fix']}^",
                row["fix"],
            )
            .decode()
            .split("\0")
        )
    except repair.RepairError as exc:
        raise PreviewError(f"仓库 Git 检查未通过：{exc}") from exc
    hits = sorted(
        name
        for name in changed
        if name
        and _is_control(name, strict_scripts=strict_scripts)
        and not shared.is_version_only_manifest_commit(
            repo.source, git_home, f"{row['fix']}^", row["fix"], name
        )
    )
    if hits:
        raise PreviewError("修复提交改动了依赖或构建控制面文件：" + "、".join(hits))
    return repo


def _source_current(conn, row: dict) -> bool:
    """项目级外发与绑定前复核当前主分支；问题运行沿用原有修复绑定检查。"""
    return row["number"] is not None or shared.project_source_matches(conn, row)


def _check_npmrc(path: Path) -> None:
    """Only allow harmless project-level .npmrc options; reject registries, auth and hooks."""
    if not os.path.lexists(path):
        return
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
            raise PreviewError("快照含包管理器配置或钩子 .npmrc：文件类型或大小不合规")
        text = path.read_bytes().decode("utf-8-sig")
    except PreviewError:
        raise
    except (OSError, UnicodeError) as exc:
        raise PreviewError("快照含包管理器配置或钩子 .npmrc：无法读取") from exc
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if "=" not in line:
            raise PreviewError("快照含包管理器配置或钩子 .npmrc：格式无效")
        key, val = (part.strip() for part in line.split("=", 1))
        key_lower = key.lower()
        if (
            key_lower not in _SAFE_NPMRC_KEYS
            or "${" in val
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
        ):
            raise PreviewError(f"快照含包管理器配置或钩子 .npmrc：不允许配置项 {key}")


def _valid_workspaces(raw) -> bool:
    """Validate npm workspaces declaration (list or {packages: [...]}) has safe relative entries."""
    patterns = (
        raw
        if isinstance(raw, list)
        else raw.get("packages")
        if isinstance(raw, dict) and isinstance(raw.get("packages"), list)
        else None
    )
    if not patterns:
        return False
    for item in patterns:
        if not isinstance(item, str) or not item.strip():
            return False
        text = item.strip().lstrip("!").rstrip("/")
        if (
            not text
            or text.startswith("/")
            or "\\" in text
            or ".." in PurePosixPath(text).parts
        ):
            return False
    return True


def _npm_manager_supported(package: dict) -> bool:
    manager = package.get("packageManager")
    return manager is None or (
        isinstance(manager, str)
        and re.fullmatch(r"npm@\d+\.\d+\.\d+(?:\+[\w.]+)?", manager) is not None
    )


def _manifest(
    work_root: Path,
    script: str,
    *,
    source: Path | None = None,
    script_root: Path | None = None,
) -> None:
    """Dependency scope: npm with package-lock.json only, public HTTPS sources, optional
    in-repo npm workspaces, harmless .npmrc allowlist only, no foreign package-manager hooks."""
    # A static npm workspace can install at the root but run a child package's script.
    script_root = script_root or work_root
    children = []
    folder = work_root
    for part in script_root.relative_to(work_root).parts:
        folder = folder / part
        if any(os.path.lexists(folder / name) for name in detect._NODE_LOCKS):
            raise PreviewError("子目录有独立锁文件，不能使用根目录的 package-lock.json")
        children.append(folder)
    for folder in dict.fromkeys((source or work_root, work_root, *children)):
        for hook in _HOOKS:
            if os.path.lexists(folder / hook):
                raise PreviewError(
                    f"快照含包管理器配置或钩子 {hook}，不从仓库读取这类配置"
                )
        _check_npmrc(folder / ".npmrc")
        if os.path.lexists(folder / "pnpm-workspace.yaml"):
            raise PreviewError("不支持多包工作区")
    locks = [name for name in detect._NODE_LOCKS if os.path.lexists(work_root / name)]
    if not locks:
        raise PreviewError("缺少 package-lock.json：微信预览需要锁文件")
    if locks != ["package-lock.json"] or not stat.S_ISREG(
        (work_root / "package-lock.json").lstat().st_mode
    ):
        raise PreviewError("只支持 package-lock.json，发现：" + "、".join(locks))
    package = _json(work_root / "package.json")
    has_workspaces = "workspaces" in package and package["workspaces"] is not None
    if has_workspaces and not _valid_workspaces(package["workspaces"]):
        raise PreviewError("不支持多包工作区：workspaces 配置不安全或格式无效")
    script_package = package
    if not _npm_manager_supported(package):
        raise PreviewError(
            "packageManager 必须是 npm 且与锁文件一致；pnpm、Yarn、Bun 不支持"
        )
    for folder in children:
        if folder == script_root or os.path.lexists(folder / "package.json"):
            script_package = _json(folder / "package.json")
            if not _npm_manager_supported(script_package):
                raise PreviewError("子目录 packageManager 必须是 npm 且与锁文件一致")
    scripts = script_package.get("scripts")
    if (
        not isinstance(scripts, dict)
        or not isinstance(scripts.get(script), str)
        or not scripts[script].strip()
    ):
        raise PreviewError(f"package.json 没有可执行的 {script} 脚本")
    packages = _json(work_root / "package-lock.json").get("packages")
    if not isinstance(packages, dict):
        raise PreviewError("只支持 lockfileVersion 3 的 package-lock.json")
    work_resolved = work_root.resolve()
    for name, entry in packages.items():
        if not isinstance(entry, dict):
            raise PreviewError("锁文件条目格式无效")
        if entry.get("link"):
            resolved = entry.get("resolved")
            if not has_workspaces or not isinstance(resolved, str) or not resolved:
                raise PreviewError(f"不支持本地路径依赖：{name}")
            rel = PurePosixPath(resolved)
            if rel.is_absolute() or ".." in rel.parts or "\\" in resolved:
                raise PreviewError(f"不支持本地路径依赖：{name}")
            target = work_root.joinpath(*rel.parts)
            if (
                target.is_symlink()
                or not target.is_dir()
                or not target.resolve().is_relative_to(work_resolved)
            ):
                raise PreviewError(f"不支持本地路径依赖：{name}")
            continue
        resolved = entry.get("resolved")
        if resolved is not None and (
            not isinstance(resolved, str) or not resolved.startswith(_REGISTRIES)
        ):
            raise PreviewError(f"依赖 {name} 不来自受支持的公共 HTTPS 包源")


def _json(path: Path) -> dict:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise PreviewError(f"{path.name} 无法解析") from exc
    if not isinstance(value, dict):
        raise PreviewError(f"{path.name} 无法解析")
    return value


def _control_hashes(source: Path) -> dict[str, str]:
    """The control plane as the snapshot holds it; compared again after the install step."""
    hashes: dict[str, str] = {}
    for root_dir, dirs, files in os.walk(source):
        dirs[:] = sorted(d for d in dirs if d not in {"node_modules", ".git"})
        rel_dir = Path(root_dir).relative_to(source)
        for fname in sorted(files):
            rel = (rel_dir / fname).as_posix()
            if rel.startswith("./"):
                rel = rel[2:]
            if _is_control(rel, strict_scripts=True):
                path = Path(root_dir) / fname
                if path.is_file() and not path.is_symlink():
                    hashes[rel] = shared.digest(path.read_bytes())
    return hashes


def _copy_tree(origin: Path, dist: Path) -> None:
    """The trusted parent copies the build output file by file: directory FDs, O_NOFOLLOW,
    fstat and st_nlink == 1; links, odd files, fold conflicts and oversized output fail."""
    seen: set[str] = set()
    count = total = 0

    def walk(folder: int, relative: tuple[str, ...]) -> None:
        nonlocal count, total
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                if not relative and name in _SKIPPED:
                    continue
                key = shared.fold("/".join((*relative, name)))
                if key in seen:
                    raise PreviewError("产物在 macOS 上有文件名冲突")
                seen.add(key)
                info = entry.stat(follow_symlinks=False)
                target = dist.joinpath(*relative, name)
                if stat.S_ISDIR(info.st_mode):
                    shared.private_dir(target)
                    child = os.open(
                        name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                        dir_fd=folder,
                    )
                    try:
                        walk(child, (*relative, name))
                    finally:
                        os.close(child)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise PreviewError("产物包含符号链接、硬链接或异常文件")
                if info.st_size > DIST_FILE:
                    raise PreviewError("产物单个文件超过 32 MiB 上限")
                count += 1
                total += info.st_size
                if count > DIST_FILES or total > DIST_TOTAL:
                    raise PreviewError("产物文件数量或总大小超过上限")
                fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
                )
                with open(fd, "rb") as handle:
                    opened = os.fstat(handle.fileno())
                    if (
                        not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1
                        or (opened.st_dev, opened.st_ino, opened.st_size)
                        != (info.st_dev, info.st_ino, info.st_size)
                    ):
                        raise PreviewError("产物文件在净化时发生变化")
                    remaining = opened.st_size
                    with target.open("xb") as out:
                        while remaining and (
                            chunk := handle.read(min(remaining, 1024 * 1024))
                        ):
                            out.write(chunk)
                            remaining -= len(chunk)
                    if remaining or handle.read(1):
                        raise PreviewError("产物文件在净化时发生变化")
                target.chmod(0o600)

    # 不只验证最后一级：产物相对路径的中间目录也是构建进程可写的。
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    anchor, *parts = origin.absolute().parts
    top = os.open(anchor, flags)
    try:
        try:
            for part in parts:
                child = os.open(part, flags, dir_fd=top)
                os.close(top)
                top = child
        except OSError as exc:
            raise PreviewError(
                "构建脚本没有生成登记的产物目录，或产物路径含链接"
            ) from exc
        shared.private_dir(dist)
        walk(top, ())
    finally:
        os.close(top)
    if not count:
        raise PreviewError("构建产物为空")


def _inventory(dist: Path) -> dict:
    """Per-file relative path, size and SHA-256 of dist/, read with the same strictness."""
    files: list[dict] = []

    def walk(folder: int, relative: tuple[str, ...]) -> None:
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    child = os.open(
                        name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                        dir_fd=folder,
                    )
                    try:
                        walk(child, (*relative, name))
                    finally:
                        os.close(child)
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise PreviewError("产物包含符号链接、硬链接或异常文件")
                digest, size = hashlib.sha256(), 0
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
                with open(fd, "rb") as handle:
                    while chunk := handle.read(1024 * 1024):
                        digest.update(chunk)
                        size += len(chunk)
                files.append(
                    {
                        "path": "/".join((*relative, name)),
                        "size": size,
                        "sha256": digest.hexdigest(),
                    }
                )

    top = os.open(dist, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        walk(top, ())
    finally:
        os.close(top)
    files.sort(key=lambda item: item["path"])
    return {"algorithm": "sha256", "files": files}


def _canonical(inventory: dict) -> bytes:
    return json.dumps(inventory, ensure_ascii=False, sort_keys=True).encode()


def _project_config(raw: bytes, appid: str) -> bytes:
    """Rewrite project.config.json to the minimum the code step may read: AppID,
    compileType, a validated libVersion, boolean compile switches and in-package ignore
    rules. Root paths, urlCheck and every other field are dropped."""
    value = _json_bytes(raw)
    if value.get("appid") != appid:
        raise PreviewError("产物 project.config.json 的 AppID 与登记不一致")
    if value.get("compileType", "miniprogram") != "miniprogram":
        raise PreviewError("仅支持 compileType 为 miniprogram 的产物")
    if value.get("extAppid") or value.get("directCommit"):
        raise PreviewError("不支持含 extAppid/directCommit 的第三方扩展项目")
    lib = value.get("libVersion") or "latest"
    if not isinstance(lib, str) or not _LIB_VERSION.fullmatch(lib.strip()):
        raise PreviewError("project.config.json 的 libVersion 格式无效")
    setting = value.get("setting")
    if setting is not None and not isinstance(setting, dict):
        raise PreviewError("project.config.json 的 setting 格式无效")
    options = value.get("packOptions")
    if options is not None and not isinstance(options, dict):
        raise PreviewError("project.config.json 的 packOptions 格式无效")
    rules = (options or {}).get("ignore") or []
    ignore = [
        {"type": rule["type"], "value": rule["value"]}
        for rule in (rules if isinstance(rules, list) else [])
        if _ignore_rule(rule)
    ]
    inc_rules = (options or {}).get("include") or []
    include = [
        {"type": rule["type"], "value": rule["value"]}
        for rule in (inc_rules if isinstance(inc_rules, list) else [])
        if _ignore_rule(rule)
    ]
    pack_options: dict = {"ignore": ignore}
    if include:
        pack_options["include"] = include
    clean = {
        "appid": appid,
        "compileType": "miniprogram",
        "libVersion": lib.strip(),
        "setting": {
            key: setting[key]
            for key in _SETTING_KEYS
            if isinstance((setting or {}).get(key), bool)
        },
        "packOptions": pack_options,
    }
    return json.dumps(clean, ensure_ascii=False, indent=2).encode() + b"\n"


def _json_bytes(raw: bytes) -> dict:
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise PreviewError("project.config.json 无法解析") from exc
    if not isinstance(value, dict):
        raise PreviewError("project.config.json 无法解析")
    return value


def _ignore_rule(rule) -> bool:
    """Only folder/file/suffix/prefix rules that stay inside the package survive."""
    if not isinstance(rule, dict) or rule.get("type") not in _IGNORE_TYPES:
        return False
    value = rule.get("value")
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if (
        any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
        or "\\" in value
        or ":" in value
    ):
        return False
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        return False
    return value.startswith(".") if rule["type"] == "suffix" else True


def _sanitize(origin: Path, dist: Path, appid: str) -> str:
    """Verify and sanitize the build output into dist/; returns the manifest digest."""
    _copy_tree(origin, dist)
    pages = _json(dist / "app.json").get("pages")
    if (
        not isinstance(pages, list)
        or not pages
        or not all(isinstance(page, str) and page for page in pages)
    ):
        raise PreviewError("产物 app.json 不合法")
    if os.path.lexists(dist / "ext.json"):
        raise PreviewError("不支持含 ext.json 的第三方扩展项目")
    config = dist / "project.config.json"
    if not config.is_file():
        raise PreviewError("产物缺少 project.config.json")
    config.write_bytes(_project_config(config.read_bytes(), appid))
    config.chmod(0o600)
    inventory = _inventory(dist)
    shared.json_write(dist.parent / "dist.sha256.json", inventory)
    return shared.digest(_canonical(inventory))


def _verify_manifest(dist: Path, expected: str) -> None:
    """Before the first code and every refresh: the same file set, sizes and SHA-256."""
    try:
        stored = json.loads(
            shared.read_regular(dist.parent / "dist.sha256.json", DIST_FILE)
        )
    except (OSError, ValueError, RecursionError) as exc:
        raise PreviewError("产物缺失或摘要不符") from exc
    inventory = _inventory(dist)
    if stored != inventory or shared.digest(_canonical(inventory)) != expected:
        raise PreviewError("产物缺失或摘要不符")


# ---- 执行器 ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    kind: str
    run_id: int


def _next() -> Task | None:
    """Refreshes first (oldest request), then builds by run id."""
    with db.connect() as conn:
        row = conn.execute(
            "SELECT w.run_id FROM wechat_runs w JOIN runs r ON r.id=w.run_id "
            "WHERE w.qr_refreshing=1 AND r.result='ready' "
            "ORDER BY w.qr_refresh_requested_at, w.run_id LIMIT 1"
        ).fetchone()
        if row:
            return Task("refresh", row["run_id"])
        row = conn.execute(
            "SELECT r.id FROM runs r JOIN wechat_runs w ON w.run_id=r.id "
            "WHERE r.stage='wechat' AND r.result='queued' ORDER BY r.id LIMIT 1"
        ).fetchone()
        if row:
            return Task("build", row["id"])
    return None


class Executor(shared.BuildExecutor):
    """Holds the WeChat lock and drains queued builds and refresh requests one at a time."""

    def __init__(self):
        super().__init__(_run_row, _unauthorized, _stop)
        self.allowed = ()
        self._stage = ""

    def _step(
        self,
        name: str,
        argv: list,
        cwd: Path,
        env: dict,
        profile: str,
        log,
        timeout: float,
    ) -> None:
        log.write(f"\n== {name} ==\n".encode())
        try:
            code, _ = shared.run_logged(
                argv,
                cwd=cwd,
                env=env,
                profile=profile,
                log=log,
                timeout=timeout,
                cancel=self.cancelled,
                pulse=self.pulse,
                on_start=lambda pid: _lock_update(self.run_id, pid),
            )
        except Cancelled as exc:
            raise Cancelled(f"{name}{exc}") from None
        finally:
            _lock_update(self.run_id, 0)
        if code:
            raise _StepFailed(f"{name}失败（exit {code}）")

    _DEFAULT_STEP = _step

    # -- 构建 --------------------------------------------------------------------------------------------

    def build(self, run_id: int) -> None:
        row = self._claim(run_id)
        if row is None:
            return
        _lock_update(run_id)
        self.run_id, self.allowed = run_id, ("building", "uploading")
        run = run_dir(row["project_id"], run_id)
        self._stage = "prepare"
        try:
            try:
                with shared.RunLog(log_path(run_id), _keys()) as log:
                    log.write(
                        f"== 微信预览 #{run_id} {TARGET_LABEL[row['target']]} · "
                        f"{ORIGIN_LABEL[row['origin']]} · 提交 {row['fix'][:8]}{_note()} ==\n".encode()
                    )
                    try:
                        shared.prepare_run(run)
                        _empty_npm_config(run / "home")
                        self._pipeline(row, run, log)
                    except Cancelled as exc:
                        shared.log_exception(log, stage=self._stage, exc=exc)
                        self._fail(run_id, run, str(exc) or "已取消", cancelled=True)
                    except (
                        PreviewError,
                        repair.RepairError,
                        isolation.IsolationError,
                        OSError,
                        sqlite3.Error,
                        ValueError,
                        subprocess.SubprocessError,
                    ) as exc:
                        shared.log_exception(log, stage=self._stage, exc=exc)
                        self._fail(run_id, run, _reason(exc))
            except (
                PreviewError,
                repair.RepairError,
                isolation.IsolationError,
                OSError,
                sqlite3.Error,
                ValueError,
                subprocess.SubprocessError,
            ) as exc:
                shared.write_stderr_diagnostic(
                    stage="log_open", exc=exc, private=(_keys(),)
                )
                self._fail(run_id, run, _reason(exc))
        finally:
            self.run_id, self.allowed, self._stage = 0, (), ""
            _lock_update(0)

    def _pipeline(self, row: dict, run: Path, log) -> None:
        pid, target = row["project_id"], row["target"]
        started = time.monotonic()
        self._stage = "snapshot"

        def budget(seconds: float) -> float:
            """The whole run is bounded by a monotonic clock, not by any wall-clock heartbeat."""
            if time.monotonic() - started > RUN_SECONDS:
                raise Cancelled("超过单轮时限")
            return seconds

        git_home = run / "home" / "git"
        shared.private_dir(git_home)
        repo = _repo(row, git_home)
        with db.connect() as conn:
            cfg = dict(config(conn, pid))
            deny = [*shared.default_deny(_registered(conn)), _keys()]
        source = run / "source"
        try:
            archive = repair._git(
                repo.source, git_home, "archive", "--format=tar", row["fix"]
            )
        except repair.RepairError as exc:
            raise PreviewError(f"无法读取修复提交快照：{exc}") from exc
        if len(archive) > SOURCE_TOTAL:
            raise PreviewError("修复提交快照超过 256 MiB 上限")
        shared.extract(
            archive,
            source,
            files=SOURCE_FILES,
            file_size=SOURCE_FILE,
            total=SOURCE_TOTAL,
        )
        project_dir = cfg.get("project_dir") or ""
        work_root = _work_root(source, project_dir)
        node, npm, version, origin = resolve_node(
            source, cfg["node_fallback"], project_dir
        )
        log.write(
            f"== Node.js {version}（{'仓库声明' if origin == 'repo' else '兜底版本'}） ==\n".encode()
        )
        script, dist = cfg[f"{target}_script"], cfg[f"{target}_dist"]
        _manifest(work_root, script, source=source)
        command, scope = shared.npm_command(node, npm, source, work_root)
        before = _control_hashes(source)
        cache = cache_dir(pid)
        shared.private_dir(cache)
        runtime = node.resolve().parent.parent
        home, tmp = run / "home", run / "tmp"
        use_nm_cache = (
            type(self)._step is Executor._DEFAULT_STEP and "_step" not in self.__dict__
        )
        nm_key = shared.node_modules_snapshot_key(version, before, extra=scope)
        nm_scope = f"wechat-{pid}"
        restored_nm = use_nm_cache and shared.restore_node_modules_snapshot(
            nm_scope, nm_key, work_root / "node_modules", source
        )
        self._stage = "install"
        if restored_nm:
            log.write(
                "\n== 依赖安装 ==\n== 已通过 APFS 写时复制复用受管锁文件依赖快照 ==\n".encode()
            )
        else:
            install_deadline = time.monotonic() + INSTALL_SECONDS
            for attempt in (1, 2, 3):
                try:
                    self._step(
                        "依赖安装",
                        [*command, "ci", "--no-audit", "--no-fund"],
                        work_root,
                        _env(node, home, tmp, cache),
                        shared.sandbox_profile(
                            deny=deny,
                            read=[source, home, tmp, runtime, cache],
                            write=[source, home, tmp, cache],
                            network="https",
                        ),
                        log,
                        budget(install_deadline - time.monotonic()),
                    )
                    break
                except _StepFailed:
                    if attempt == 3 or install_deadline - time.monotonic() < 60:
                        raise
                    log.write(f"== 依赖安装重试 {attempt + 1}/3 ==\n".encode())
        # 安装阶段允许生命周期脚本联网执行，因此编译前复核入口脚本未被改写。
        if _control_hashes(source) != before:
            raise PreviewError("安装阶段改写了 package.json、锁文件或构建配置，已停止")
        if use_nm_cache and not restored_nm:
            shared.save_node_modules_snapshot(
                nm_scope, nm_key, work_root / "node_modules", source
            )
        # 托管输入在依赖安装之后才挂回：允许生命周期脚本联网的那一步读不到它们。
        restore = shared.listed_json(cfg.get("restore") or "[]")
        restored_reads = (
            shared.link_restored(source, restore, repo.source, git_home)
            if restore
            else []
        )
        changed_files = (
            []
            if row["number"] is None
            else shared.changed_files(repo.source, row["fix"]) or []
        )
        if not any(_SCRIPTS_RE.search(name) for name in changed_files):
            auto_reads, auto_labels = shared.auto_link_ignored_inputs(
                source, repo.source, git_home, platform="wechat"
            )
            if auto_reads:
                restored_reads.extend(auto_reads)
                log.write(
                    f"== 已自动关联本地未入库配置：{'、'.join(auto_labels)} ==\n".encode()
                )
        build_network = (
            cfg.get("build_network")
            if cfg.get("build_network") in _BUILD_NETWORKS
            else "none"
        )
        self._stage = "build"
        self._step(
            "受控联网编译" if build_network == "https" else "断网编译",
            [*command, "run", script],
            work_root,
            {
                **_env(node, home, tmp, tmp / "npm-cache"),
                "npm_config_registry": "https://registry.invalid",
            },
            shared.sandbox_profile(
                deny=deny,
                read=[source, home, tmp, runtime, *restored_reads],
                write=[source, home, tmp],
                network=build_network,
            ),
            log,
            budget(BUILD_SECONDS),
        )
        self._stage = "sanitize"
        manifest = _sanitize(
            source.joinpath(*PurePosixPath(dist).parts), run / "dist", row["appid"]
        )
        shutil.rmtree(source)
        with db.connect(write=True) as conn:
            conn.execute(
                "UPDATE wechat_runs SET manifest_sha256=? WHERE run_id=?",
                (manifest, row["id"]),
            )
        # 业务构建可写 tmp，出码前重建，禁止它留下 npm 配置、缓存或输出文件。
        shutil.rmtree(tmp)
        _verify_manifest(run / "dist", manifest)
        # 出码会把构建包发往微信/COS：外发前再核一次状态与授权。
        self._check()
        with db.connect(write=True) as conn:
            if not _source_current(conn, row):
                raise Cancelled("项目主分支或头提交已变化")
            _, pool = _config_robots(config(conn, pid))
            robot = _allocate_robot(conn, row["appid"], pool, row["id"])
            if not conn.execute(
                "UPDATE runs SET result='uploading', heartbeat=? WHERE id=? AND result='building'",
                (int(time.time()), row["id"]),
            ).rowcount:
                raise Cancelled("运行已被替换")
            conn.execute(
                "UPDATE wechat_runs SET robot=? WHERE run_id=?",
                (robot, row["id"]),
            )
        row = {**row, "robot": robot}
        self._stage = "code"
        png = self._code(row, run, log, budget(UPLOAD_SECONDS))
        self._stage = "bind"
        _replace_qr(run, png)
        for name in ("home", "tmp"):
            shutil.rmtree(run / name)
        should_wake = False
        with db.connect(write=True) as conn:
            bound, should_wake = _bind(conn, row, manifest, qr_path=run / "qr.png")
            if not bound:
                raise Cancelled("就绪复核未通过")
        if should_wake:
            notify.wake()

    def _code(self, row: dict, run: Path, log, timeout: float) -> bytes:
        """出码：两种模式共用的父进程流水线，只有子进程命令不同。"""
        dist, tmp = run / "dist", run / "tmp"
        shared.private_dir(tmp)
        _empty_npm_config(tmp)
        dest = tmp / f"qrcode-{secrets.token_hex(8)}.bin"
        status = tmp / f"status-{secrets.token_hex(8)}.json"
        argv, deny, read, network, stdin, kind = self._code_command(row, dest, status)
        profile = shared.sandbox_profile(
            deny=deny, read=[dist, *read], write=[tmp], network=network
        )
        robot = f" · robot {row['robot']}" if row.get("robot") else ""
        log.write(
            (
                f"\n== 出码（占位，不联网）{robot} ==\n"
                if kind == "placeholder"
                else f"\n== 出码（miniprogram-ci）{robot} ==\n"
            ).encode()
        )

        def check_refresh() -> None:
            if row.get("result") == "ready" and row["number"] is None:
                with db.connect() as conn:
                    _require_refresh(conn, row)

        def started(pid: int) -> None:
            _lock_update(row["id"], pid)
            # 启动子进程和写锁均可能耗时，在通过 stdin 交付参数前再核对一次。
            check_refresh()

        tmp_fd = os.open(tmp, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                check_refresh()
                code, _ = shared.run_logged(
                    argv,
                    cwd=tmp,
                    env=_code_env(Path(argv[0]).resolve(), tmp),
                    profile=profile,
                    log=log,
                    timeout=timeout,
                    cancel=self.cancelled,
                    pulse=self.pulse,
                    stdin=stdin,
                    on_start=started,
                )
            except Cancelled as exc:
                raise Cancelled(f"出码{exc}") from None
            finally:
                _lock_update(row["id"], 0)
            if code:
                raise PreviewError(_upload_reason(kind, tmp_fd, status.name))
            try:
                data = shared.read_regular(dest.name, shared.QR_BYTES, dir_fd=tmp_fd)
            except OSError:
                data = b""
            return shared.qr_png(data)
        finally:
            try:
                for name in (dest.name, status.name):
                    with suppress(FileNotFoundError, IsADirectoryError):
                        os.unlink(name, dir_fd=tmp_fd)
            finally:
                os.close(tmp_fd)

    def _code_command(self, row: dict, dest: Path, status: Path) -> tuple:
        """The only fork between placeholder and real coding: the child's argv and sandbox.

        The private key reaches the child through stdin only: never argv, environment,
        snapshot, QR directory or logs."""
        with db.connect() as conn:
            deny = [*shared.default_deny(_registered(conn)), _keys()]
        if placeholder():
            argv = [
                sys.executable,
                "-I",
                "-c",
                PLACEHOLDER_SCRIPT.read_text(),
                str(dest),
            ]
            read = sorted({Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()})
            return argv, deny, read, "none", None, "placeholder"
        tool = tool_status()
        if not tool.ok or tool.node is None:
            raise PreviewError(f"出码工具未就绪：{tool.reason}")
        dist = run_dir(row["project_id"], row["id"]) / "dist"
        scope = " project" if row["number"] is None else f"#{row['number']}"
        payload = {
            "tool": str(_tools()),
            "appid": row["appid"],
            "projectPath": str(dist),
            "privateKey": _read_key(key_path(row["project_id"], row["appid"])),
            "robot": int(row["robot"]),
            "desc": (
                f"BugPilot {row['project_id']}{scope} run {row['id']} "
                f"{row['target']} {row['fix'][:8]} r{row['robot']}"
            ),
            "qrcodeOutputDest": str(dest),
            "statusPath": str(status),
            "setting": _json(dist / "project.config.json")["setting"],
            "mode": COMPILE_SETTINGS,
        }
        # The wrapper itself lives under the user directory (denied by default): only this
        # one file is read back, never the installation or the data root around it.
        return (
            [tool.node, str(CI_SCRIPT)],
            deny,
            [_tools(), tool.node.resolve().parent.parent, CI_SCRIPT],
            "outbound",
            json.dumps(payload).encode(),
            "real",
        )

    # -- 刷码 --------------------------------------------------------------------------------------------

    def refresh(self, run_id: int) -> None:
        with db.connect() as conn:
            row = _run_row(conn, run_id)
        if row is None or row["result"] != "ready":
            return
        _lock_update(run_id, requested_at=row["qr_refresh_requested_at"])
        self.run_id, self.allowed = run_id, ("ready",)
        run = run_dir(row["project_id"], run_id)
        self._stage = "refresh"
        try:
            try:
                with shared.RunLog(log_path(run_id), _keys()) as log:
                    log.write(
                        f"\n== 重新出码 微信预览 #{run_id}{_note()} ==\n".encode()
                    )
                    try:
                        self._refresh(row, run, log)
                    except Cancelled as exc:
                        shared.log_exception(log, stage=self._stage, exc=exc)
                        self._refresh_error(
                            run_id,
                            f"重新出码{exc}",
                            row["qr_refresh_requested_at"],
                        )
                    except (
                        PreviewError,
                        repair.RepairError,
                        isolation.IsolationError,
                        OSError,
                        sqlite3.Error,
                        ValueError,
                        subprocess.SubprocessError,
                    ) as exc:
                        shared.log_exception(log, stage=self._stage, exc=exc)
                        self._refresh_error(
                            run_id,
                            _reason(exc),
                            row["qr_refresh_requested_at"],
                        )
                    finally:
                        shutil.rmtree(run / "tmp", ignore_errors=True)
            except (
                PreviewError,
                repair.RepairError,
                isolation.IsolationError,
                OSError,
                sqlite3.Error,
                ValueError,
                subprocess.SubprocessError,
            ) as exc:
                shared.write_stderr_diagnostic(
                    stage="refresh_log_open", exc=exc, private=(_keys(),)
                )
                self._refresh_error(
                    run_id,
                    _reason(exc),
                    row["qr_refresh_requested_at"],
                )
        finally:
            self.run_id, self.allowed, self._stage = 0, (), ""
            _lock_update(0)

    def _refresh(self, row: dict, run: Path, log) -> None:
        self._check()
        git_home = run / "tmp" / "git"
        shared.private_dir(git_home)
        _repo(row, git_home)
        _verify_manifest(run / "dist", row["manifest_sha256"])
        with db.connect() as conn:
            _require_refresh(conn, row)
            _, pool = _config_robots(config(conn, row["project_id"]))
            robot = _allocate_robot(
                conn, row["appid"], pool, row["id"], preferred=int(row["robot"])
            )
        png = self._code({**row, "robot": robot}, run, log, UPLOAD_SECONDS)
        shutil.rmtree(run / "tmp")
        with db.connect(write=True) as conn:
            # 持写事务核对授权与请求；迟到的结果既不能改数据库，也不能换掉旧码。
            _require_refresh(conn, row)
            if not conn.execute(
                "UPDATE wechat_runs SET robot=?, qr_generated_at=?, qr_count=qr_count+1, "
                "qr_refreshing=0, qr_refresh_member_id=NULL, qr_error='' WHERE run_id=? AND qr_refreshing=1",
                (robot, db.now(), row["id"]),
            ).rowcount:
                raise Cancelled("授权已撤销或运行已变化")
            _replace_qr(run, png)
            should_wake = _issue_notification(
                conn,
                "preview.qr_ready",
                row,
                detail=(
                    f"微信小程序预览 #{row['id']} 二维码已刷新"
                    f"（{TARGET_LABEL[row['target']]}，CI 机器人 {robot}，提交 {row['fix'][:8]}）"
                ),
                image_path=run / "qr.png",
            )
        if should_wake:
            notify.wake()

    def _refresh_error(self, run_id: int, reason: str, requested_at: str = "") -> None:
        """失败保留原就绪状态和旧码，只写脱敏原因。"""
        should_wake = False
        with db.connect(write=True) as conn:
            changed = conn.execute(
                "UPDATE wechat_runs SET qr_refreshing=0, qr_refresh_member_id=NULL, qr_error=? "
                "WHERE run_id=? AND qr_refreshing=1 AND qr_refresh_requested_at=?",
                (reason[:300], run_id, requested_at),
            ).rowcount
            if changed:
                row = conn.execute(
                    "SELECT project_id, number FROM runs WHERE id=?", (run_id,)
                ).fetchone()
                if row:
                    _issue_event(
                        conn,
                        row,
                        "Worker",
                        f"微信预览 #{run_id} {reason}",
                    )
                    should_wake = _issue_notification(
                        conn,
                        "preview.qr_failed",
                        row,
                        detail=f"微信预览 #{run_id} 刷码失败：{reason}",
                    )
        if should_wake:
            notify.wake()

    # -- 收尾 --------------------------------------------------------------------------------------------

    def _fail(
        self, run_id: int, run: Path, reason: str, *, cancelled: bool = False
    ) -> None:
        self._finish_failed(
            run_id,
            reason,
            cancelled=cancelled,
            kind="wechat",
            event="preview.qr_failed",
            detail=f"微信预览 #{run_id} 生成失败：{reason}",
        )
        _remove(run)


def _replace_qr(run: Path, png: bytes) -> None:
    """二维码验证并落盘：原子替换 qr.png。"""
    temp = run / f".qr-{secrets.token_hex(6)}.png"
    with temp.open("xb") as out:
        out.write(png)
    temp.chmod(0o600)
    os.replace(temp, run / "qr.png")


def _stop(conn, row: dict, reason: str, actor: str) -> None:
    conn.execute(
        "UPDATE runs SET result='stopped', finished_at=?, error=? WHERE id=? "
        "AND result IN ('queued','building','uploading','ready')",
        (db.now(), reason[:300], row["id"]),
    )
    release_slot(conn, row["id"])
    _issue_event(
        conn,
        row,
        actor,
        f"微信预览 #{row['id']} 已停止：{reason}",
    )


def _bind(
    conn, row: dict, manifest: str, *, qr_path: Path | None = None
) -> tuple[bool, bool]:
    """就绪事务：项目级复核主分支头提交；问题级保留原修复绑定与验收流转。"""
    rid, pid, number = row["id"], row["project_id"], row["number"]
    project = number is None
    current = conn.execute("SELECT result FROM runs WHERE id=?", (rid,)).fetchone()
    if not current or current["result"] != "uploading" or _unauthorized(conn, rid):
        return False, False
    if project:
        if (
            row.get("origin") != "manual"
            or row.get("target") != "test"
            or not _source_current(conn, row)
        ):
            return False, False
    else:
        bug = conn.execute(
            "SELECT status FROM bugs WHERE project_id=? AND number=?", (pid, number)
        ).fetchone()
        # 另一端已就绪时问题已在待复测：本端就绪同样成立，测试版本由 settle 重算。
        if not bug or bug["status"] not in ("modified", "retest"):
            return False, False
        repos = _repos(conn, pid)
        latest = _latest_repair(conn, pid, number)
        if (
            len(repos) != 1
            or not latest
            or _fix(latest, repos[0]["name"]) != row["fix"]
            or latest["branch"] != row["branch"]
            or not shared.conflict_source_matches(conn, row)
        ):
            return False, False
    now = db.now()
    conn.execute(
        "UPDATE runs SET result='ready', finished_at=?, summary=?, heartbeat=? WHERE id=?",
        (
            now,
            f"{TARGET_LABEL[row['target']]} · 提交 {row['fix'][:8]}{_note()}",
            int(time.time()),
            rid,
        ),
    )
    conn.execute(
        "UPDATE wechat_runs SET robot=?, manifest_sha256=?, qr_generated_at=?, qr_count=1, "
        "qr_refreshing=0, qr_error='' WHERE run_id=?",
        (int(row["robot"]), manifest, now, rid),
    )
    if not project:
        from ..preview import run_version, settle

        settle(conn, pid, number)
        _issue_event(
            conn,
            row,
            "Worker",
            f"{run_version('wechat', rid)} 已就绪（{TARGET_LABEL[row['target']]}，提交 {row['fix'][:8]}）{_note()}",
        )
    woke = _issue_notification(
        conn,
        "preview.qr_ready",
        row,
        detail=(
            f"微信小程序预览 #{rid} 已就绪"
            f"（{TARGET_LABEL[row['target']]}，CI 机器人 {int(row['robot'])}，提交 {row['fix'][:8]}）"
        ),
        image_path=qr_path,
    )
    return True, woke


def _code_env(node: Path, tmp: Path) -> dict:
    """The code step's environment: neutral HOME and TMPDIR, no proxy, NO_PROXY=*, npm's
    user and global config pinned to the controlled empty files of this round."""
    return {
        "PATH": f"{node.parent}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp),
        "TMPDIR": str(tmp),
        "LANG": "en_US.UTF-8",
        "CI": "true",
        "NO_PROXY": "*",
        "no_proxy": "*",
        "npm_config_cache": str(tmp / "npm-cache"),
        "npm_config_userconfig": str(tmp / ".npmrc"),
        "npm_config_globalconfig": str(tmp / "npmrc-global"),
        "npm_config_update_notifier": "false",
        "npm_config_audit": "false",
        "npm_config_fund": "false",
    }


def _upload_reason(kind: str, tmp_fd: int, status: str) -> str:
    """Pre-classified reason only: never the raw exception or stack of the code step."""
    if kind == "placeholder":
        return "占位出码失败"
    try:
        value = json.loads(shared.read_regular(status, 4096, dir_fd=tmp_fd))
    except (OSError, ValueError, RecursionError):
        value = {}
    key = value.get("kind") if isinstance(value, dict) else None
    return (
        _UPLOAD_REASONS.get(key, "微信出码失败")
        if isinstance(key, str)
        else "微信出码失败"
    )


def _reason(exc) -> str:
    """The database and the page only ever get a short classified reason."""
    if isinstance(exc, PreviewError):
        return shared.scrub(str(exc)[:300].encode(), _keys()).decode()
    if isinstance(exc, repair.RepairError):
        return f"仓库 Git 检查未通过：{exc}"[:300]
    return f"本机执行异常（{type(exc).__name__}），请查看 bugpilot log"


def run() -> int:
    """`bugpilot wechat-worker`: the only process that builds, codes or refreshes."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return 0
    db.setup()
    with _lock() as held:
        if not held:
            return 0
        with db.connect(write=True) as conn:
            recover(conn, held.previous)
        janitor(held.previous)
        executor = Executor()
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
            signal.signal(signum, executor.on_signal)
        while task := _next():
            if task.kind == "refresh":
                executor.refresh(task.run_id)
            else:
                executor.build(task.run_id)
    return 0


# ---- CLI --------------------------------------------------------------------------------------------


def parser(sub) -> None:
    cli = sub.add_parser("wechat", help="微信小程序预览：安装出码工具、登记构建与私钥")
    commands = cli.add_subparsers(dest="wechat", required=True)
    commands.add_parser(
        "setup", help="用内置锁定清单安装 miniprogram-ci（联网，仅 npm 公共源）"
    )
    for name, help_text in (
        ("set", "登记测试/正式构建、AppID、私钥与兜底 Node 版本"),
        ("show", "显示登记与就绪状态（不显示私钥）"),
        ("remove", "删除登记并删除托管私钥"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--project", metavar="ID", help="默认按当前目录选择项目")
        if name == "set":
            command.add_argument(
                "--test-script",
                default="",
                help="测试构建脚本名（交互终端可省略进入引导）",
            )
            command.add_argument(
                "--test-dist", default="dist/build/mp-weixin", help="测试构建产物目录"
            )
            command.add_argument(
                "--test-appid",
                default="",
                help="小程序 AppID（交互终端可省略进入引导）",
            )
            command.add_argument(
                "--test-key",
                type=Path,
                help="代码上传私钥文件，复制后请删除原件；占位出码模式下可省略",
            )
            command.add_argument(
                "--prod-script", default="", help="正式构建脚本名（可选）"
            )
            command.add_argument("--prod-dist", default="dist/build/mp-weixin")
            command.add_argument("--prod-appid", default="")
            command.add_argument(
                "--prod-key",
                type=Path,
                help="正式 AppID 的私钥；与测试同一 AppID 时可省略",
            )
            command.add_argument(
                "--robot",
                default=DEFAULT_ROBOTS,
                help="1–30 的单个编号或区间（如 1-30、21-30、30），默认 1-30",
            )
            command.add_argument(
                "--node", default="", help="仓库未声明 Node 版本时的兜底版本"
            )
            command.add_argument(
                "--dir",
                default="",
                metavar="子目录",
                help="小程序 npm 工程相对仓库根的子目录，默认仓库根",
            )
            command.add_argument(
                "--restore",
                metavar="路径",
                action="append",
                default=[],
                help="挂回快照的仓库内被忽略路径（只读，编译前挂回），可重复",
            )
            command.add_argument(
                "--build-network",
                choices=_BUILD_NETWORKS,
                default="none",
                help="编译阶段网络策略：none 断网（默认）或 https 仅放行 443 与 DNS",
            )
            command.add_argument(
                "--watch",
                metavar="路径",
                action="append",
                default=[],
                help="自动出码监听的仓库内相对路径前缀（留空表示不过滤），可重复",
            )
    placeholder_cmd = commands.add_parser(
        "placeholder", help="占位出码：不出码、不联网，由管理员显式开关"
    )
    placeholder_cmd.add_argument("mode", choices=("on", "off"))


def run_cli(args) -> int:
    if args.wechat == "setup":
        setup()
        print(f"miniprogram-ci {TOOL_VERSION} 已安装到 {_tools()}（受管工具目录）。")
    elif args.wechat == "set":
        show(configure(args), detail=True)
    elif args.wechat == "show":
        with db.connect() as conn:
            row = projects_module.find(conn, args.project)
            show(project_info(conn, row, json.loads(row["repos"])), detail=True)
    elif args.wechat == "remove":
        with db.connect() as conn:
            pid = projects_module.find(conn, args.project)["id"]
        remove(pid)
        print(f"{pid} 的微信预览登记与托管私钥已删除。")
    elif args.wechat == "placeholder":
        set_placeholder(args.mode == "on")
        print(
            f"占位出码模式已{'开启' if args.mode == 'on' else '关闭'}："
            + (
                "不出码、不联网，二维码不可扫码。"
                if args.mode == "on"
                else "将按登记的私钥与已安装的 miniprogram-ci 真实出码。"
            )
        )
    return 0


def confirm_auto_preview(ui, *, placeholder: bool) -> bool:
    """Both the init wizard and standalone registration require these grants."""
    if not ui.confirm("允许微信小程序自动构建联网下载依赖？"):
        return False
    return placeholder or ui.confirm(
        "允许每次自动出码使用托管私钥向微信发送测试构建包（可能经 COS）？"
    )


def configure(args) -> WechatProject:
    """`wechat set`: scripts from the baseline package.json, safe dist paths, strict AppIDs,
    keys hosted per AppID; refused while the project has an unfinished preview."""
    action = "修改构建配置"
    with db.connect() as conn:
        row = projects_module.find(conn, args.project)
        pid, repos = row["id"], json.loads(row["repos"])
        if len(repos) != 1:
            raise PreviewError("微信预览仅支持单仓库项目，多仓库项目不能登记")
        _refuse_active(conn, pid, action)
    if not args.test_script or not args.test_appid:
        raise PreviewError(
            "缺少必填参数：--test-script 与 --test-appid（交互终端直接运行 bugpilot wechat set 可进入引导）"
        )
    for appid in (args.test_appid, args.prod_appid):
        if appid and not APPID.fullmatch(appid):
            raise PreviewError("AppID 格式无效：应为 wx 加 16 位小写十六进制")
    for dist in (args.test_dist, args.prod_dist):
        if not repair._posix_path(dist):
            raise PreviewError("产物路径须为仓库内非根目录的安全相对路径")
    robot_spec, robot_pool = parse_robots(args.robot)
    project_dir = (
        shared.relative_paths([args.dir], "工程目录")[0]
        if getattr(args, "dir", "")
        else ""
    )
    restore = shared.relative_paths(getattr(args, "restore", None) or [], "挂回路径")
    watch = shared.relative_paths(getattr(args, "watch", None) or [], "监听路径")
    build_network = getattr(args, "build_network", "none") or "none"
    if build_network not in _BUILD_NETWORKS:
        raise PreviewError("编译网络策略仅支持 none 或 https")
    if args.node:
        match = _VERSION.fullmatch(args.node)
        wanted = tuple(int(part) for part in match.groups()) if match else None
        if wanted is None or not any(
            version == wanted for version, _, _ in _scoped_nodes()
        ):
            raise PreviewError(
                "--node 必须是固定可信安装布局内已安装的版本，如 24.20.0"
            )
    if (args.prod_script or args.prod_appid or args.prod_key) and not (
        args.prod_script and args.prod_appid
    ):
        raise PreviewError("正式构建需要同时提供 --prod-script 与 --prod-appid")
    with _lock() as held:
        if not held:
            raise PreviewError("微信预览执行器正在运行，请等待当前预览完成后再修改配置")
        with db.connect() as conn:
            _refuse_active(conn, pid, action)
        repo_path = Path(repos[0]["path"])
        if restore:
            shared.check_restorable(repo_path, restore)
        scripts = _baseline_scripts(repo_path, repos[0]["branch"], project_dir)
        for name in filter(None, (args.test_script, args.prod_script)):
            if not isinstance(scripts.get(name), str) or not scripts[name].strip():
                raise PreviewError(f"脚本 {name} 不在基线 package.json 中")
        if (
            args.prod_appid
            and args.prod_appid != args.test_appid
            and args.prod_key is None
            and not key_ok(key_path(pid, args.prod_appid))
        ):
            raise PreviewError(
                f"正式构建 AppID {args.prod_appid} 尚无私钥：请提供 --prod-key"
            )
        if args.prod_key is not None:
            _store_key(args.prod_key, key_path(pid, args.prod_appid))
        if args.test_key is not None:
            _store_key(args.test_key, key_path(pid, args.test_appid))
        elif not placeholder() and not key_ok(key_path(pid, args.test_appid)):
            # 占位出码不读私钥；真实出码尚无托管私钥时必须先托管一把。
            raise PreviewError("真实出码需要代码上传私钥：请提供 --test-key")
        with db.connect(write=True) as conn:
            first = config(conn, pid) is None
            conn.execute(
                "INSERT INTO wechat_configs(project_id,enabled,auto_preview,test_script,test_dist,"
                "test_appid,prod_script,prod_dist,prod_appid,robot,robots,node_fallback,"
                "project_dir,restore,build_network,watch,updated_at) "
                "VALUES(?,0,0,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id) DO UPDATE SET "
                "test_script=excluded.test_script,test_dist=excluded.test_dist,"
                "test_appid=excluded.test_appid,prod_script=excluded.prod_script,"
                "prod_dist=excluded.prod_dist,prod_appid=excluded.prod_appid,"
                "robot=excluded.robot,robots=excluded.robots,"
                "node_fallback=excluded.node_fallback,project_dir=excluded.project_dir,"
                "restore=excluded.restore,build_network=excluded.build_network,"
                "watch=excluded.watch,updated_at=excluded.updated_at",
                (
                    pid,
                    args.test_script,
                    args.test_dist,
                    args.test_appid,
                    args.prod_script,
                    args.prod_dist if args.prod_script else "",
                    args.prod_appid,
                    robot_pool[0],
                    robot_spec,
                    args.node.lstrip("v") if args.node else "",
                    project_dir,
                    json.dumps(restore, ensure_ascii=False),
                    build_network,
                    json.dumps(watch, ensure_ascii=False),
                    db.now(),
                ),
            )
            registered = config(conn, pid)
            info = project_info(conn, {"id": pid}, repos)
    from ..cli_ui import UI

    ui = UI(
        plain=getattr(args, "plain", False),
        no_input=getattr(args, "no_input", False) or getattr(args, "as_json", False),
    )
    if (
        not first
        or info.placeholder
        or not _real_ready(info)
        or os.getenv("BUGPILOT_PREVIEW_ID")
        or not ui.can_confirm
    ):
        return info

    if not ui.confirm(
        f"{pid} 已登记。启用微信预览，允许手动出码向微信发送构建包（可能经 COS）？"
    ):
        return info
    auto_preview = ui.confirm(
        "修复后自动执行小程序构建脚本并出码？"
    ) and confirm_auto_preview(ui, placeholder=info.placeholder)
    auto_merge = not row["auto_merge"] and ui.confirm(
        "复测确认关闭后，将唯一修复提交自动合入本地基线（不推送）？"
    )

    # 确认期间不持有锁；生效前复核配置未被其他终端或网页修改。
    with _lock() as held:
        if not held:
            raise PreviewError("登记已保存，但执行器正忙；请在项目设置中启用所需选项")
        with db.connect(write=True) as conn:
            current = projects_module.find(conn, pid)
            cfg = config(conn, pid)
            if (
                cfg is None
                or cfg != registered
                or current["repos"] != row["repos"]
                or current["auto_merge"] != row["auto_merge"]
                or placeholder()
            ):
                raise PreviewError("确认期间配置已变化，未启用所选设置；请查看项目设置")
            set_enabled(conn, pid, True, "管理员")
            if auto_preview:
                set_auto_preview(conn, pid, True, "管理员")
            if auto_merge:
                conn.execute("UPDATE projects SET auto_merge=1 WHERE id=?", (pid,))
            return project_info(conn, current, repos)


def remove(pid: str) -> None:
    """`wechat remove`: the activity limit of `set`, then the registration, hosted keys,
    idle ready previews and the project cache go."""
    action = "删除微信预览登记"
    with _lock() as held:
        if not held:
            raise PreviewError("微信预览执行器正在运行，请等待当前预览完成后再删除登记")
        with db.connect(write=True) as conn:
            _refuse_pending(conn, pid, action)
            rows = conn.execute(
                "SELECT id, number FROM runs WHERE project_id=? AND stage='wechat' "
                "AND result='ready'",
                (pid,),
            ).fetchall()
            for row in rows:
                _stop(
                    conn,
                    {"id": row["id"], "project_id": pid, "number": row["number"]},
                    "已删除微信预览登记",
                    "管理员",
                )
            conn.execute("DELETE FROM wechat_configs WHERE project_id=?", (pid,))
        cleanup_project(pid)


def _store_key(source: Path, target: Path) -> None:
    """O_NOFOLLOW 打开下载原件，校验非空 PEM 后以 0600 复制进受管目录；同 AppID 只存一份。"""
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or not 0 < info.st_size <= _KEY_BYTES
            ):
                raise PreviewError("私钥文件须为不超过 64 KiB 的独立普通文件")
            data = handle.read()
    except OSError as exc:
        raise PreviewError(f"无法读取私钥文件：{source}") from exc
    if not _KEY_BEGIN.search(data):
        raise PreviewError("私钥文件不是 PEM 格式")
    shared.private_dir(target.parent)
    temp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
    with temp.open("xb") as out:
        out.write(data)
    temp.chmod(0o600)
    os.replace(temp, target)


def _baseline_scripts(source: Path, branch: str, project_dir: str = "") -> dict:
    """Script names of the baseline branch's package.json, read-only."""
    manifest = f"{project_dir}/package.json" if project_dir else "package.json"
    with tempfile.TemporaryDirectory(prefix="bugpilot-wechat-git-") as home:
        try:
            raw = repair._git(source, home, "show", f"refs/heads/{branch}:{manifest}")
        except repair.RepairError as exc:
            raise PreviewError(f"无法读取基线 {manifest}") from exc
    try:
        scripts = json.loads(raw).get("scripts", {})
    except (ValueError, AttributeError) as exc:
        raise PreviewError(f"基线 {manifest} 无法解析") from exc
    return scripts if isinstance(scripts, dict) else {}


def show(info: WechatProject, *, detail: bool = False) -> None:
    """CLI output shared by `wechat set/show`; the key content is never shown."""
    if not info.configured:
        print(
            "微信预览：未登记。运行 bugpilot wechat set --test-script … 登记测试构建。"
        )
        return
    print(
        f"微信预览：{'已启用' if info.enabled else '未启用'} · 修复后自动生成预览码："
        f"{'开' if info.auto_preview else '关'} · robot {info.robots}"
    )
    print(
        f"出码模式：占位出码（{PLACEHOLDER_NOTE}）"
        if info.placeholder
        else "出码模式：真实出码（miniprogram-ci）"
    )
    print(f"测试构建：{info.test_script} → {info.test_dist} · AppID {info.test_appid}")
    if info.prod_script:
        print(
            f"正式构建：{info.prod_script} → {info.prod_dist} · AppID {info.prod_appid}"
        )
    else:
        print("正式构建：未登记")
    if info.project_dir:
        print(f"工程目录：{info.project_dir}")
    if info.restore:
        print("挂回路径：" + "、".join(info.restore))
    if info.build_network != "none":
        print(f"编译网络：{info.build_network}（仅 443 与 DNS，禁回环）")
    if info.watch:
        print("监听路径：" + "、".join(info.watch))
    print(
        "兜底 Node.js：" + (info.node_fallback or "未登记") + "（仅在仓库未声明时使用）"
    )
    if detail:
        tool = tool_status()
        print("私钥：", "已托管（不显示内容）" if info.key_ready else "缺失或不可用")
        print("出码工具：", "已安装" if tool.ok else tool.reason)
        print("真实出码就绪：", "是" if _real_ready(info) else "否")
        print("占位模式就绪：", "是" if _placeholder_ready(info) else "否")
        for reason in info.reasons:
            print("  待处理：", reason)


def _real_ready(info: WechatProject) -> bool:
    return info.single_repo and info.tool_ready and info.key_ready and info.node_ready


def _placeholder_ready(info: WechatProject) -> bool:
    return info.placeholder and info.single_repo and info.node_ready


def _writable(path: Path) -> str:
    if not path.exists():
        return "未创建"
    return "可写" if path.is_dir() and os.access(path, os.W_OK) else "不可写"


def doctor() -> list[str]:
    """本机离线预检：工具与锁定版本、工具 Node.js、项目构建 Node.js、npm 真实路径与版本、
    单仓库、脚本与 AppID 完整性、私钥类型/归属/权限、缓存和磁盘。不外发请求，
    离线通过不等于微信端可用。"""
    tool = tool_status()
    lines = [
        "出码模式："
        + (
            f"占位出码（{PLACEHOLDER_NOTE}）"
            if placeholder()
            else "真实出码（miniprogram-ci）"
        )
    ]
    if tool.ok and tool.node is not None and tool.npm is not None:
        lines.append(
            f"miniprogram-ci：{TOOL_VERSION} 已安装 · 工具 Node {tool.node.parent.parent.name}"
            f"（{tool.node}）· npm {_npm_version(tool.npm)}（{tool.npm}）"
        )
    else:
        lines.append(f"miniprogram-ci：{tool.reason}")
    cache = isolation.cache_home()
    lines.append(
        f"工具目录：{_tools().parent}（{_writable(_tools().parent)}） · "
        f"项目缓存：{cache}（{_writable(cache)}） · "
        f"数据根可用磁盘：{shutil.disk_usage(db.home()).free // (1024 * 1024)} MiB"
    )
    with db.connect() as conn:
        for row in conn.execute("SELECT * FROM projects ORDER BY id"):
            repos = json.loads(row["repos"])
            info = project_info(conn, row, repos)
            if not info.configured:
                continue
            pid = row["id"]
            lines.append(
                f"{pid} {row['name']}：微信预览 {'已启用' if info.enabled else '未启用'} · "
                f"修复后自动出码 {'开' if info.auto_preview else '关'}"
            )
            lines.append(
                f"  测试构建 {info.test_script} → {info.test_dist} · AppID {info.test_appid}"
                f" · 私钥 {_key_state(pid, info.test_appid)}"
            )
            if info.prod_script:
                lines.append(
                    f"  正式构建 {info.prod_script} → {info.prod_dist} · AppID {info.prod_appid}"
                    f" · 私钥 {_key_state(pid, info.prod_appid)}"
                )
            lines.append(
                f"  robot {info.robots} · 兜底 Node {info.node_fallback or '未登记'} · "
                f"项目构建 Node：{_node_summary(repos, info.node_fallback, info.project_dir)}"
            )
            extras = []
            if info.project_dir:
                extras.append(f"工程目录 {info.project_dir}")
            if info.restore:
                extras.append("挂回路径 " + "、".join(info.restore))
            if info.build_network != "none":
                extras.append(f"编译网络 {info.build_network}")
            if info.watch:
                extras.append("监听路径 " + "、".join(info.watch))
            if extras:
                lines.append("  " + " · ".join(extras))
            lines.append(
                f"  真实出码就绪：{'是' if _real_ready(info) else '否'} · "
                f"占位模式就绪：{'是' if _placeholder_ready(info) else '否'}"
            )
            lines.extend(f"  待处理：{reason}" for reason in info.reasons)
    return lines


def _key_state(pid: str, appid: str) -> str:
    return "已托管" if key_ok(key_path(pid, appid)) else "缺失或类型/归属/权限异常"


def _node_summary(repos: list[dict], fallback: str, project_dir: str = "") -> str:
    if len(repos) != 1:
        return "多仓库项目不支持"
    try:
        *_, version, origin = resolve_node(
            Path(repos[0]["path"]), fallback, project_dir
        )
    except PreviewError as exc:
        return str(exc)
    return f"{version}（{'仓库声明' if origin == 'repo' else '兜底版本'}）"
