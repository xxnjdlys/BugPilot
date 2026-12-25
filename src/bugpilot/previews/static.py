"""Static Vite previews: local-only registration, an offline sandboxed build and a
loopback-only static server configuration.

Configuration lives in the managed settings table and is changed only from the local
CLI. The build reuses the isolated preview snapshot and never reads credentials, never
runs package lifecycle scripts and never downloads dependencies: it installs from an
isolated copy of the existing npm cache and runs the locked Vite binary offline."""

from collections.abc import Callable
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
from types import SimpleNamespace

from .. import db, detect, isolation, repair
from . import shared
from .shared import Cancelled, PreviewError

KIND = "static"
SETTING_PREFIX = "static_preview:"
NODE_MIN = (24, 20, 0)
NODE_MAX = (25, 0, 0)
INSTALL_SECONDS = 900
BUILD_SECONDS = 600

_ENV_FILES = (".env", ".env.local", ".env.production", ".env.production.local")
_CACHE_FILES = 200_000
_CACHE_FILE = 64 * 1024 * 1024
_CACHE_TOTAL = 2 * 1024 * 1024 * 1024
_CSP = (
    "default-src 'self'; connect-src 'none'; worker-src 'none'; form-action 'none'; "
    "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; "
    "img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'"
)
_LABEL = re.compile(r"[A-Za-z0-9_.:-]{1,512}\Z")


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
    enabled = value.get("enabled")
    updated_at = value.get("updated_at", "")
    if (
        not isinstance(repo, str)
        or not repo
        or "\x00" in repo
        or not isinstance(enabled, bool)
        or not isinstance(updated_at, str)
    ):
        return None
    try:
        path = Path(repo)
    except (ValueError, OSError):
        return None
    if not path.is_absolute():
        return None
    return {"repo": repo, "enabled": enabled, "updated_at": updated_at}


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
    """Refuse BugPilot itself, WeChat projects and repositories outside the managed root."""
    from .. import preview
    from . import wechat

    if preview.is_bugpilot_source(Path(repo)):
        raise PreviewError("BugPilot 自身使用 Web 预览，不登记静态预览")
    if wechat.config(conn, pid) is not None:
        raise PreviewError("项目已登记微信预览，不能同时启用静态预览")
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
        from . import wechat

        if preview.is_bugpilot_source(Path(cfg["repo"])):
            return False
        if wechat.config(conn, pid) is not None:
            return False
        return True
    except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error):
        return False


def _info(conn, pid: str, repos: list, cfg: dict | None) -> dict:
    configured = cfg is not None
    enabled = bool(cfg and cfg["enabled"])
    repo = cfg["repo"] if cfg else ""
    name = ""
    reasons: list[str] = []
    if len(repos) == 1 and isinstance(repos[0], dict):
        name = str(repos[0].get("name", ""))
    elif repos:
        reasons.append("静态预览仅支持单仓库项目")
    if configured and not enabled:
        reasons.append("静态预览未启用")
    elif configured:
        try:
            item_repo = _single_repo(repos)[1]
            if item_repo != repo:
                reasons.append("项目仓库路径已变化，请重新运行 static-preview set")
            else:
                _compatible(conn, pid, repo)
        except PreviewError as exc:
            reasons.append(str(exc))
    return {
        "ok": True,
        "kind": KIND,
        "project_id": pid,
        "configured": configured,
        "enabled": enabled,
        "repo": repo,
        "path": repo,
        "repo_name": name,
        "updated_at": cfg["updated_at"] if cfg else "",
        "eligible": eligible(conn, pid, repos),
        "reasons": reasons,
    }


def configure(action: str, pid: str) -> dict:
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
            value = {
                "repo": repo,
                "enabled": False,
                "updated_at": db.now(),
            }
            db.save_setting(conn, _key(pid), json.dumps(value, ensure_ascii=False))
            return _info(conn, pid, repos, value)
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
        value = {
            "repo": cfg["repo"],
            "enabled": action == "enable",
            "updated_at": db.now(),
        }
        db.save_setting(conn, _key(pid), json.dumps(value, ensure_ascii=False))
        return _info(conn, pid, repos, value)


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
    """The repository's explicit Node.js declaration, restricted to 24.20.0 <= v < 25."""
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


def _preflight(source: Path) -> str:
    """Validate the snapshot as a root npm/Vite project; returns the locked Vite version."""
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


# ---- 构建 --------------------------------------------------------------------------------------------


def build(
    source: Path,
    dist: Path,
    session: Path,
    log: Path,
    repos: list[str],
    *,
    cancel: Callable[[], bool],
    on_start: Callable[[int], None],
) -> None:
    """Build one extracted snapshot offline and leave only the checked ``dist`` behind."""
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

            def step(
                name: str,
                argv: list,
                cwd: Path,
                env: dict,
                profile: str,
                timeout: float,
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

            step(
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
            step(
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


# ---- 本机静态入口 ------------------------------------------------------------------------------------


def _caddy_quote(value: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PreviewError("静态预览配置包含控制字符")
    return json.dumps(value, ensure_ascii=False)


def caddy_config(root: Path, port: int, token: str, commit: str) -> str:
    """Loopback HTTP Caddy configuration serving ``root`` with a /healthz JSON probe."""
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise PreviewError("静态预览端口无效")
    for value, name in ((token, "token"), (commit, "commit")):
        if not isinstance(value, str) or not _LABEL.fullmatch(value):
            raise PreviewError(f"静态预览 {name} 格式无效")
    text = str(root)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise PreviewError("静态预览根目录包含控制字符")
    if any(ch in text for ch in '{}"`'):
        raise PreviewError("静态预览根目录包含不支持的字符")
    payload = json.dumps(
        {
            "service": "bugpilot",
            "preview_id": token,
            "preview_commit": commit,
        },
        ensure_ascii=False,
        separators=(",", ":"),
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
        f"\t\theader Content-Security-Policy {_caddy_quote(_CSP)}\n"
        f"\t\trespond {_caddy_quote(payload)} 200\n"
        "\t}\n"
        "\thandle {\n"
        "\t\theader {\n"
        f"\t\t\tContent-Security-Policy {_caddy_quote(_CSP)}\n"
        '\t\t\tX-Content-Type-Options "nosniff"\n'
        '\t\t\tReferrer-Policy "no-referrer"\n'
        '\t\t\tCache-Control "no-store"\n'
        "\t\t\t-Server\n"
        "\t\t}\n"
        "\t\ttry_files {path} /index.html\n"
        "\t\tfile_server\n"
        "\t}\n"
        "}\n"
        f"http://:{port} {{\n"
        "\tbind 127.0.0.1\n"
        "\trespond 421\n"
        "}\n"
    )
