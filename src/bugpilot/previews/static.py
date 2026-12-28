"""Web static previews: local-only registration, multi-mode sandboxed build (direct
static HTML, local build script, or Node/Vue/React/Vite/SSG bundlers) and Caddy static
hosting over loopback HTTP or LAN HTTPS.

Configuration lives in the managed settings table and recipes are changed only from the
local CLI (web settings may toggle enabled / auto_preview switches). Legacy Vite-only
recipes keep their exact offline behavior and loopback-only defaults."""

from __future__ import annotations

from collections.abc import Callable
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
from types import SimpleNamespace

from .. import db, detect, isolation, repair
from ..models import StaticPreviewProject
from . import shared
from .shared import Cancelled, PreviewError

KIND = "static"
SETTING_PREFIX = "static_preview:"
NODE_MIN = (24, 20, 0)
NODE_MAX = (25, 0, 0)
INSTALL_SECONDS = 900
BUILD_SECONDS = 600
INSTALL_ATTEMPTS = 3

MODES = ("direct", "script", "node")
ACCESS_MODES = ("loopback", "lan")
CSP_MODES = ("strict", "standard")
NETWORK_MODES = ("none", "https")

_ENV_FILES = (".env", ".env.local", ".env.production", ".env.production.local")
_CACHE_FILES = 200_000
_CACHE_FILE = 64 * 1024 * 1024
_CACHE_TOTAL = 2 * 1024 * 1024 * 1024
_CSP_STRICT = (
    "default-src 'self'; connect-src 'none'; worker-src 'none'; form-action 'none'; "
    "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; "
    "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'"
)
_CSP_STANDARD = (
    "default-src 'self'; connect-src 'self'; worker-src 'self' blob:; "
    "form-action 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; "
    "img-src 'self' https: data: blob:; font-src 'self' https: data:; "
    "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'"
)
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,512}\Z")
_NPM_SCRIPT = re.compile(r"[A-Za-z0-9:._-]{1,64}\Z")
_NODE_PIN = re.compile(r"v?(\d+)\.(\d+)\.(\d+)\Z")
_FRONTEND_SUBDIRS = (
    "web",
    "frontend",
    "client",
    "site",
    "website",
    "admin",
    "h5",
    "app",
    "docs",
)
_DIRECT_SKIP_TOP = frozenset(
    {
        ".git",
        ".github",
        ".gitignore",
        ".gitattributes",
        ".vscode",
        ".idea",
        ".DS_Store",
        "node_modules",
        "dist",
        "build",
        "out",
        "docs",
        "scripts",
        "tests",
        "test",
        "AGENTS.md",
        "AGENTS.override.md",
        "CLAUDE.md",
        "README.md",
        "LICENSE",
        "build.sh",
    }
)
_BUILD_CONFIG_PATTERNS = (
    "vite.config.",
    "webpack.config.",
    "rspack.config.",
    "rsbuild.config.",
    "astro.config.",
    "next.config.",
    "nuxt.config.",
    "svelte.config.",
    "vue.config.",
    "postcss.config.",
    "tailwind.config.",
    "tsconfig",
)
_WEB_BUNDLER_DEPS = frozenset(
    {
        "vue",
        "nuxt",
        "@vitejs/plugin-vue",
        "react",
        "next",
        "@vitejs/plugin-react",
        "@vitejs/plugin-react-swc",
        "svelte",
        "@sveltejs/kit",
        "astro",
        "vite",
        "vitepress",
        "webpack",
        "@rspack/core",
        "@rsbuild/core",
        "react-scripts",
        "@vue/cli-service",
        "parcel",
    }
)


# ---- 路径与配方工具 ----------------------------------------------------------------------------------


def _safe_rel(raw: str, what: str, *, allow_dot: bool = False) -> str:
    if not isinstance(raw, str):
        raise PreviewError(f"{what}格式无效")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned or cleaned == ".":
        if allow_dot:
            return "."
        raise PreviewError(f"{what}不能为空或为当前目录")
    if "\x00" in cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise PreviewError(f"{what}包含非法字符")
    if cleaned.startswith("/") or "\\" in raw:
        raise PreviewError(f"{what}必须是仓库内相对路径")
    parts = [part for part in PurePosixPath(cleaned).parts if part != "."]
    if not parts or any(part in ("..", "") for part in parts):
        raise PreviewError(f"{what}不能越出仓库目录")
    return "/".join(parts)


def _safe_file(path: Path, root: Path) -> Path | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        resolved = path.resolve(strict=True)
        return resolved if resolved.is_relative_to(root.resolve()) else None
    except (OSError, RuntimeError):
        return None


def _read_small_text(path: Path, root: Path, limit: int = 256 * 1024) -> str | None:
    safe = _safe_file(path, root)
    if safe is None:
        return None
    try:
        with safe.open("rb") as handle:
            data = handle.read(limit + 1)
        if len(data) > limit:
            return None
        return data.decode("utf-8-sig", "replace")
    except OSError:
        return None


def _parse_build_sh_dist(text: str) -> str:
    """Best-effort, read-only extraction of the publish output directory from build.sh."""
    vars_map: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r'^([A-Z_][A-Z0-9_]*)=(["\']?)([^"\'#]+)\2', stripped)
        if not match:
            continue
        name, _, val = match.groups()
        val = val.strip()
        if "SCRIPT_DIR" in val and "$(cd" in val:
            vars_map[name] = "."
            continue
        expanded = val
        for key, mapped in vars_map.items():
            expanded = expanded.replace(f"${key}", mapped).replace(
                f"${{{key}}}", mapped
            )
        expanded = expanded.replace("$SCRIPT_DIR/", "").replace("${SCRIPT_DIR}/", "")
        expanded = expanded.strip().lstrip("./")
        if expanded and "$" not in expanded and " " not in expanded:
            vars_map[name] = expanded
    for preferred in (
        "PUBLISH_DIR",
        "OUT_DIR",
        "OUTPUT_DIR",
        "DIST_DIR",
        "BUILD_DIR",
        "DIST_ROOT",
    ):
        candidate = vars_map.get(preferred, "")
        if candidate and candidate != ".":
            try:
                return _safe_rel(candidate, "产物目录")
            except PreviewError:
                pass
    for token in ("dist/sites", "dist", "build", "out", "public"):
        if re.search(rf"(?<![\w/-]){re.escape(token)}(?![\w/-])", text):
            return token
    return "dist"


def _detect_node_recipe(directory: Path, root: Path) -> dict | None:
    text = _read_small_text(directory / "package.json", root)
    if text is None:
        return None
    try:
        pkg = json.loads(text)
    except ValueError:
        return None
    if not isinstance(pkg, dict):
        return None
    deps: set[str] = set()
    for field in (
        "dependencies",
        "devDependencies",
        "peerDependencies",
        "optionalDependencies",
    ):
        section = pkg.get(field)
        if isinstance(section, dict):
            deps.update(section.keys())
    scripts = pkg.get("scripts")
    if not isinstance(scripts, dict):
        scripts = {}
    is_uni = any(
        dep.startswith("@dcloudio/uni-") or dep == "@dcloudio/vite-plugin-uni"
        for dep in deps
    )
    if not is_uni and not (deps & _WEB_BUNDLER_DEPS):
        return None

    rel_dir = directory.relative_to(root).as_posix()
    script_name = ""
    dist_dir = "dist"
    spa = True
    flavor = "web"

    if is_uni:
        # Pure mini-program uni-app repos without build:h5 should not trigger Web static preview.
        if (
            not isinstance(scripts.get("build:h5"), str)
            or not scripts["build:h5"].strip()
        ):
            return None
        flavor = "uni-app"
        script_name = "build:h5"
        dist_dir = "dist/build/h5"
        spa = True
    elif "vitepress" in deps:
        flavor = "vitepress"
        script_name = (
            "docs:build"
            if isinstance(scripts.get("docs:build"), str)
            and scripts["docs:build"].strip()
            else "build"
        )
        dist_dir = ".vitepress/dist"
        spa = False
    elif "astro" in deps:
        flavor = "astro"
        script_name = "build"
        dist_dir = "dist"
        spa = False
    elif "nuxt" in deps:
        flavor = "nuxt"
        if isinstance(scripts.get("generate"), str) and scripts["generate"].strip():
            script_name = "generate"
            dist_dir = ".output/public"
            spa = False
        elif isinstance(scripts.get("build"), str) and scripts["build"].strip():
            script_name = "build"
            dist_dir = ".output/public"
            spa = False
    elif "next" in deps:
        flavor = "nextjs"
        script_name = "build"
        dist_dir = "out"
        spa = False
        has_export = False
        for cfg_name in (
            "next.config.mjs",
            "next.config.js",
            "next.config.ts",
            "next.config.cjs",
        ):
            cfg_text = _read_small_text(directory / cfg_name, root)
            if cfg_text and re.search(r"""output\s*:\s*['"]export['"]""", cfg_text):
                has_export = True
                break
        if not has_export:
            return None
    elif "react-scripts" in deps:
        flavor = "react"
        script_name = "build"
        dist_dir = "build"
        spa = True
    else:
        if deps & {"vue", "@vitejs/plugin-vue", "@vue/cli-service"}:
            flavor = "vue"
        elif deps & {"react", "@vitejs/plugin-react", "@vitejs/plugin-react-swc"}:
            flavor = "react"
        elif deps & {"svelte", "@sveltejs/kit"}:
            flavor = "svelte"
        else:
            flavor = "vite"
        script_name = "build"
        dist_dir = "dist"
        spa = True

    raw_script = scripts.get(script_name)
    if not isinstance(raw_script, str) or not raw_script.strip():
        return None
    if not _NPM_SCRIPT.fullmatch(script_name):
        return None

    locks = [
        name
        for name in detect._NODE_LOCKS
        if _safe_file(directory / name, root) is not None
    ]
    if not locks and directory != root:
        locks = [
            name
            for name in detect._NODE_LOCKS
            if _safe_file(root / name, root) is not None
        ]
    lock_kind = detect._NODE_LOCKS[locks[0]] if locks else "none"
    legacy_vite = (
        rel_dir == "."
        and flavor == "vue"
        and "workspaces" not in pkg
        and raw_script.strip() == "vite build"
        and lock_kind == "npm"
    )
    labels = {
        "vue": "Vue 前端项目",
        "react": "React 前端项目",
        "svelte": "Svelte 前端项目",
        "astro": "Astro 静态站点",
        "vitepress": "VitePress 文档站",
        "nuxt": "Nuxt 静态站点",
        "nextjs": "Next.js 静态导出站",
        "uni-app": "uni-app H5 网页",
        "vite": "Vite / Web 前端项目",
        "web": "Web 前端项目",
    }
    return {
        "mode": "node",
        "dir": rel_dir,
        "script": script_name,
        "dist": dist_dir,
        "spa": spa,
        "stack": flavor,
        "lock": lock_kind,
        "node_lock_supported": lock_kind == "npm",
        "legacy_vite": legacy_vite,
        "label": labels.get(flavor, "Web 前端项目"),
    }


def detect_recipe(repo_root: Path) -> dict | None:
    """Read-only, subprocess-free detection of a Web static preview recipe."""
    from .. import preview

    try:
        root = repo_root.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not root.is_dir() or preview.is_bugpilot_source(root):
        return None

    is_flutter_root = False
    root_pubspec = _read_small_text(root / "pubspec.yaml", root)
    if root_pubspec and re.search(
        r"^\s+sdk:\s*flutter\s*(?:#.*)?$", root_pubspec, re.MULTILINE
    ):
        is_flutter_root = True

    candidates: list[Path] = [root]
    for name in _FRONTEND_SUBDIRS:
        if is_flutter_root and name == "web":
            continue
        sub = root / name
        try:
            if (
                sub.is_dir()
                and not sub.is_symlink()
                and sub.resolve(strict=True).is_relative_to(root)
            ):
                candidates.append(sub)
        except (OSError, RuntimeError):
            continue

    # Pass 1: prefer Node frontend project with build script.
    for folder in candidates:
        recipe = _detect_node_recipe(folder, root)
        if recipe is not None:
            return recipe

    # Pass 2: zero-framework static HTML site (with build.sh or direct hosting).
    for folder in candidates:
        if _safe_file(folder / "package.json", root) is not None:
            continue
        if _safe_file(folder / "index.html", root) is None:
            continue
        rel_dir = folder.relative_to(root).as_posix()
        build_sh = _read_small_text(folder / "build.sh", root)
        if build_sh is not None:
            dist_dir = _parse_build_sh_dist(build_sh)
            return {
                "mode": "script",
                "dir": rel_dir,
                "script": "build.sh",
                "dist": dist_dir,
                "spa": False,
                "stack": "static-html",
                "lock": "none",
                "legacy_vite": False,
                "label": "纯静态站点（build.sh 打包）",
            }
        return {
            "mode": "direct",
            "dir": rel_dir,
            "script": "",
            "dist": ".",
            "spa": False,
            "stack": "static-html",
            "lock": "none",
            "legacy_vite": False,
            "label": "纯静态 HTML（免构建直出）",
        }
    return None


# ---- 配置 --------------------------------------------------------------------------------------------


def _key(pid: str) -> str:
    return f"{SETTING_PREFIX}{pid}"


def _read(conn, pid: str) -> dict | None:
    """The managed setting, or None when absent or malformed (never raises on bad JSON)."""
    raw = db.setting(conn, _key(pid))
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(value, dict):
        return None
    repo = value.get("repo")
    enabled_val = value.get("enabled")
    updated_at = value.get("updated_at", "")
    if (
        not isinstance(repo, str)
        or not repo
        or "\x00" in repo
        or not isinstance(enabled_val, bool)
        or not isinstance(updated_at, str)
    ):
        return None
    try:
        path = Path(repo)
    except (ValueError, OSError):
        return None
    if not path.is_absolute():
        return None

    # Detect legacy minimal config ({repo, enabled, updated_at}) and preserve exact old defaults.
    is_legacy = "mode" not in value
    mode = value.get("mode", "node")
    if mode not in MODES:
        return None
    dir_raw = value.get("dir", ".")
    dist_raw = value.get("dist", "." if mode == "direct" else "dist")
    script_raw = value.get("script", "" if mode == "direct" else "build")
    install_network = value.get("install_network", "none" if is_legacy else "https")
    build_network = value.get("build_network", "none")
    access = value.get("access", "loopback")
    spa = value.get("spa", True if mode == "node" else False)
    csp_mode = value.get("csp_mode", "strict" if is_legacy else "standard")
    auto_preview = value.get("auto_preview", False)
    node_ver = value.get("node", "")
    restore = value.get("restore", [])
    watch = value.get("watch", [])

    if (
        install_network not in NETWORK_MODES
        or build_network not in NETWORK_MODES
        or access not in ACCESS_MODES
        or csp_mode not in CSP_MODES
        or not isinstance(spa, bool)
        or not isinstance(auto_preview, bool)
        or not isinstance(node_ver, str)
        or not isinstance(restore, list)
        or not isinstance(watch, list)
    ):
        return None
    try:
        rel_dir = _safe_rel(dir_raw, "工程子目录", allow_dot=True)
        rel_dist = _safe_rel(dist_raw, "产物目录", allow_dot=(mode == "direct"))
        if mode == "direct":
            script = ""
        elif mode == "script":
            script = _safe_rel(script_raw, "构建脚本")
        else:
            if not isinstance(script_raw, str) or not _NPM_SCRIPT.fullmatch(
                script_raw.strip()
            ):
                return None
            script = script_raw.strip()
        restore_clean = shared.relative_paths(
            [str(item) for item in restore], "挂回路径"
        )
        watch_clean = shared.relative_paths([str(item) for item in watch], "监听路径")
    except PreviewError:
        return None

    return {
        "repo": repo,
        "enabled": enabled_val,
        "auto_preview": auto_preview,
        "mode": mode,
        "dir": rel_dir,
        "script": script,
        "dist": rel_dist,
        "install_network": install_network,
        "build_network": build_network,
        "access": access,
        "spa": spa,
        "csp_mode": csp_mode,
        "node": node_ver.strip(),
        "restore": restore_clean,
        "watch": watch_clean,
        "legacy": is_legacy,
        "updated_at": updated_at,
    }


def config(conn, pid: str) -> dict | None:
    """Public read-only accessor for the normalized static preview config."""
    return _read(conn, pid)


def _project(conn, pid: str) -> tuple[dict, list]:
    row = conn.execute(
        "SELECT id, name, repos FROM projects WHERE id=?", (pid,)
    ).fetchone()
    if row is None:
        raise PreviewError("项目不存在")
    try:
        repos = json.loads(row["repos"])
    except (ValueError, TypeError) as exc:
        raise PreviewError("项目仓库登记无法解析") from exc
    if not isinstance(repos, list):
        raise PreviewError("项目仓库登记无法解析")
    return dict(row), repos


def _single_repo(repos: list) -> tuple[dict, str]:
    if len(repos) != 1 or not isinstance(repos[0], dict):
        raise PreviewError("静态预览仅支持单仓库项目")
    item = repos[0]
    raw = item.get("path")
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise PreviewError("项目仓库路径无效")
    try:
        path = Path(raw).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise PreviewError("项目仓库路径无效") from exc
    return item, str(path)


def _compatible(conn, pid: str, repo: str) -> None:
    """Refuse BugPilot itself and repositories outside the managed root."""
    from .. import preview

    if preview.is_bugpilot_source(Path(repo)):
        raise PreviewError("BugPilot 自身使用 Web 预览，不登记静态预览")
    if Path(repo).is_relative_to(shared.previews_root()):
        raise PreviewError("业务仓库不能位于预览受管目录内")


def _refuse_active(conn, action: str) -> None:
    row = conn.execute(
        "SELECT id FROM runs WHERE stage='preview' AND result IN ('starting','ready') "
        "ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is not None:
        raise PreviewError(
            f"存在未结束的 Web 预览（运行 {row['id']}），请先停止后再{action}"
        )


def _refuse_copy() -> None:
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        raise PreviewError("隔离预览副本内不能修改静态预览登记")


def enabled(conn, pid: str) -> bool:
    """Whether the project currently has static preview registered and enabled."""
    cfg = _read(conn, pid)
    return bool(cfg and cfg["enabled"])


def eligible(conn, pid: str, repos: list) -> bool:
    """Whether the project has a managed, enabled, still-matching single static recipe."""
    if os.getenv("BUGPILOT_PREVIEW_ID"):
        return False
    try:
        cfg = _read(conn, pid)
        if cfg is None or not cfg["enabled"]:
            return False
        if not isinstance(repos, list) or len(repos) != 1:
            return False
        item = repos[0]
        if not isinstance(item, dict):
            return False
        raw = item.get("path")
        if not isinstance(raw, str) or not raw or "\x00" in raw:
            return False
        if str(Path(raw).resolve()) != cfg["repo"]:
            return False
        from .. import preview

        if preview.is_bugpilot_source(Path(cfg["repo"])):
            return False
        return True
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return False


def _reasons(conn, pid: str, repos: list, cfg: dict | None) -> list[str]:
    reasons: list[str] = []
    if len(repos) != 1 or not isinstance(repos[0], dict):
        if repos:
            reasons.append("静态预览仅支持单仓库项目")
        return reasons
    if cfg is None:
        return reasons
    if not cfg["enabled"]:
        reasons.append("静态预览未启用")
        return reasons
    try:
        item_repo = _single_repo(repos)[1]
        if item_repo != cfg["repo"]:
            reasons.append("项目仓库路径已变化，请重新运行 static-preview set")
        else:
            _compatible(conn, pid, cfg["repo"])
    except PreviewError as exc:
        reasons.append(str(exc))
    return reasons


def _info(conn, pid: str, repos: list, cfg: dict | None) -> dict:
    configured = cfg is not None
    is_enabled = bool(cfg and cfg["enabled"])
    repo = cfg["repo"] if cfg else ""
    name = ""
    if len(repos) == 1 and isinstance(repos[0], dict):
        name = str(repos[0].get("name", ""))
    reasons = _reasons(conn, pid, repos, cfg)
    return {
        "ok": True,
        "kind": KIND,
        "project_id": pid,
        "configured": configured,
        "enabled": is_enabled,
        "auto_preview": bool(cfg["auto_preview"]) if cfg else False,
        "mode": cfg["mode"] if cfg else "",
        "dir": cfg["dir"] if cfg else ".",
        "script": cfg["script"] if cfg else "",
        "dist": cfg["dist"] if cfg else "",
        "install_network": cfg["install_network"] if cfg else "",
        "build_network": cfg["build_network"] if cfg else "",
        "access": cfg["access"] if cfg else "loopback",
        "spa": bool(cfg["spa"]) if cfg else True,
        "csp_mode": cfg["csp_mode"] if cfg else "strict",
        "node": cfg["node"] if cfg else "",
        "restore": list(cfg["restore"]) if cfg else [],
        "watch": list(cfg["watch"]) if cfg else [],
        "repo": repo,
        "path": repo,
        "repo_name": name,
        "updated_at": cfg["updated_at"] if cfg else "",
        "eligible": eligible(conn, pid, repos),
        "reasons": reasons,
    }


def project_info(conn, row, repos: list) -> StaticPreviewProject:
    """Admin-facing static preview config summary; members get None from db.project()."""
    pid = row["id"]
    single = len(repos) == 1
    cfg = _read(conn, pid)
    repo_dicts = [
        r.model_dump() if hasattr(r, "model_dump") else dict(r) for r in repos
    ]
    if cfg is None:
        return StaticPreviewProject(single_repo=single)
    return StaticPreviewProject(
        configured=True,
        enabled=cfg["enabled"],
        auto_preview=cfg["auto_preview"],
        mode=cfg["mode"],
        dir=cfg["dir"],
        script=cfg["script"],
        dist=cfg["dist"],
        access=cfg["access"],
        spa=cfg["spa"],
        install_network=cfg["install_network"],
        build_network=cfg["build_network"],
        watch=list(cfg["watch"]),
        single_repo=single,
        reasons=_reasons(conn, pid, repo_dicts, cfg),
    )


def _save_cfg(conn, pid: str, value: dict) -> dict:
    stored = {k: v for k, v in value.items() if k != "legacy"}
    stored["updated_at"] = db.now()
    db.save_setting(conn, _key(pid), json.dumps(stored, ensure_ascii=False))
    return _read(conn, pid) or value


def set_enabled(conn, pid: str, value: bool, actor: str = "") -> None:
    """Toggle enabled state from web settings inside an existing write transaction."""
    _refuse_copy()
    cfg = _read(conn, pid)
    if cfg is None:
        raise PreviewError("尚未登记静态预览，请先运行 bugpilot static-preview set")
    _, repos = _project(conn, pid)
    if value:
        _, repo = _single_repo(repos)
        if repo != cfg["repo"]:
            raise PreviewError(
                "项目仓库路径已变化，请重新运行 bugpilot static-preview set"
            )
        _compatible(conn, pid, repo)
    cfg = {**cfg, "enabled": bool(value)}
    if not value:
        cfg["auto_preview"] = False
    _save_cfg(conn, pid, cfg)


def set_auto_preview(conn, pid: str, value: bool, actor: str = "") -> None:
    """Toggle auto_preview state from web settings inside an existing write transaction."""
    _refuse_copy()
    cfg = _read(conn, pid)
    if cfg is None:
        raise PreviewError("尚未登记静态预览，请先运行 bugpilot static-preview set")
    if value and not cfg["enabled"]:
        raise PreviewError("请先启用静态预览，再开启修复后自动构建预览")
    cfg = {**cfg, "auto_preview": bool(value)}
    _save_cfg(conn, pid, cfg)


def should_auto_preview(conn, pid: str, repos: list, fix: str) -> tuple[bool, str]:
    """Check whether a repair commit should automatically start a static preview."""
    if not eligible(conn, pid, repos):
        return False, ""
    cfg = _read(conn, pid)
    if cfg is None or not cfg["auto_preview"]:
        return False, ""
    watch = cfg.get("watch") or []
    if not watch:
        return True, ""
    repo_root = Path(repos[0]["path"]).resolve()
    changed = shared.changed_files(repo_root, fix)
    if changed is None:
        return True, ""
    if shared.matches_watch(changed, watch):
        return True, ""
    return False, f"本次修复未改动监听路径（{', '.join(watch)}），已跳过自动静态预览"


def configure(
    action: str,
    pid: str,
    *,
    mode: str | None = None,
    project_dir: str | None = None,
    script: str | None = None,
    dist: str | None = None,
    install_network: str | None = None,
    build_network: str | None = None,
    access: str | None = None,
    spa: bool | None = None,
    csp_mode: str | None = None,
    node: str | None = None,
    restore: list[str] | None = None,
    watch: list[str] | None = None,
    enable: bool | None = None,
    auto_preview: bool | None = None,
) -> dict:
    """CLI actions `set|show|enable|disable|remove` for a project's static recipe."""
    if action not in {"set", "show", "enable", "disable", "remove"}:
        raise PreviewError("不支持的静态预览操作")
    _refuse_copy()
    if action == "show":
        with db.connect() as conn:
            _, repos = _project(conn, pid)
            return _info(conn, pid, repos, _read(conn, pid))
    labels = {
        "set": "修改静态预览登记",
        "enable": "启用静态预览",
        "disable": "停用静态预览",
        "remove": "删除静态预览登记",
    }
    with db.connect(write=True) as conn:
        _, repos = _project(conn, pid)
        _refuse_active(conn, labels[action])
        cfg = _read(conn, pid)
        if action == "set":
            _, repo = _single_repo(repos)
            _compatible(conn, pid, repo)
            repo_path = Path(repo)
            explicit_options = any(
                v is not None
                for v in (
                    mode,
                    project_dir,
                    script,
                    dist,
                    install_network,
                    build_network,
                    access,
                    spa,
                    csp_mode,
                    node,
                    restore,
                    watch,
                    auto_preview,
                )
            )
            detected = detect_recipe(repo_path)
            # Keep bare `static-preview set` on legacy Vue/Vite repos 100% compatible.
            if not explicit_options and (
                detected is None or detected.get("legacy_vite")
            ):
                value = {
                    "repo": repo,
                    "enabled": bool(enable) if enable is not None else False,
                    "updated_at": db.now(),
                }
                db.save_setting(conn, _key(pid), json.dumps(value, ensure_ascii=False))
                return _info(conn, pid, repos, _read(conn, pid))

            chosen_mode = mode or (detected["mode"] if detected else "node")
            if chosen_mode not in MODES:
                raise PreviewError("构建模式只支持 direct、script 或 node")
            chosen_dir = _safe_rel(
                project_dir
                if project_dir is not None
                else (detected["dir"] if detected else "."),
                "工程子目录",
                allow_dot=True,
            )
            if chosen_mode == "direct":
                chosen_script = ""
                chosen_dist = _safe_rel(
                    dist
                    if dist is not None
                    else (
                        detected["dist"]
                        if detected and detected["mode"] == "direct"
                        else "."
                    ),
                    "产物目录",
                    allow_dot=True,
                )
            elif chosen_mode == "script":
                raw_script = (
                    script
                    if script is not None
                    else (
                        detected["script"]
                        if detected and detected["mode"] == "script"
                        else "build.sh"
                    )
                )
                chosen_script = _safe_rel(raw_script, "构建脚本")
                chosen_dist = _safe_rel(
                    dist
                    if dist is not None
                    else (
                        detected["dist"]
                        if detected and detected["mode"] == "script"
                        else "dist"
                    ),
                    "产物目录",
                    allow_dot=False,
                )
            else:
                raw_script = (
                    script
                    if script is not None
                    else (
                        detected["script"]
                        if detected and detected["mode"] == "node"
                        else "build"
                    )
                )
                if not isinstance(raw_script, str) or not _NPM_SCRIPT.fullmatch(
                    raw_script.strip()
                ):
                    raise PreviewError(
                        "npm 构建脚本名格式无效（仅允许字母、数字及 :._-）"
                    )
                chosen_script = raw_script.strip()
                chosen_dist = _safe_rel(
                    dist
                    if dist is not None
                    else (
                        detected["dist"]
                        if detected and detected["mode"] == "node"
                        else "dist"
                    ),
                    "产物目录",
                    allow_dot=False,
                )

            chosen_install_net = install_network or "https"
            if chosen_install_net not in NETWORK_MODES:
                raise PreviewError("依赖安装网络策略只支持 none 或 https")
            chosen_build_net = build_network or "none"
            if chosen_build_net not in NETWORK_MODES:
                raise PreviewError("编译网络策略只支持 none 或 https")
            chosen_access = access or "loopback"
            if chosen_access not in ACCESS_MODES:
                raise PreviewError("访问范围只支持 loopback 或 lan")
            chosen_spa = (
                bool(spa)
                if spa is not None
                else (
                    bool(detected["spa"])
                    if detected and detected["mode"] == chosen_mode
                    else chosen_mode == "node"
                )
            )
            chosen_csp = csp_mode or (
                "standard"
                if chosen_access == "lan" or chosen_mode != "node"
                else "standard"
            )
            if chosen_csp not in CSP_MODES:
                raise PreviewError("CSP 模式只支持 standard 或 strict")
            chosen_node = (node or "").strip()
            if chosen_node and not _NODE_PIN.fullmatch(chosen_node):
                raise PreviewError("Node.js 版本格式无效（需为 X.Y.Z，例如 24.20.0）")
            chosen_restore = shared.relative_paths(restore or [], "挂回路径")
            if chosen_restore:
                shared.check_restorable(repo_path, chosen_restore)
            chosen_watch = shared.relative_paths(watch or [], "监听路径")

            # Sanity-check target directory / script existence in the working tree.
            work_dir = repo_path if chosen_dir == "." else repo_path / chosen_dir
            if not work_dir.is_dir() or work_dir.is_symlink():
                raise PreviewError(f"工程目录不存在或不是普通目录：{chosen_dir}")
            if (
                chosen_mode == "script"
                and _safe_file(work_dir / chosen_script, repo_path) is None
            ):
                raise PreviewError(f"构建脚本不存在或不是普通文件：{chosen_script}")
            if chosen_mode == "direct":
                direct_root = work_dir if chosen_dist == "." else work_dir / chosen_dist
                if _safe_file(direct_root / "index.html", repo_path) is None:
                    raise PreviewError(f"静态目录缺少 index.html：{chosen_dist}")
            if (
                chosen_mode == "node"
                and _safe_file(work_dir / "package.json", repo_path) is None
            ):
                raise PreviewError(f"工程目录缺少 package.json：{chosen_dir}")

            is_enabled = bool(enable) if enable is not None else False
            is_auto = bool(auto_preview) if auto_preview is not None else False
            if is_auto and not is_enabled:
                is_enabled = True

            saved = _save_cfg(
                conn,
                pid,
                {
                    "repo": repo,
                    "enabled": is_enabled,
                    "auto_preview": is_auto,
                    "mode": chosen_mode,
                    "dir": chosen_dir,
                    "script": chosen_script,
                    "dist": chosen_dist,
                    "install_network": chosen_install_net,
                    "build_network": chosen_build_net,
                    "access": chosen_access,
                    "spa": chosen_spa,
                    "csp_mode": chosen_csp,
                    "node": chosen_node,
                    "restore": chosen_restore,
                    "watch": chosen_watch,
                },
            )
            return _info(conn, pid, repos, saved)

        if action == "remove":
            conn.execute("DELETE FROM settings WHERE key=?", (_key(pid),))
            return _info(conn, pid, repos, None)
        if cfg is None:
            raise PreviewError("尚未登记静态预览，请先运行 bugpilot static-preview set")
        if action == "enable":
            _, repo = _single_repo(repos)
            if repo != cfg["repo"]:
                raise PreviewError(
                    "项目仓库路径已变化，请重新运行 bugpilot static-preview set"
                )
            _compatible(conn, pid, repo)
        updated = {**cfg, "enabled": action == "enable"}
        if action == "disable":
            updated["auto_preview"] = False
        if cfg.get("legacy"):
            raw_val = {
                "repo": updated["repo"],
                "enabled": updated["enabled"],
                "updated_at": db.now(),
            }
            db.save_setting(conn, _key(pid), json.dumps(raw_val, ensure_ascii=False))
            return _info(conn, pid, repos, _read(conn, pid))
        saved = _save_cfg(conn, pid, updated)
        return _info(conn, pid, repos, saved)


# ---- 构建校验 ----------------------------------------------------------------------------------------


def _supported(version: tuple[int, int, int]) -> bool:
    return NODE_MIN <= version < NODE_MAX


def _parse_version(raw: str) -> tuple[int, int, int] | None:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", raw.strip())
    return tuple(int(part) for part in match.groups()) if match else None


def _declaration_tests(source: Path) -> list:
    from . import wechat

    blocks: list[str] = []
    plan = SimpleNamespace(block=blocks.append)
    pins = []
    for name in (".node-version", ".nvmrc", ".n-node-version"):
        text = wechat._text(source / name)
        if text is not None:
            pins.append((name, text.strip().removeprefix("v")))
    tests = detect._pins(plan, pins)
    package = wechat._json(source / "package.json")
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
        raise PreviewError(
            "静态预览要求仓库明确声明 Node.js 版本（首版仅支持 24.20.0 至 <25）"
        )
    return tests


def _resolve_node(source: Path) -> tuple[Path, Path, str]:
    """Legacy strict Node resolver: explicit repo declaration with 24.20.0 <= v < 25."""
    from . import wechat

    try:
        node, npm, version, origin = wechat.resolve_node(source, "")
    except PreviewError as exc:
        if "未声明 Node.js 版本" in str(exc):
            raise PreviewError(
                "静态预览要求仓库明确声明 Node.js 版本（首版仅支持 24.20.0 至 <25）"
            ) from exc
        raise
    if origin != "repo":
        raise PreviewError("静态预览只接受仓库明确声明的 Node.js 版本")
    parsed = _parse_version(version)
    if parsed is not None and _supported(parsed):
        return node, npm, version
    tests = _declaration_tests(source)
    for candidate, path, _ in sorted(
        wechat._scoped_nodes(), key=lambda item: item[0], reverse=True
    ):
        if _supported(candidate) and all(test(candidate) for test in tests):
            return path, wechat._npm(path), ".".join(map(str, candidate))
    raise PreviewError(
        "没有符合仓库声明且满足 24.20.0 <= Node.js < 25 的已安装版本；不会自动安装运行时"
    )


def _resolve_node_flexible(
    source: Path, project_dir: str, fallback: str = ""
) -> tuple[Path, Path, str]:
    """Resolve trusted Node.js for modern static recipes: repo pin/range -> fallback -> newest installed."""
    from . import wechat

    try:
        node, npm, version, _ = wechat.resolve_node(
            source, fallback, "" if project_dir == "." else project_dir
        )
        return node, npm, version
    except PreviewError as exc:
        if "未声明 Node.js 版本" not in str(exc):
            raise
    candidates = sorted(wechat._scoped_nodes(), key=lambda item: item[0], reverse=True)
    if not candidates:
        raise PreviewError(
            "本机未找到受信任的 Node.js 安装（支持 n、nvm、fnm、Volta、mise、asdf 或 Homebrew）"
        )
    version, node, _ = candidates[0]
    return node, wechat._npm(node), ".".join(map(str, version))


def _preflight(source: Path) -> str:
    """Validate the snapshot as a legacy root npm/Vite project; returns locked Vite version."""
    from . import wechat

    try:
        info = source.lstat()
    except OSError as exc:
        raise PreviewError("源码快照目录不存在") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise PreviewError("源码快照目录无效")
    for name in ("node_modules", "dist"):
        if os.path.lexists(source / name):
            raise PreviewError(f"源码快照不能自带 {name}")
    for name in _ENV_FILES:
        if os.path.lexists(source / name):
            raise PreviewError(f"不接受仓库生产环境配置 {name}")
    wechat._manifest(source, "build")
    package = wechat._json(source / "package.json")
    if "workspaces" in package:
        raise PreviewError("不支持多包工作区")
    scripts = package.get("scripts")
    script = scripts.get("build") if isinstance(scripts, dict) else None
    if not isinstance(script, str) or script.strip() != "vite build":
        raise PreviewError("根 package.json 的 build 脚本必须恰为 vite build")
    lock = wechat._json(source / "package-lock.json")
    level = lock.get("lockfileVersion")
    if isinstance(level, bool) or level != 3:
        raise PreviewError("只支持 lockfileVersion 3 的 package-lock.json")
    packages = lock.get("packages")
    if not isinstance(packages, dict):
        raise PreviewError("只支持 lockfileVersion 3 的 package-lock.json")
    root = packages.get("")
    if isinstance(root, dict) and "workspaces" in root:
        raise PreviewError("不支持多包工作区")
    vite = packages.get("node_modules/vite")
    if (
        not isinstance(vite, dict)
        or not isinstance(vite.get("version"), str)
        or not vite["version"].strip()
    ):
        raise PreviewError("锁文件缺少固定的 Vite 依赖")
    return vite["version"].strip()


def _vite_entry(source: Path, version: str) -> Path:
    """The installed, locked Vite entry as a plain file under node_modules/vite."""
    current = source
    for name in ("node_modules", "vite", "bin"):
        current = current / name
        try:
            info = current.lstat()
        except OSError as exc:
            raise PreviewError(
                "未找到本地锁定的 Vite（node_modules/vite/bin/vite.js）"
            ) from exc
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise PreviewError("本地 Vite 目录异常或不是普通目录")
    package_path = source / "node_modules/vite/package.json"
    try:
        package = json.loads(shared.read_regular(package_path, 2 * 1024 * 1024))
    except (OSError, ValueError) as exc:
        raise PreviewError("本地 Vite package.json 缺失或异常") from exc
    if (
        not isinstance(package, dict)
        or package.get("name") != "vite"
        or package.get("version") != version
    ):
        raise PreviewError("本地 Vite 版本与锁文件不一致")
    entry = current / "vite.js"
    try:
        shared.read_regular(entry, 16 * 1024 * 1024)
    except OSError as exc:
        raise PreviewError("本地 Vite 入口缺失或不是普通文件") from exc
    return entry


def _is_node_control_file(rel: str) -> bool:
    name = PurePosixPath(rel).name
    low = name.lower()
    if low in {
        "package.json",
        "package-lock.json",
        "npm-shrinkwrap.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "bun.lock",
        "bun.lockb",
        ".npmrc",
        ".yarnrc",
        ".yarnrc.yml",
        ".pnpmfile.cjs",
        "pnpm-workspace.yaml",
        ".node-version",
        ".nvmrc",
        ".n-node-version",
    }:
        return True
    return any(low.startswith(prefix) for prefix in _BUILD_CONFIG_PATTERNS)


def _check_fix_control(repo_source: Path | None, fix: str, cfg: dict) -> None:
    """Refuse building if the repair commit modified build scripts or dependency control files."""
    if not repo_source or not fix:
        return
    changed = shared.changed_files(repo_source, fix)
    if not changed:
        return
    mode = cfg["mode"]
    if mode == "direct":
        return
    rel_dir = cfg["dir"]
    if mode == "script":
        script_rel = cfg["script"] if rel_dir == "." else f"{rel_dir}/{cfg['script']}"
        if script_rel in changed:
            raise PreviewError(
                f"修复提交改动了构建脚本 {script_rel}，出于隔离安全不自动构建"
            )
        return
    if mode == "node":
        for path in changed:
            if not _is_node_control_file(path):
                continue
            if PurePosixPath(path).name.lower() == "package.json":
                if shared.is_version_only_manifest_commit(repo_source, fix, path):
                    continue
            raise PreviewError(
                f"修复提交改动了构建或依赖控制面文件 {path}，出于隔离安全不自动构建"
            )


def _node_control_hashes(source: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for root_dir, dirs, files in os.walk(source):
        dirs[:] = sorted(d for d in dirs if d not in {"node_modules", ".git"})
        rel_dir = Path(root_dir).relative_to(source)
        for fname in sorted(files):
            rel = (rel_dir / fname).as_posix()
            if rel.startswith("./"):
                rel = rel[2:]
            if _is_node_control_file(rel):
                path = Path(root_dir) / fname
                if path.is_file() and not path.is_symlink():
                    hashes[rel] = shared.digest(path.read_bytes())
    return hashes


# ---- 缓存与沙箱 --------------------------------------------------------------------------------------


def _host_cache() -> Path:
    cache = isolation.cache_home() / "npm" / "_cacache"
    try:
        info = cache.lstat()
    except OSError as exc:
        raise PreviewError(
            "缺少已有的 npm 安装缓存 _cacache；静态预览不会联网下载依赖"
        ) from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise PreviewError("npm 安装缓存不是当前用户的普通目录")
    return cache


def _copy_cache(origin: Path, target: Path) -> None:
    """Copy the host cache into a private session copy without following links."""
    seen: set[str] = set()
    count = total = 0
    top = os.open(origin, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)

    def walk(folder: int, relative: tuple[str, ...]) -> None:
        nonlocal count, total
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                key = shared.fold("/".join((*relative, name)))
                if key in seen:
                    raise PreviewError("安装缓存在 macOS 上有文件名冲突")
                seen.add(key)
                info = entry.stat(follow_symlinks=False)
                out = target.joinpath(*relative, name)
                if stat.S_ISDIR(info.st_mode):
                    shared.private_dir(out)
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
                    raise PreviewError("安装缓存包含符号链接、硬链接或异常文件")
                if info.st_size > _CACHE_FILE:
                    raise PreviewError("安装缓存单个文件超过上限")
                count += 1
                total += info.st_size
                if count > _CACHE_FILES or total > _CACHE_TOTAL:
                    raise PreviewError("安装缓存文件数量或总大小超过上限")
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
                        raise PreviewError("安装缓存在复制时发生变化")
                    remaining = opened.st_size
                    with out.open("xb") as dest:
                        while remaining and (
                            chunk := handle.read(min(remaining, 1024 * 1024))
                        ):
                            dest.write(chunk)
                            remaining -= len(chunk)
                    if remaining or handle.read(1):
                        raise PreviewError("安装缓存在复制时发生变化")
                out.chmod(0o600)

    try:
        shared.private_dir(target)
        walk(top, ())
    finally:
        os.close(top)


def _copy_direct_tree(origin: Path, dest: Path, *, root_mode: bool) -> None:
    """Safely copy static source files into staging without following links."""
    seen: set[str] = set()
    count = total = 0
    max_file = 32 * 1024 * 1024
    max_total = 256 * 1024 * 1024
    max_files = 10_000
    top = os.open(origin, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)

    def walk(folder: int, relative: tuple[str, ...]) -> None:
        nonlocal count, total
        with os.scandir(folder) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith("."):
                    continue
                if root_mode and not relative and name in _DIRECT_SKIP_TOP:
                    continue
                key = shared.fold("/".join((*relative, name)))
                if key in seen:
                    raise PreviewError("静态站点在 macOS 上有文件名冲突")
                seen.add(key)
                info = entry.stat(follow_symlinks=False)
                target = dest.joinpath(*relative, name)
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
                    raise PreviewError(f"静态站点包含符号链接或异常文件：{name}")
                if info.st_size > max_file:
                    raise PreviewError(f"静态文件超过 32 MiB 上限：{name}")
                count += 1
                total += info.st_size
                if count > max_files or total > max_total:
                    raise PreviewError("静态站点文件数量或总大小超过上限")
                fd = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder
                )
                with open(fd, "rb") as handle, target.open("xb") as out:
                    shutil.copyfileobj(handle, out, 1024 * 1024)
                target.chmod(0o600)

    try:
        shared.private_dir(dest)
        walk(top, ())
    finally:
        os.close(top)


def _remove_tree(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        shutil.rmtree(path, ignore_errors=True)


def _check_target(dist: Path, source: Path, session: Path) -> None:
    try:
        target = dist.resolve()
        for base in (source, session):
            if target.is_relative_to(base.resolve()):
                raise PreviewError("产物目录不能位于快照或会话目录内")
    except (OSError, RuntimeError) as exc:
        raise PreviewError("产物目录无效") from exc
    if os.path.lexists(dist):
        info = dist.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or dist.is_symlink()
        ):
            raise PreviewError("产物目录已存在且不是空目录")
        try:
            next(dist.iterdir())
        except StopIteration:
            return
        except OSError as exc:
            raise PreviewError("产物目录无法检查") from exc
        raise PreviewError("产物目录已存在且不是空目录")


def _require_index(staging: Path) -> None:
    index = staging / "index.html"
    try:
        info = index.lstat()
    except OSError as exc:
        raise PreviewError("构建产物缺少 index.html") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
    ):
        raise PreviewError("构建产物的 index.html 不是普通文件")


def _run_step(
    run_log: shared.RunLog,
    name: str,
    argv: list,
    cwd: Path,
    env: dict,
    profile: str,
    timeout: float,
    *,
    cancel: Callable[[], bool],
    on_start: Callable[[int], None],
) -> None:
    if cancel():
        raise Cancelled("已取消")
    run_log.write(f"\n== {name} ==\n".encode())
    leader = 0

    def started(pid: int) -> None:
        nonlocal leader
        leader = pid
        on_start(pid)

    try:
        code, leader = shared.run_logged(
            argv,
            cwd=cwd,
            env=env,
            profile=profile,
            log=run_log,
            timeout=timeout,
            cancel=cancel,
            on_start=started,
        )
    except Cancelled as exc:
        if leader:
            shared.end_processes(shared.session_members(leader), grace=3)
        raise Cancelled(f"{name}{exc}") from None
    except BaseException:
        if leader:
            shared.end_processes(shared.session_members(leader), grace=3)
        raise
    if shared.end_processes(shared.session_members(leader), grace=3):
        raise PreviewError("构建残留进程未退出")
    if code:
        raise PreviewError(f"{name}失败（exit {code}）")


_DEFAULT_RUN_STEP = _run_step


# ---- 构建 --------------------------------------------------------------------------------------------


def _build_legacy_vite(
    source: Path,
    dist: Path,
    session: Path,
    log: Path,
    repos: list[str],
    *,
    cancel: Callable[[], bool],
    on_start: Callable[[int], None],
) -> None:
    """Original strict offline root Vite build."""
    from . import wechat

    staging: Path | None = None
    try:
        if cancel():
            raise Cancelled("已取消")
        vite_version = _preflight(source)
        node, npm, version = _resolve_node(source)
        _check_target(dist, source, session)
        host_cache = _host_cache()
        shared.private_dir(session)
        home, tmp, cache = session / "home", session / "tmp", session / "cache"
        for folder in (home, tmp, cache):
            shared.private_dir(folder)
        wechat._empty_npm_config(home)
        _copy_cache(host_cache, cache / "_cacache")
        runtime = node.resolve().parent.parent
        deny = shared.default_deny(repos)
        before = wechat._control_hashes(source)
        with shared.RunLog(log) as run_log:
            run_log.write(
                f"== 静态预览构建 · Node.js {version} · Vite {vite_version} ==\n".encode()
            )
            _run_step(
                run_log,
                "依赖安装",
                [node, npm, "ci", "--offline", "--ignore-scripts"],
                source,
                wechat._env(node, home, tmp, cache),
                shared.sandbox_profile(
                    deny=deny,
                    read=[source, home, tmp, runtime, cache],
                    write=[source, home, tmp, cache],
                    network="none",
                ),
                INSTALL_SECONDS,
                cancel=cancel,
                on_start=on_start,
            )
            if wechat._control_hashes(source) != before:
                raise PreviewError(
                    "安装阶段改写了 package.json、锁文件或构建配置，已停止"
                )
            for name in (*_ENV_FILES, "dist"):
                if os.path.lexists(source / name):
                    raise PreviewError(f"安装阶段产生了不允许的 {name}")
            vite = _vite_entry(source, vite_version)
            if cancel():
                raise Cancelled("已取消")
            _run_step(
                run_log,
                "断网编译",
                [node, str(vite), "build"],
                source,
                {
                    **wechat._env(node, home, tmp, tmp / "npm-cache"),
                    "npm_config_registry": "https://registry.invalid",
                },
                shared.sandbox_profile(
                    deny=deny,
                    read=[source, home, tmp, runtime],
                    write=[source, home, tmp],
                    network="none",
                ),
                BUILD_SECONDS,
                cancel=cancel,
                on_start=on_start,
            )
            if cancel():
                raise Cancelled("已取消")
            shared.private_dir(dist.parent)
            staging = dist.parent / f".{dist.name}.{secrets.token_hex(6)}.tmp"
            wechat._copy_tree(source / "dist", staging)
            _require_index(staging)
            if os.path.lexists(dist):
                os.rmdir(dist)
            os.replace(staging, dist)
            staging = None
    finally:
        if staging is not None:
            _remove_tree(staging)


def _resolve_work_dir(source: Path, rel_dir: str) -> Path:
    if rel_dir == ".":
        return source
    target = source.joinpath(*PurePosixPath(rel_dir).parts)
    try:
        info = target.lstat()
    except OSError as exc:
        raise PreviewError(f"快照中缺少工程目录：{rel_dir}") from exc
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise PreviewError(f"工程目录无效：{rel_dir}")
    if not target.resolve().is_relative_to(source.resolve()):
        raise PreviewError(f"工程目录越界：{rel_dir}")
    return target


def build(
    source: Path,
    dist: Path,
    session: Path,
    log: Path,
    repos: list[str],
    *,
    cancel: Callable[[], bool],
    on_start: Callable[[int], None],
    config: dict | None = None,
    pid: str = "",
    repo_source: Path | None = None,
    fix: str = "",
    git_home: Path | None = None,
) -> None:
    """Build one extracted snapshot according to the registered static recipe and leave
    only the checked ``dist`` behind."""
    from . import wechat

    staging: Path | None = None
    try:
        if cancel():
            raise Cancelled("已取消")
        if config is None or config.get("legacy"):
            _build_legacy_vite(
                source, dist, session, log, repos, cancel=cancel, on_start=on_start
            )
            return

        _check_target(dist, source, session)
        _check_fix_control(repo_source, fix, config)
        project_dir = _resolve_work_dir(source, config["dir"])
        mode = config["mode"]
        rel_dist = config["dist"]

        shared.private_dir(session)
        home, tmp = session / "home", session / "tmp"
        for folder in (home, tmp):
            shared.private_dir(folder)

        if mode == "direct":
            with shared.RunLog(log) as run_log:
                run_log.write(
                    f"== 静态预览打包 · 模式 direct · 目录 {config['dir']} · 产物 {rel_dist} ==\n".encode()
                )
                origin = (
                    project_dir
                    if rel_dist == "."
                    else project_dir.joinpath(*PurePosixPath(rel_dist).parts)
                )
                if not origin.is_dir() or origin.is_symlink():
                    raise PreviewError(f"静态目录不存在或无效：{rel_dist}")
                shared.private_dir(dist.parent)
                staging = dist.parent / f".{dist.name}.{secrets.token_hex(6)}.tmp"
                if rel_dist == ".":
                    _copy_direct_tree(origin, staging, root_mode=True)
                else:
                    wechat._copy_tree(origin, staging)
                _require_index(staging)
                if os.path.lexists(dist):
                    os.rmdir(dist)
                os.replace(staging, dist)
                staging = None
                run_log.write("== 直接复制静态文件完成 ==\n".encode())
            return

        deny = shared.default_deny(repos)

        if mode == "script":
            script_rel = config["script"]
            script_path = project_dir.joinpath(*PurePosixPath(script_rel).parts)
            try:
                sinfo = script_path.lstat()
            except OSError as exc:
                raise PreviewError(f"快照中缺少构建脚本：{script_rel}") from exc
            if (
                not stat.S_ISREG(sinfo.st_mode)
                or stat.S_ISLNK(sinfo.st_mode)
                or not script_path.resolve().is_relative_to(project_dir.resolve())
            ):
                raise PreviewError(f"构建脚本无效或越界：{script_rel}")

            read_paths = [source, home, tmp]
            env = {
                "HOME": str(home),
                "TMPDIR": str(tmp),
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "LC_ALL": "C.UTF-8",
                "CI": "true",
            }
            if script_path.suffix.lower() in {".mjs", ".js", ".cjs"}:
                node, _, version = _resolve_node_flexible(
                    source, config["dir"], config.get("node", "")
                )
                runtime = node.resolve().parent.parent
                read_paths.append(runtime)
                env["PATH"] = f"{node.parent}:{env['PATH']}"
                argv: list = [node, str(script_path)]
                header = f"== 静态预览构建 · 模式 script (Node {version}) · {script_rel} ==\n"
            else:
                argv = ["/bin/bash", str(script_path)]
                header = f"== 静态预览构建 · 模式 script · {script_rel} ==\n"

            with shared.RunLog(log) as run_log:
                run_log.write(header.encode())
                if config.get("restore") and repo_source and git_home:
                    restored_reads = shared.link_restored(
                        repo_source,
                        source,
                        git_home,
                        config["restore"],
                    )
                    read_paths.extend(restored_reads)
                _run_step(
                    run_log,
                    f"执行脚本 {script_rel}",
                    argv,
                    project_dir,
                    env,
                    shared.sandbox_profile(
                        deny=deny,
                        read=read_paths,
                        write=[source, home, tmp],
                        network=config["build_network"],
                    ),
                    BUILD_SECONDS,
                    cancel=cancel,
                    on_start=on_start,
                )
                out_dir = project_dir.joinpath(*PurePosixPath(rel_dist).parts)
                if not out_dir.is_dir() or out_dir.is_symlink():
                    raise PreviewError(f"构建完成但未找到产物目录：{rel_dist}")
                shared.private_dir(dist.parent)
                staging = dist.parent / f".{dist.name}.{secrets.token_hex(6)}.tmp"
                wechat._copy_tree(out_dir, staging)
                _require_index(staging)
                if os.path.lexists(dist):
                    os.rmdir(dist)
                os.replace(staging, dist)
                staging = None
            return

        # mode == "node"
        script_name = config["script"]
        install_root = project_dir
        if (
            project_dir != source
            and not (project_dir / "package-lock.json").is_file()
            and (source / "package-lock.json").is_file()
        ):
            install_root = source
        # Validate package.json & lockfile (npm public HTTPS registries only).
        pkg = wechat._json(project_dir / "package.json")
        scripts_map = pkg.get("scripts")
        if (
            not isinstance(scripts_map, dict)
            or not isinstance(scripts_map.get(script_name), str)
            or not scripts_map[script_name].strip()
        ):
            raise PreviewError(f"package.json 没有可执行的 {script_name} 脚本")
        # Reuse wechat._manifest on install_root when script lives there, else validate install_root lockfile directly.
        if install_root == project_dir:
            wechat._manifest(project_dir, script_name, source=source)
        else:
            wechat._manifest(
                install_root,
                next(
                    iter(
                        wechat._json(install_root / "package.json").get("scripts", {})
                        or {script_name: ""}
                    ),
                    script_name,
                )
                if isinstance(
                    wechat._json(install_root / "package.json").get("scripts"), dict
                )
                and wechat._json(install_root / "package.json").get("scripts")
                else "",
                source=source,
            ) if (
                isinstance(
                    wechat._json(install_root / "package.json").get("scripts"), dict
                )
                and wechat._json(install_root / "package.json").get("scripts")
            ) else _validate_workspace_lock(install_root, source)

        node, npm, version = _resolve_node_flexible(
            source, config["dir"], config.get("node", "")
        )
        runtime = node.resolve().parent.parent
        wechat._empty_npm_config(home)

        install_net = config["install_network"]
        if install_net == "none":
            host_cache = _host_cache()
            cache = session / "cache"
            shared.private_dir(cache)
            _copy_cache(host_cache, cache / "_cacache")
            install_argv = [node, npm, "ci", "--offline", "--ignore-scripts"]
        else:
            cache_base = isolation.cache_home() / "static" / (pid or "shared")
            shared.private_dir(cache_base.parent)
            shared.private_dir(cache_base)
            cache = cache_base
            install_argv = [node, npm, "ci", "--no-audit", "--no-fund"]

        before = _node_control_hashes(source)
        use_nm_cache = install_net == "https" and _run_step is _DEFAULT_RUN_STEP
        nm_scope = f"static-{pid or 'shared'}"
        nm_key = shared.node_modules_snapshot_key(
            version, before, extra=install_root.relative_to(source).as_posix()
        )
        with shared.RunLog(log) as run_log:
            run_log.write(
                f"== 静态预览构建 · Node.js {version} · npm run {script_name} · 产物 {rel_dist} ==\n".encode()
            )
            restored_nm = use_nm_cache and shared.restore_node_modules_snapshot(
                nm_scope, nm_key, install_root / "node_modules", source
            )
            if restored_nm:
                run_log.write(
                    "\n== 依赖安装 ==\n== 已通过 APFS 写时复制复用受管锁文件依赖快照 ==\n".encode()
                )
            else:
                install_profile = shared.sandbox_profile(
                    deny=deny,
                    read=[source, home, tmp, runtime, cache],
                    write=[source, home, tmp, cache],
                    network=install_net,
                )
                attempts = 1 if install_net == "none" else INSTALL_ATTEMPTS
                last_error: PreviewError | None = None
                for attempt in range(1, attempts + 1):
                    try:
                        label = (
                            "依赖安装"
                            if attempt == 1
                            else f"依赖安装（第 {attempt} 次重试）"
                        )
                        _run_step(
                            run_log,
                            label,
                            install_argv,
                            install_root,
                            wechat._env(node, home, tmp, cache),
                            install_profile,
                            INSTALL_SECONDS,
                            cancel=cancel,
                            on_start=on_start,
                        )
                        last_error = None
                        break
                    except PreviewError as exc:
                        last_error = exc
                        if attempt == attempts:
                            raise
                if last_error is not None:
                    raise last_error

            if _node_control_hashes(source) != before:
                raise PreviewError(
                    "安装阶段改写了 package.json、锁文件或构建配置，已停止"
                )
            if use_nm_cache and not restored_nm:
                shared.save_node_modules_snapshot(
                    nm_scope, nm_key, install_root / "node_modules", source
                )

            build_reads = [source, home, tmp, runtime]
            if config.get("restore") and repo_source and git_home:
                restored_reads = shared.link_restored(
                    repo_source,
                    source,
                    git_home,
                    config["restore"],
                )
                build_reads.extend(restored_reads)

            build_env = wechat._env(node, home, tmp, tmp / "npm-cache")
            if config["build_network"] == "none":
                build_env["npm_config_registry"] = "https://registry.invalid"
            _run_step(
                run_log,
                f"编译构建（npm run {script_name}）",
                [node, npm, "run", script_name],
                project_dir,
                build_env,
                shared.sandbox_profile(
                    deny=deny,
                    read=build_reads,
                    write=[source, home, tmp],
                    network=config["build_network"],
                ),
                BUILD_SECONDS,
                cancel=cancel,
                on_start=on_start,
            )
            if cancel():
                raise Cancelled("已取消")
            out_dir = project_dir.joinpath(*PurePosixPath(rel_dist).parts)
            if not out_dir.is_dir() or out_dir.is_symlink():
                raise PreviewError(f"构建完成但未找到产物目录：{rel_dist}")
            shared.private_dir(dist.parent)
            staging = dist.parent / f".{dist.name}.{secrets.token_hex(6)}.tmp"
            wechat._copy_tree(out_dir, staging)
            _require_index(staging)
            if os.path.lexists(dist):
                os.rmdir(dist)
            os.replace(staging, dist)
            staging = None
    except (PreviewError, Cancelled):
        raise
    except (
        isolation.IsolationError,
        repair.RepairError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        ValueError,
    ) as exc:
        raise PreviewError(f"静态预览构建失败：{exc}") from exc
    finally:
        if staging is not None:
            _remove_tree(staging)
        _remove_tree(source)
        for name in ("home", "tmp", "cache"):
            _remove_tree(session / name)
        try:
            session.rmdir()
        except OSError:
            pass


def _validate_workspace_lock(install_root: Path, source: Path) -> None:
    from . import wechat

    for folder in dict.fromkeys((source, install_root)):
        for hook in wechat._HOOKS:
            if os.path.lexists(folder / hook):
                raise PreviewError(
                    f"快照含包管理器配置或钩子 {hook}，不从仓库读取这类配置"
                )
        wechat._check_npmrc(folder / ".npmrc")
        if os.path.lexists(folder / "pnpm-workspace.yaml"):
            raise PreviewError("不支持多包工作区")
    locks = [name for name in detect._NODE_LOCKS if (install_root / name).is_file()]
    if locks != ["package-lock.json"]:
        raise PreviewError("静态预览 Node 构建目前需要 package-lock.json 锁文件")
    packages = wechat._json(install_root / "package-lock.json").get("packages")
    if not isinstance(packages, dict):
        raise PreviewError("只支持 lockfileVersion 3 的 package-lock.json")


# ---- 静态托管入口 ------------------------------------------------------------------------------------


def _caddy_quote(value: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PreviewError("静态预览配置包含控制字符")
    return json.dumps(value, ensure_ascii=False)


def caddy_config(
    root: Path,
    port: int,
    token: str,
    commit: str,
    *,
    access: str = "loopback",
    lan_ip: str = "",
    spa: bool = True,
    csp_mode: str = "strict",
) -> str:
    """Caddy configuration serving ``root`` with a /healthz JSON probe over loopback HTTP
    or private LAN HTTPS (using BugPilot's local CA)."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise PreviewError("静态预览端口无效")
    if access not in ACCESS_MODES:
        raise PreviewError("静态预览访问范围无效")
    if csp_mode not in CSP_MODES:
        raise PreviewError("静态预览 CSP 模式无效")
    for value, name in ((token, "token"), (commit, "commit")):
        if not isinstance(value, str) or not _LABEL.fullmatch(value):
            raise PreviewError(f"静态预览 {name} 格式无效")
    text = str(root)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise PreviewError("静态预览根目录包含控制字符")
    if any(ch in text for ch in '{}"`'):
        raise PreviewError("静态预览根目录包含不支持的字符")

    csp = _CSP_STRICT if csp_mode == "strict" else _CSP_STANDARD
    try_files = "{path} /index.html" if spa else "{path} {path}/index.html =404"
    payload = json.dumps(
        {
            "service": "bugpilot",
            "preview_id": token,
            "preview_commit": commit,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )

    if access == "lan":
        try:
            address = ipaddress.ip_address(lan_ip)
        except ValueError as exc:
            raise PreviewError("局域网静态预览需要有效的 RFC 1918 局域网 IPv4") from exc
        if address.version != 4 or not any(
            address in network for network in db.PRIVATE_LAN
        ):
            raise PreviewError("局域网静态预览需要有效的 RFC 1918 局域网 IPv4")
        return (
            "{\n"
            "\tadmin off\n"
            "\tskip_install_trust\n"
            "\tauto_https disable_redirects\n"
            "\tservers {\n"
            "\t\tprotocols h1 h2\n"
            "\t}\n"
            "}\n"
            f"https://{lan_ip}:{port}, https://127.0.0.1:{port} {{\n"
            f"\tbind 127.0.0.1 {lan_ip}\n"
            "\ttls internal\n"
            "\t@lan remote_ip private_ranges 127.0.0.0/8 ::1\n"
            "\thandle @lan {\n"
            f"\t\troot * {_caddy_quote(text)}\n"
            "\t\t@health path /healthz\n"
            "\t\thandle @health {\n"
            '\t\t\theader Content-Type "application/json; charset=utf-8"\n'
            '\t\t\theader Cache-Control "no-store"\n'
            '\t\t\theader X-Content-Type-Options "nosniff"\n'
            f"\t\t\theader Content-Security-Policy {_caddy_quote(csp)}\n"
            f"\t\t\trespond {_caddy_quote(payload)} 200\n"
            "\t\t}\n"
            "\t\thandle {\n"
            "\t\t\theader {\n"
            f"\t\t\t\tContent-Security-Policy {_caddy_quote(csp)}\n"
            '\t\t\t\tX-Content-Type-Options "nosniff"\n'
            '\t\t\t\tReferrer-Policy "no-referrer"\n'
            '\t\t\t\tCache-Control "no-store"\n'
            "\t\t\t\t-Server\n"
            "\t\t\t}\n"
            f"\t\t\ttry_files {try_files}\n"
            "\t\t\tfile_server\n"
            "\t\t}\n"
            "\t}\n"
            "\thandle {\n"
            "\t\trespond 403\n"
            "\t}\n"
            "}\n"
        )

    return (
        "{\n"
        "\tadmin off\n"
        "\tpersist_config off\n"
        "\tauto_https off\n"
        "\tservers {\n"
        "\t\tprotocols h1\n"
        "\t}\n"
        "}\n"
        f"http://127.0.0.1:{port} {{\n"
        "\tbind 127.0.0.1\n"
        f"\troot * {_caddy_quote(text)}\n"
        "\t@health path /healthz\n"
        "\thandle @health {\n"
        '\t\theader Content-Type "application/json; charset=utf-8"\n'
        '\t\theader Cache-Control "no-store"\n'
        '\t\theader X-Content-Type-Options "nosniff"\n'
        f"\t\theader Content-Security-Policy {_caddy_quote(csp)}\n"
        f"\t\trespond {_caddy_quote(payload)} 200\n"
        "\t}\n"
        "\thandle {\n"
        "\t\theader {\n"
        f"\t\t\tContent-Security-Policy {_caddy_quote(csp)}\n"
        '\t\t\tX-Content-Type-Options "nosniff"\n'
        '\t\t\tReferrer-Policy "no-referrer"\n'
        '\t\t\tCache-Control "no-store"\n'
        "\t\t\t-Server\n"
        "\t\t}\n"
        f"\t\ttry_files {try_files}\n"
        "\t\tfile_server\n"
        "\t}\n"
        "}\n"
        f"http://:{port} {{\n"
        "\tbind 127.0.0.1\n"
        "\trespond 421\n"
        "}\n"
    )
