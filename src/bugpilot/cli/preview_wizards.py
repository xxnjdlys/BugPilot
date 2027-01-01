"""Interactive preview configuration wizards (WeChat, Android, iOS, static web)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
from pathlib import Path

from .. import db, projects
from ..cli_ui import Option, UI, shorten_path
from ..models import Project
from .diagnostics import _show_preview_status
from .onboarding import _allow_mobile_build


def _strip_shell_path(raw: str) -> Path:
    """Parse a terminal path (supporting drag-and-drop quotes/escapes and `~`)."""
    text = raw.strip()
    if not text:
        return Path("")
    try:
        parts = shlex.split(text)
        if len(parts) == 1:
            text = parts[0]
    except ValueError:
        text = text.strip("'\"")
    return Path(text).expanduser()


def _repo_workspace_dirs(repo_path: Path) -> list[str]:
    """Safe workspace subpackage relative dirs from root package.json (if any)."""
    pkg_file = repo_path / "package.json"
    if not pkg_file.is_file() or pkg_file.is_symlink():
        return []
    try:
        pkg = json.loads(pkg_file.read_bytes())
    except (OSError, ValueError):
        return []
    raw = pkg.get("workspaces") if isinstance(pkg, dict) else None
    patterns = (
        raw
        if isinstance(raw, list)
        else raw.get("packages")
        if isinstance(raw, dict) and isinstance(raw.get("packages"), list)
        else []
    )
    found: list[str] = []
    root_resolved = repo_path.resolve()
    for pattern in patterns:
        if (
            not isinstance(pattern, str)
            or not pattern.strip()
            or pattern.startswith(("!", "/"))
            or "\\" in pattern
            or ".." in Path(pattern).parts
        ):
            continue
        cleaned = pattern.strip().rstrip("/")
        if not cleaned:
            continue
        for candidate in sorted(repo_path.glob(cleaned)):
            if (
                candidate.is_symlink()
                or not candidate.is_dir()
                or not candidate.resolve().is_relative_to(root_resolved)
            ):
                continue
            rel = candidate.relative_to(repo_path).as_posix()
            if rel not in found:
                found.append(rel)
    return found


def _wechat_project_dirs(repo_path: Path) -> list[str]:
    """Candidate npm project dirs (root + standalone subdirs with package-lock.json)."""
    found: list[str] = []
    if (repo_path / "package.json").is_file():
        found.append("")
    skip = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        ".cache",
        "docs",
        "tests",
    }
    root_resolved = repo_path.resolve()
    for depth1 in sorted(repo_path.iterdir()):
        if depth1.name in skip or depth1.is_symlink() or not depth1.is_dir():
            continue
        if (depth1 / "package.json").is_file() and (
            depth1 / "package-lock.json"
        ).is_file():
            if depth1.resolve().is_relative_to(root_resolved):
                found.append(depth1.relative_to(repo_path).as_posix())
        for depth2 in sorted(depth1.iterdir()):
            if depth2.name in skip or depth2.is_symlink() or not depth2.is_dir():
                continue
            if (depth2 / "package.json").is_file() and (
                depth2 / "package-lock.json"
            ).is_file():
                if depth2.resolve().is_relative_to(root_resolved):
                    found.append(depth2.relative_to(repo_path).as_posix())
    return found


def _sort_wechat_scripts(scripts: dict, existing: str) -> list[tuple[str, str]]:
    """Order package.json scripts so mp-weixin/build scripts appear first."""

    def rank(name: str) -> tuple[int, str]:
        low = name.lower()
        if existing and name == existing:
            return (0, low)
        if "mp-weixin" in low and "build" in low:
            return (1, low)
        if "mp-weixin" in low or "weixin" in low:
            return (2, low)
        if "mini" in low and "build" in low:
            return (3, low)
        if low.startswith("build"):
            return (4, low)
        return (5, low)

    items = [
        (name, str(cmd).strip())
        for name, cmd in scripts.items()
        if isinstance(name, str) and isinstance(cmd, str) and cmd.strip()
    ]
    items.sort(key=lambda pair: rank(pair[0]))
    return items


def _detect_wechat_dist_candidates(
    repo_path: Path, project_dir: str, existing: str
) -> list[tuple[str, str]]:
    """Collect safe relative mp-weixin output directory candidates (existing builds first)."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(rel: str, hint: str) -> None:
        clean = rel.strip().rstrip("/")
        if clean and clean not in seen:
            seen.add(clean)
            candidates.append((clean, hint))

    if existing:
        add(existing, "当前已登记")
    skip = {".git", "node_modules", ".cache", "unpackage", "docs"}
    root_resolved = repo_path.resolve()
    for root_dir, dirs, files in os.walk(repo_path):
        rel_dir = Path(root_dir).relative_to(repo_path)
        if len(rel_dir.parts) >= 5:
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d for d in dirs if d not in skip and not (Path(root_dir) / d).is_symlink()
        )
        if (
            rel_dir.parts
            and rel_dir.name == "mp-weixin"
            and ("project.config.json" in files or "app.json" in files)
            and Path(root_dir).resolve().is_relative_to(root_resolved)
        ):
            add(rel_dir.as_posix(), "本机已检测到构建产物")
    for ws in _repo_workspace_dirs(repo_path):
        add(f"{ws}/dist/build/mp-weixin", "workspace 默认产物路径")
    default_dist = (
        f"{project_dir}/dist/build/mp-weixin" if project_dir else "dist/build/mp-weixin"
    )
    add(default_dist, "uni-app 默认产物路径")
    return candidates


def _detect_wechat_appid(repo_path: Path, dist: str, existing: str) -> str:
    """Read AppID from existing registration or an already-built project.config.json."""
    from ..previews import wechat

    if existing and wechat.APPID.fullmatch(existing):
        return existing
    cfg_file = repo_path / dist / "project.config.json"
    try:
        if cfg_file.is_file() and not cfg_file.is_symlink():
            data = json.loads(cfg_file.read_bytes())
            appid = data.get("appid", "") if isinstance(data, dict) else ""
            if isinstance(appid, str) and wechat.APPID.fullmatch(appid):
                return appid
    except (OSError, ValueError):
        pass
    return ""


def _recent_download_keys(appid: str) -> list[Path]:
    """List up to 5 recent *.key filenames in ~/Downloads (metadata only, never reads contents)."""
    downloads = Path.home() / "Downloads"
    if not downloads.is_dir():
        return []
    found: list[tuple[int, float, Path]] = []
    try:
        for entry in downloads.iterdir():
            if not entry.name.endswith(".key") or entry.is_symlink():
                continue
            try:
                info = entry.lstat()
            except OSError:
                continue
            if (
                not os.path.isfile(entry)
                or info.st_size <= 0
                or info.st_size > 64 * 1024
            ):
                continue
            exact = 0 if appid and appid in entry.name else 1
            found.append((exact, -info.st_mtime, entry))
    except OSError:
        return []
    found.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in found[:5]]


def _detect_ignored_candidates(repo_path: Path, existing: list[str]) -> list[str]:
    """List safe, likely config/cache Git-ignored paths in `repo_path` for multiselect."""
    from .. import repair

    found: list[str] = list(existing)
    skip_top = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        "coverage",
        ".DS_Store",
        ".idea",
        ".hbuilderx",
        ".vscode",
        ".zcode",
        ".playwright-mcp",
    }
    try:
        with tempfile.TemporaryDirectory(prefix="bugpilot-wizard-git-") as tmp:
            env = repair._git_env(Path(tmp))
            del env["GIT_LITERAL_PATHSPECS"]
            proc = subprocess.run(
                [
                    repair._GIT,
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(repo_path),
                    "status",
                    "--ignored",
                    "--porcelain=v1",
                    "-z",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                timeout=5,
                check=False,
            )
        if proc.returncode == 0:
            for item in proc.stdout.decode("utf-8", "replace").split("\0"):
                if not item.startswith("!! "):
                    continue
                rel = item[3:].rstrip("/")
                if not rel:
                    continue
                parts = Path(rel).parts
                if any(part in skip_top for part in parts) or rel.endswith(
                    (".log", ".tsbuildinfo", ".DS_Store")
                ):
                    continue
                if rel in (".cache", ".secrets"):
                    sub_dir = repo_path / rel
                    if sub_dir.is_dir() and not sub_dir.is_symlink():
                        for child in sorted(sub_dir.iterdir()):
                            if child.name == ".DS_Store" or child.is_symlink():
                                continue
                            child_rel = f"{rel}/{child.name}"
                            if child_rel not in found:
                                found.append(child_rel)
                    continue
                if rel not in found:
                    found.append(rel)
    except (OSError, subprocess.SubprocessError):
        pass
    return found[:16]


def _is_unsafe_auto_restore(rel: str) -> bool:
    """Paths that should never be auto-preselected for --restore (secrets or prod configs)."""
    parts = [part.lower() for part in Path(rel).parts]
    if any(part.startswith(".secret") for part in parts):
        return True
    name = parts[-1] if parts else ""
    if name.endswith((".key", ".pem", ".p12", ".keystore", ".jks")):
        return True
    if any(tok in name for tok in ("_prod.", ".prod.", ".production", "-prod.")):
        return True
    return False


def _scan_build_hints(
    repo_path: Path, ignored_candidates: list[str], test_script: str = ""
) -> tuple[list[str], list[str], bool]:
    """Static read-only scan of the selected build script chain and Vite config files.

    Returns (referenced_ignored_paths, likely_needs_https_during_build) so the
    interactive wizard can suggest smart defaults for any open-source repository.
    """
    skip_dirs = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        ".cache",
        ".secrets",
        "docs",
        "tests",
        "coverage",
    }
    non_mini_tokens = (
        "android",
        "ios",
        "gradle",
        "xcode",
        "notification",
        "server",
        "release",
        "doctor",
        "verify",
        "check",
        "debug",
        "deploy",
        "docker",
        "mysql",
        "smoke",
        "e2e",
        "test",
        "spec",
    )
    code_exts = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts")
    root_resolved = repo_path.resolve()
    files_to_read: list[Path] = []
    seen_files: set[Path] = set()

    def collect(path: Path) -> bool:
        if len(files_to_read) >= 60:
            return False
        if path.is_symlink() or not path.is_file():
            return False
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root_resolved):
                return False
            if resolved in seen_files:
                return False
            if path.lstat().st_size > 256 * 1024:
                return False
        except OSError:
            return False
        seen_files.add(resolved)
        files_to_read.append(path)
        return True

    def load_scripts(base: Path) -> dict[str, str]:
        pkg = base / "package.json"
        if not pkg.is_file() or pkg.is_symlink():
            return {}
        try:
            data = json.loads(pkg.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return {}
        raw = data.get("scripts")
        if not isinstance(raw, dict):
            return {}
        return {
            str(k): str(v)
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, str)
        }

    # 1. Always collect Vite config and config/ plugin files in root + workspace dirs.
    ws_dirs = _repo_workspace_dirs(repo_path)
    bases = [repo_path, *(repo_path / ws for ws in ws_dirs)]
    for base in bases:
        if not base.is_dir() or base.is_symlink():
            continue
        for entry in sorted(base.iterdir()):
            if entry.name in skip_dirs or entry.is_symlink():
                continue
            if entry.is_file() and entry.name.startswith("vite.config."):
                collect(entry)
            elif entry.is_dir() and entry.name == "config":
                for root_dir, dirs, fnames in os.walk(entry):
                    dirs[:] = sorted(
                        d
                        for d in dirs
                        if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
                    )
                    for fname in sorted(fnames):
                        if fname.endswith(code_exts) and not any(
                            tok in fname.lower() for tok in ("test", "spec")
                        ):
                            collect(Path(root_dir) / fname)

    # 2. Trace the selected npm test_script chain per package (root + workspaces),
    # including standard npm pre<script> hooks and --workspace/-w forwarding.
    scripts_by_base = {base: load_scripts(base) for base in bases}
    traced_scripts: set[tuple[Path, str]] = set()
    script_queue: list[tuple[Path, str]] = []

    def enqueue_script(base: Path, name: str) -> None:
        base_scripts = scripts_by_base.get(base, {})
        if f"pre{name}" in base_scripts and (base, f"pre{name}") not in traced_scripts:
            script_queue.append((base, f"pre{name}"))
        if name in base_scripts and (base, name) not in traced_scripts:
            script_queue.append((base, name))

    if test_script:
        enqueue_script(repo_path, test_script)

    found_script_files = False
    path_re = re.compile(r"((?:\.\.?/)*[A-Za-z0-9_./-]+\.(?:mjs|cjs|js|mts|cts|ts))\b")
    npm_run_re = re.compile(r"\bnpm\s+(?:run|run-script)\s+([A-Za-z0-9:._-]+)")
    ws_flag_re = re.compile(r"(?:--workspace(?:=|\s+)|-w\s+)")
    while script_queue and len(traced_scripts) < 32:
        base, name = script_queue.pop(0)
        if (base, name) in traced_scripts:
            continue
        traced_scripts.add((base, name))
        cmd = scripts_by_base.get(base, {}).get(name, "")
        if not cmd:
            continue
        targets = bases if ws_flag_re.search(cmd) else [base]
        for match in npm_run_re.finditer(cmd):
            sub = match.group(1)
            for target_base in targets:
                enqueue_script(target_base, sub)
        for match in path_re.finditer(cmd):
            rel_file = match.group(1)
            if collect(base / rel_file):
                found_script_files = True

    # 3. Fallback: if the build command did not reference explicit script files,
    # scan only neutral/mini-related JS/TS files in scripts/.
    if not found_script_files:
        for base in bases:
            scripts_dir = base / "scripts"
            if not scripts_dir.is_dir() or scripts_dir.is_symlink():
                continue
            for root_dir, dirs, fnames in os.walk(scripts_dir):
                dirs[:] = sorted(
                    d
                    for d in dirs
                    if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
                )
                for fname in sorted(fnames):
                    low = fname.lower()
                    if fname.endswith(code_exts) and not any(
                        tok in low for tok in non_mini_tokens
                    ):
                        collect(Path(root_dir) / fname)

    # 4. Follow up to 2 levels of local relative imports from collected scripts/configs.
    import_re = re.compile(r"""(?:from|import\(?|require\()\s*['"](\.\.?/[^'"]+)['"]""")
    frontier = list(files_to_read)
    for _ in range(2):
        next_frontier: list[Path] = []
        for path in frontier:
            try:
                text = path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            for match in import_re.finditer(text):
                raw_ref = match.group(1)
                target = path.parent / raw_ref
                if target.is_file():
                    if collect(target):
                        next_frontier.append(target)
                else:
                    for ext in code_exts:
                        cand_file = path.parent / f"{raw_ref}{ext}"
                        if cand_file.is_file():
                            if collect(cand_file):
                                next_frontier.append(cand_file)
                            break
        if not next_frontier:
            break
        frontier = next_frontier

    write_tokens = ("mkdir", "writeFile", "createWriteStream", "reportDir")

    def is_write_only_dir(text: str, cand: str) -> bool:
        if not (repo_path / cand).is_dir():
            return False
        lines = text.splitlines()
        hits = [i for i, line in enumerate(lines) if cand in line]
        if not hits:
            return False
        return all(
            any(tok in "\n".join(lines[idx : idx + 2]) for tok in write_tokens)
            for idx in hits
        )

    referenced: set[str] = set()
    write_only: set[str] = set()
    needs_https = False
    net_markers = ("fetch(", "https.get(", "https.request(", "axios.")
    safe_candidates = [c for c in ignored_candidates if not _is_unsafe_auto_restore(c)]
    for path in files_to_read:
        try:
            text = path.read_bytes().decode("utf-8", "ignore")
        except OSError:
            continue
        if not needs_https and any(marker in text for marker in net_markers):
            needs_https = True
        for cand in safe_candidates:
            if cand in referenced:
                continue
            base_name = Path(cand).name
            if cand in text:
                if is_write_only_dir(text, cand):
                    write_only.add(cand)
                else:
                    referenced.add(cand)
                    write_only.discard(cand)
            elif "/" not in cand and len(base_name) >= 5 and base_name in text:
                if is_write_only_dir(text, base_name):
                    write_only.add(cand)
                else:
                    referenced.add(cand)
                    write_only.discard(cand)
            elif cand.startswith("client_config_") and "client_config_" in text:
                if cand.endswith("_test.json"):
                    referenced.add(cand)
    ordered = [cand for cand in safe_candidates if cand in referenced]
    write_only_list = [cand for cand in safe_candidates if cand in write_only]
    return ordered, write_only_list, needs_https


def _detect_watch_candidates(repo_path: Path, existing: list[str]) -> list[str]:
    """List workspace subpackages and top-level source directories for --watch multiselect."""
    found: list[str] = list(existing)
    for ws in _repo_workspace_dirs(repo_path):
        if ws not in found:
            found.append(ws)
    skip = {
        ".git",
        "node_modules",
        "dist",
        "build",
        "unpackage",
        ".cache",
        ".secrets",
        ".github",
        ".vscode",
        ".idea",
        "coverage",
    }
    try:
        for entry in sorted(repo_path.iterdir()):
            if entry.name in skip or entry.name.startswith(".") or entry.is_symlink():
                continue
            if entry.is_dir() and entry.name not in found:
                found.append(entry.name)
    except OSError:
        pass
    return found[:16]


def _pick_wechat_key(
    pid: str, appid: str, existing_key: Path | None, ui: UI
) -> Path | None:
    """Interactive selector/prompt for the WeChat code upload private key file."""
    from ..previews import wechat

    if existing_key is not None:
        return existing_key
    if wechat.placeholder():
        choice = ui.select(
            "代码上传私钥（当前为占位出码模式，可省略）",
            [
                Option("skip", "跳过私钥（占位模式不需要）", "不出码、不联网"),
                Option("provide", "现在提供私钥路径", "提前托管真实私钥"),
            ],
            default=0,
            allow_cancel=True,
        )
        if choice is None:
            raise KeyboardInterrupt
        if choice == "skip":
            return None

    options: list[Option] = []
    if wechat.key_ok(wechat.key_path(pid, appid)):
        options.append(
            Option("__keep__", "沿用已托管的私钥", "已保存在 BugPilot 受管目录")
        )
    for path in _recent_download_keys(appid):
        hint = (
            "文件名匹配当前 AppID" if appid in path.name else shorten_path(path.parent)
        )
        options.append(Option(str(path), path.name, hint))
    options.append(
        Option(
            "__manual__",
            "手动输入私钥文件路径",
            "可从访达直接拖入终端，支持 ~/Downloads/...",
        )
    )

    if len(options) > 1:
        picked = ui.select(
            "选择要读取并托管的代码上传私钥文件（.key）",
            options,
            default=0 if options[0].value == "__keep__" else len(options) - 1,
            allow_cancel=True,
        )
        if picked is None:
            raise KeyboardInterrupt
        if picked == "__keep__":
            return None
        if picked != "__manual__":
            candidate = Path(picked)
            try:
                data = candidate.read_bytes()
                if wechat._KEY_BEGIN.search(data):
                    return candidate
            except OSError:
                pass
            ui.warn(f"文件不是有效的 PEM 私钥，请重新指定：{shorten_path(candidate)}")

    ui.note(
        "私钥从微信公众平台「开发管理 → 开发设置 → 小程序代码上传」下载，托管后请删除原件。"
    )
    while True:
        raw = ui.text_input("请输入私钥文件路径（.key，输入 q 取消）：")
        if raw.lower() in ("q", "quit", "exit"):
            raise KeyboardInterrupt
        candidate = _strip_shell_path(raw)
        if not candidate.is_file() or candidate.is_symlink():
            ui.warn(f"找不到普通文件：{raw}")
            continue
        try:
            data = candidate.read_bytes()
        except OSError:
            ui.warn(f"无法读取文件：{raw}")
            continue
        if not wechat._KEY_BEGIN.search(data):
            ui.warn("文件不是有效的 PEM 私钥（缺少 PRIVATE KEY 头部），请重新选择。")
            continue
        return candidate


def _choose_wizard_project(
    conn: sqlite3.Connection,
    requested: str | None,
    ui: UI,
    *,
    label: str = "微信预览",
) -> str:
    """Resolve target project for interactive wizard: if --project is omitted and CWD is a
    registered project, prompt to confirm using the current project or switch to another."""
    if requested:
        return projects.find(conn, requested)["id"]
    all_items = _list_all_projects(conn)
    if not all_items:
        raise ValueError("尚未登记任何项目，请先在 Git 仓库目录运行 bugpilot init")
    current = _try_current_project(conn)
    if current is not None:
        ordered = [current, *(item for item in all_items if item.id != current.id)]
        options = [
            Option(
                item.id,
                f"{item.id}  {item.name}（当前目录）"
                if item.id == current.id
                else f"{item.id}  {item.name}",
                f"以当前项目路径作为基准 · {shorten_path(item.repos[0].path)}"
                if item.id == current.id and item.repos
                else (shorten_path(item.repos[0].path) if item.repos else ""),
            )
            for item in ordered
        ]
        picked = ui.select(
            f"选择要登记{label}的项目（回车使用当前目录项目）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None:
            raise KeyboardInterrupt
        return picked
    picked_item = _pick_project(conn, ui, f"选择要登记{label}的项目")
    if picked_item is None:
        raise KeyboardInterrupt
    return picked_item.id


def _wechat_set_wizard(args: argparse.Namespace, ui: UI) -> argparse.Namespace:
    """Interactive arrow-key wizard for `bugpilot wechat set` when required flags are omitted."""
    from ..previews import shared, wechat

    with db.connect() as conn:
        pid = _choose_wizard_project(conn, args.project, ui)
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        if len(repos) != 1:
            raise RuntimeError("微信预览仅支持单仓库项目，多仓库项目不能登记")
        existing = wechat.config(conn, pid)
        active = wechat.active_runs(conn, pid)

    repo_path = Path(repos[0]["path"])
    branch = repos[0]["branch"]
    if ui.styled:
        ui.banner("微信小程序预览登记向导", f"{pid} · {row['name']}")
        ui.kv("仓库", f"{shorten_path(repo_path)}  @ {branch}", label_width=10)
        if active:
            ids = "、".join(str(item["id"]) for item in active)
            ui.warn(f"当前存在未结束的微信预览（运行 {ids}），保存时可选择自动停止。")
        ui.bar()

    # 1. 工程目录（--dir）
    project_dir = args.dir or (existing["project_dir"] if existing else "")
    if not args.dir:
        dir_candidates = _wechat_project_dirs(repo_path)
        if len(dir_candidates) > 1 or (dir_candidates and dir_candidates[0] != ""):
            dir_opts = [
                Option(
                    item,
                    "仓库根目录 (.)" if item == "" else item,
                    "含 package-lock.json",
                )
                for item in dir_candidates
            ]
            dir_opts.append(Option("__manual__", "手动输入相对子目录", ""))
            default_idx = (
                dir_candidates.index(project_dir)
                if project_dir in dir_candidates
                else 0
            )
            picked = ui.select(
                "选择小程序 npm 工程目录（--dir）",
                dir_opts,
                default=default_idx,
                allow_cancel=True,
            )
            if picked is None:
                raise KeyboardInterrupt
            if picked == "__manual__":
                raw_dir = ui.text_input(
                    "请输入相对仓库根的工程子目录（留空为根目录）："
                )
                project_dir = (
                    shared.relative_paths([raw_dir], "工程目录")[0] if raw_dir else ""
                )
            else:
                project_dir = picked

    # 2. 测试构建脚本（--test-script）
    scripts = wechat._baseline_scripts(repo_path, branch, project_dir)
    sorted_scripts = _sort_wechat_scripts(
        scripts, args.test_script or (existing["test_script"] if existing else "")
    )
    if not sorted_scripts:
        raise RuntimeError("基线 package.json 中没有可用的 scripts")
    test_script = args.test_script
    if not test_script:
        script_opts = [Option(name, name, cmd) for name, cmd in sorted_scripts[:20]]
        picked_script = ui.select(
            "选择测试构建脚本（--test-script）",
            script_opts,
            default=0,
            allow_cancel=True,
        )
        if picked_script is None:
            raise KeyboardInterrupt
        test_script = picked_script

    # 3. 测试构建产物目录（--test-dist）
    existing_dist = existing["test_dist"] if existing else ""
    dist_explicit = args.test_dist != "dist/build/mp-weixin"
    test_dist = args.test_dist
    if not dist_explicit:
        dist_candidates = _detect_wechat_dist_candidates(
            repo_path, project_dir, existing_dist
        )
        dist_opts = [Option(path, path, hint) for path, hint in dist_candidates]
        dist_opts.append(Option("__manual__", "手动输入产物目录", "相对仓库根路径"))
        picked_dist = ui.select(
            "选择测试构建产物目录（--test-dist）",
            dist_opts,
            default=0,
            allow_cancel=True,
        )
        if picked_dist is None:
            raise KeyboardInterrupt
        if picked_dist == "__manual__":
            while True:
                raw_dist = ui.text_input(
                    "请输入产物目录相对路径（如 dist/build/mp-weixin）："
                )
                try:
                    test_dist = shared.relative_paths([raw_dist], "产物路径")[0]
                    break
                except shared.PreviewError as exc:
                    ui.warn(str(exc))
        else:
            test_dist = picked_dist

    # 4. 小程序 AppID（--test-appid）
    test_appid = args.test_appid
    if not test_appid:
        detected_appid = _detect_wechat_appid(
            repo_path, test_dist, existing["test_appid"] if existing else ""
        )
        if detected_appid:
            picked_id = ui.select(
                "确认微信小程序 AppID（--test-appid）",
                [
                    Option(detected_appid, detected_appid, "自动检测 / 沿用已登记"),
                    Option(
                        "__manual__", "手动输入其他 AppID", "wx + 16 位小写十六进制"
                    ),
                ],
                default=0,
                allow_cancel=True,
            )
            if picked_id is None:
                raise KeyboardInterrupt
            test_appid = "" if picked_id == "__manual__" else picked_id
        if not test_appid:
            test_appid = ui.text_input(
                "请输入微信小程序 AppID（wx + 16 位小写十六进制）：",
                validator=lambda v: bool(wechat.APPID.fullmatch(v)),
                error_msg="AppID 格式无效：应为 wx 加 16 位小写十六进制，例如 wx0123456789abcdef。",
            )

    # 5. 代码上传私钥（--test-key）
    test_key = _pick_wechat_key(pid, test_appid, args.test_key, ui)

    # 6. 挂回被 Git 忽略的路径（--restore）与编译网络静态启发式检测（只读，不执行代码）
    existing_restore = shared.listed_json(existing["restore"]) if existing else []
    ignored_candidates = _detect_ignored_candidates(repo_path, existing_restore)
    suggested_restore, write_only_dirs, suggested_https = _scan_build_hints(
        repo_path, ignored_candidates, test_script=test_script
    )
    write_only_set = set(write_only_dirs)
    dropped_write_only = [p for p in existing_restore if p in write_only_set]
    cleaned_existing = [p for p in existing_restore if p not in write_only_set]
    selectable_candidates = [p for p in ignored_candidates if p not in write_only_set]

    restore = list(args.restore) if args.restore else cleaned_existing
    if not args.restore and not ui.raw_tty:
        if dropped_write_only:
            ui.warn(
                "已自动排除构建写入目录（只读挂回会导致写入失败）："
                + "、".join(dropped_write_only)
            )
        if selectable_candidates:
            restore_mode_opts: list[Option] = []
            if suggested_restore:
                restore_mode_opts.append(
                    Option(
                        "auto",
                        f"采用自动检测推荐（推荐）：{'、'.join(suggested_restore)}",
                        "编译时只读挂回所列文件，已排除构建写入目录与敏感目录",
                    )
                )
                if cleaned_existing and cleaned_existing != suggested_restore:
                    restore_mode_opts.append(
                        Option(
                            "keep",
                            f"沿用上次配置：{'、'.join(cleaned_existing)}",
                            "保留先前保存的挂回路径",
                        )
                    )
                restore_mode_opts.append(
                    Option(
                        "manual",
                        "手动调整勾选列表",
                        "从仓库被 Git 忽略的路径中自定义选择",
                    )
                )
                restore_mode_opts.append(
                    Option("none", "不挂回任何文件", "编译期完全不读取仓库被忽略文件")
                )
            elif cleaned_existing:
                restore_mode_opts.append(
                    Option(
                        "keep",
                        f"沿用上次配置：{'、'.join(cleaned_existing)}",
                        "保留先前保存的挂回路径",
                    )
                )
                restore_mode_opts.append(
                    Option("none", "不挂回任何文件", "编译期完全不读取仓库被忽略文件")
                )
                restore_mode_opts.append(
                    Option(
                        "manual",
                        "手动调整勾选列表",
                        "从仓库被 Git 忽略的路径中自定义选择",
                    )
                )
            else:
                restore_mode_opts.append(
                    Option(
                        "none",
                        "不需要挂回（推荐，未检测到构建脚本依赖被忽略文件）",
                        "直接回车即可",
                    )
                )
                restore_mode_opts.append(
                    Option(
                        "manual",
                        "手动选择要挂回的文件/目录",
                        "如构建脚本读取了本地配置或缓存可勾选",
                    )
                )

            default_mode = "none"
            if cleaned_existing:
                default_mode = (
                    "auto" if cleaned_existing == suggested_restore else "keep"
                )
            restore_mode = ui.select(
                "编译前只读挂回被 Git 忽略的配置/缓存（--restore）",
                restore_mode_opts,
                default=next(
                    i
                    for i, opt in enumerate(restore_mode_opts)
                    if opt.value == default_mode
                ),
                allow_cancel=True,
            )
            if restore_mode is None:
                raise KeyboardInterrupt
            if restore_mode == "auto":
                restore = list(suggested_restore)
            elif restore_mode == "keep":
                restore = list(cleaned_existing)
            elif restore_mode == "none":
                restore = []
            else:
                suggested_set = set(suggested_restore)
                default_pick = cleaned_existing
                restore_opts = [
                    Option(
                        p,
                        p,
                        "构建脚本引用（推荐）"
                        if p in suggested_set
                        else (
                            "本地缓存目录，如构建脚本依赖可勾选"
                            if p.startswith(".cache/")
                            else ""
                        ),
                    )
                    for p in selectable_candidates
                ]
                picked_restore = ui.multiselect(
                    "选择要挂回的被忽略路径（空格勾选，回车确认）",
                    restore_opts,
                    defaults=default_pick,
                    allow_cancel=True,
                )
                if picked_restore is None:
                    raise KeyboardInterrupt
                restore = picked_restore
        else:
            restore = []

    # 7. 编译网络策略（--build-network）
    existing_net = existing["build_network"] if existing else ""
    build_network = args.build_network
    if build_network == "none":
        default_https = existing_net == "https"
        if suggested_https:
            ui.note(
                "检测到构建脚本包含网络请求（如 fetch），若编译期需拉取公开远程配置建议选受控 HTTPS。"
            )
        none_tags: list[str] = []
        if not suggested_https:
            none_tags.append("推荐，默认" if existing_net != "https" else "推荐")
        if existing_net == "none":
            none_tags.append("当前配置")
        https_tags: list[str] = []
        if suggested_https:
            https_tags.append("检测到构建脚本有网络请求，推荐")
        if existing_net == "https":
            https_tags.append("当前配置")
        picked_net = ui.select(
            "选择编译阶段网络策略（--build-network）",
            [
                Option(
                    "none",
                    "断网编译" + (f"（{'；'.join(none_tags)}）" if none_tags else ""),
                    "最严格隔离，适合纯前端项目",
                ),
                Option(
                    "https",
                    "受控 HTTPS 联网编译"
                    + (f"（{'；'.join(https_tags)}）" if https_tags else ""),
                    "仅放行 443 与 DNS、禁回环（编译期需拉公开远程配置时选用）",
                ),
            ],
            default=1 if default_https else 0,
            allow_cancel=True,
        )
        if picked_net is None:
            raise KeyboardInterrupt
        build_network = picked_net

    # 8. 自动出码监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if existing else []
    watch = list(args.watch) if args.watch else existing_watch
    if not args.watch:
        ws_dirs = _repo_workspace_dirs(repo_path)
        watch_candidates = _detect_watch_candidates(repo_path, existing_watch)
        if len(watch_candidates) > 1:
            if ws_dirs and not existing_watch:
                ui.note(
                    "检测到多模块仓库：如需修改后端/文档时不重复触发小程序出码，可选按目录过滤。"
                )
            mode = ui.select(
                "设置自动出码触发范围（--watch）",
                [
                    Option(
                        "all",
                        "所有修复均触发自动出码（默认，最稳妥）",
                        "任何修复提交都会触发，不用担心漏构",
                    ),
                    Option(
                        "filter",
                        "仅改动指定目录时自动出码（适合前后端同仓 Monorepo）",
                        "手动生成仍随时可用",
                    ),
                ],
                default=1 if existing_watch else 0,
                allow_cancel=True,
            )
            if mode is None:
                raise KeyboardInterrupt
            if mode == "filter":
                ws_set = set(ws_dirs)
                default_watch = existing_watch or ws_dirs
                watch_opts = [
                    Option(
                        p,
                        p,
                        "workspace 子包（推荐）" if p in ws_set else "",
                    )
                    for p in watch_candidates
                ]
                picked_watch = ui.multiselect(
                    "选择监听路径前缀（空格勾选，回车确认）",
                    watch_opts,
                    defaults=default_watch,
                    allow_cancel=True,
                )
                if picked_watch is None:
                    raise KeyboardInterrupt
                watch = picked_watch
            else:
                watch = []

    # 9. Node.js 版本检查（仅仓库未声明时才询问兜底版本）
    node_fallback = args.node or (existing["node_fallback"] if existing else "")
    try:
        _, _, ver, origin = wechat.resolve_node(repo_path, node_fallback, project_dir)
        if ui.styled:
            ui.kv(
                "Node.js",
                f"{ver}（{'仓库声明' if origin == 'repo' else '已登记兜底'}）",
                status="ok",
                label_width=10,
            )
    except shared.PreviewError:
        installed = wechat._scoped_nodes()
        if not installed:
            raise RuntimeError("未在固定可信布局内找到已安装的 Node.js") from None
        ver_opts = []
        seen_ver: set[str] = set()
        for ver_tuple, node_bin, _ in installed:
            label = ".".join(map(str, ver_tuple))
            if label not in seen_ver:
                seen_ver.add(label)
                ver_opts.append(Option(label, label, shorten_path(node_bin)))
        picked_node = ui.select(
            "仓库未声明 Node.js 版本，请选择兜底版本（--node）",
            ver_opts,
            default=0,
            allow_cancel=True,
        )
        if picked_node is None:
            raise KeyboardInterrupt
        node_fallback = picked_node

    # 10. 可选正式构建与 robot 池
    prod_script = args.prod_script or (existing["prod_script"] if existing else "")
    prod_dist = (
        args.prod_dist
        if args.prod_script
        else (
            existing["prod_dist"] if existing and existing["prod_dist"] else test_dist
        )
    )
    prod_appid = args.prod_appid or (existing["prod_appid"] if existing else "")
    prod_key = args.prod_key
    robot = args.robot
    if robot == wechat.DEFAULT_ROBOTS and existing and existing["robots"]:
        robot = existing["robots"]
    if ui.confirm("是否同时配置正式构建或自定义 CI robot 池？", default=False):
        raw_robot = ui.text_input(
            f"CI robot 编号或区间（1–30，回车保持 {robot}）：",
            validator=lambda v: (not v) or bool(_valid_robot_spec(v)),
            error_msg="请输入 1–30 的单个编号或区间（如 1-30、21-30、30）。",
        )
        if raw_robot:
            robot = raw_robot
        if ui.confirm("是否登记正式构建（prod）？", default=bool(prod_script)):
            prod_opts = [Option(name, name, cmd) for name, cmd in sorted_scripts[:20]]
            picked_prod = ui.select(
                "选择正式构建脚本（--prod-script）",
                prod_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_prod is None:
                raise KeyboardInterrupt
            prod_script = picked_prod
            prod_dist_raw = ui.text_input(
                f"正式构建产物目录（回车同测试 {prod_dist}）："
            )
            if prod_dist_raw:
                prod_dist = shared.relative_paths([prod_dist_raw], "正式产物路径")[0]
            prod_appid = (
                ui.text_input(
                    f"正式构建 AppID（回车同测试 {test_appid}）：",
                    validator=lambda v: (not v) or bool(wechat.APPID.fullmatch(v)),
                    error_msg="AppID 格式无效：应为 wx 加 16 位小写十六进制。",
                )
                or test_appid
            )
            if prod_appid != test_appid:
                prod_key = _pick_wechat_key(pid, prod_appid, prod_key, ui)
        else:
            prod_script, prod_dist, prod_appid, prod_key = "", "", "", None

    # 11. 汇总确认
    if ui.styled:
        ui.section("登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        if project_dir:
            ui.kv("工程目录", project_dir, label_width=10)
        ui.kv("测试构建", f"{test_script} → {test_dist}", label_width=10)
        ui.kv("测试 AppID", test_appid, label_width=10)
        key_text = (
            shorten_path(test_key)
            if test_key
            else "占位模式（无私钥）"
            if wechat.placeholder()
            else "沿用已托管私钥"
        )
        ui.kv("上传私钥", key_text, label_width=10)
        if restore:
            ui.kv("挂回路径", "、".join(restore), label_width=10)
        elif ui.raw_tty:
            ui.kv("本地配置", "编译时自动只读关联未入库配置文件", label_width=10)
        ui.kv("编译网络", build_network, label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        ui.kv("CI robot", robot, label_width=10)
        if prod_script:
            ui.kv(
                "正式构建",
                f"{prod_script} → {prod_dist} · {prod_appid}",
                label_width=10,
            )
        ui.bar()
    with db.connect() as conn:
        active = wechat.active_runs(conn, pid)
    if active:
        ids = "、".join(str(item["id"]) for item in active)
        decision = ui.select(
            f"存在未结束的微信预览（运行 {ids}），如何继续？",
            [
                Option(
                    "stop_save",
                    f"停止当前微信预览（运行 {ids}）并保存配置",
                    "停止后原二维码不再提供，对应问题按其余端重算复测状态",
                ),
                Option("cancel", "取消，保留现有预览与配置", "不做任何修改"),
            ],
            default=1,
            allow_cancel=True,
        )
        if decision != "stop_save":
            raise KeyboardInterrupt
        stopped = wechat.stop_active(pid, "管理员修改微信预览配置前停止", "管理员")
        if ui.styled:
            ui.ok(f"已停止微信预览（运行 {'、'.join(map(str, stopped))}）")
        else:
            print(f"已停止微信预览（运行 {'、'.join(map(str, stopped))}）")
    elif not ui.confirm("确认保存以上微信小程序预览配置及所选上传私钥？"):
        raise KeyboardInterrupt

    args.project = pid
    args.dir = project_dir
    args.test_script = test_script
    args.test_dist = test_dist
    args.test_appid = test_appid
    args.test_key = test_key
    args.prod_script = prod_script
    args.prod_dist = prod_dist
    args.prod_appid = prod_appid
    args.prod_key = prod_key
    args.robot = robot
    args.node = node_fallback
    args.restore = restore
    args.build_network = build_network
    args.watch = watch
    return args


def _valid_robot_spec(raw: str) -> bool:
    from ..previews import shared, wechat

    try:
        wechat.parse_robots(raw)
        return True
    except shared.PreviewError:
        return False


class _WizardSkipped(Exception):
    """Raised when an optional embedded sub-wizard is skipped by the user."""


def _abort_or_skip(allow_skip: bool) -> None:
    if allow_skip:
        raise _WizardSkipped
    raise KeyboardInterrupt


def _detect_android_packages(repo_path: Path, existing: str) -> list[tuple[str, str]]:
    """Read-only scan for candidate Android applicationId / package names."""
    from ..previews import android

    found: list[tuple[str, str]] = []
    examples: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(pkg: str, source: str) -> None:
        pkg = pkg.strip()
        if not pkg or pkg in seen or not android.PACKAGE_NAME.fullmatch(pkg):
            return
        seen.add(pkg)
        if pkg.lower().startswith(("com.example.", "org.example.")) and pkg != existing:
            examples.append((pkg, f"{source} · 默认示例包名"))
            return
        found.append((pkg, source))

    if existing:
        add(existing, "当前已登记")

    skip_dirs = {
        ".git",
        "node_modules",
        "build",
        "dist",
        ".gradle",
        ".cache",
        ".secrets",
        "unpackage",
    }
    app_id_re = re.compile(r"""applicationId\s*=?\s*['"]([A-Za-z][A-Za-z0-9_.]+)['"]""")
    ns_re = re.compile(r"""namespace\s*=?\s*['"]([A-Za-z][A-Za-z0-9_.]+)['"]""")
    manifest_re = re.compile(r"""package\s*=\s*['"]([A-Za-z][A-Za-z0-9_.]+)['"]""")
    root_resolved = repo_path.resolve()
    scanned = 0
    for root_dir, dirs, fnames in os.walk(repo_path):
        rel_parts = Path(root_dir).relative_to(repo_path).parts
        if len(rel_parts) > 5:
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
        )
        for fname in sorted(fnames):
            if fname not in ("build.gradle", "build.gradle.kts", "AndroidManifest.xml"):
                continue
            path = Path(root_dir) / fname
            if path.is_symlink():
                continue
            try:
                if (
                    not path.resolve().is_relative_to(root_resolved)
                    or path.lstat().st_size > 256 * 1024
                ):
                    continue
                text = path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            scanned += 1
            rel = path.relative_to(repo_path).as_posix()
            if fname.startswith("build.gradle"):
                for m in app_id_re.finditer(text):
                    add(m.group(1), rel)
                for m in ns_re.finditer(text):
                    add(m.group(1), rel)
            else:
                for m in manifest_re.finditer(text):
                    add(m.group(1), rel)
            if scanned >= 40 or len(found) >= 8:
                return (found + examples)[:8]
    return (found + examples)[:8]


def _recent_download_certs() -> list[Path]:
    """Recent .cer/.crt/.pem X.509 certificate files in ~/Downloads."""
    from ..previews import android

    downloads = Path.home() / "Downloads"
    if not downloads.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    try:
        for entry in downloads.iterdir():
            if not entry.is_file() or entry.is_symlink():
                continue
            if entry.suffix.lower() not in (".cer", ".crt", ".pem"):
                continue
            try:
                st = entry.stat()
                if st.st_size > 64 * 1024:
                    continue
                android.fingerprint(entry)
            except (OSError, Exception):
                continue
            candidates.append((st.st_mtime, entry))
    except OSError:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in candidates[:5]]


def _prompt_keystore_password(
    ks_path: Path, alias: str, ui: UI, *, allow_skip: bool = False
) -> str:
    """Prompt for a keystore password once (hidden on real TTYs, never saved)."""
    from ..previews import android, shared

    prompt_text = f"请输入密钥库 {ks_path.name} 的口令（仅提取公开 SHA-256 指纹，不保存；输入 q 取消）："
    while True:
        if ui.raw_tty:
            pw = getpass.getpass(f"{ui.yellow('◆')}  {ui.bold(prompt_text)} ")
        else:
            pw = ui.text_input(prompt_text)
        if pw.strip().lower() in ("q", "quit", "exit"):
            _abort_or_skip(allow_skip)
        if not pw:
            ui.warn("密钥库口令不能为空。")
            continue
        for try_alias in [alias, ""] if alias else [""]:
            try:
                digest, _ = android.keystore_fingerprint(ks_path, pw, try_alias)
                return digest
            except shared.PreviewError as exc:
                last_err = str(exc)
        ui.warn(last_err)


def _pick_android_cert(
    repo_path: Path,
    package_name: str,
    existing_digest: str,
    existing_cert: Path | None,
    existing_hex: str | None,
    ui: UI,
    *,
    allow_skip: bool = False,
) -> tuple[Path | None, str, str]:
    """Interactive selector for Android signing certificate/keystore/fingerprint.

    Returns `(cert_file, cert_sha256, source_kind)`.
    """
    from ..previews import android, shared

    if existing_cert is not None:
        return existing_cert, "", "file"
    if existing_hex:
        return None, existing_hex.strip().lower().replace(":", ""), "hex"

    include_debug = bool(
        ui.raw_tty or os.getenv("BUGPILOT_ANDROID_DEBUG_KEYSTORE", "").strip()
    )
    scan = ui.confirm(
        "允许只读检查项目签名配置和口令、本机 Android 密钥库、APK 与下载目录的证书，提取公开指纹？"
    )
    discovered = (
        android.discover_signing_candidates(
            repo_path, package_name, include_host_debug=include_debug
        )
        if scan
        else []
    )
    ks_prompts: dict[str, tuple[Path, str]] = {}
    options: list[Option] = []
    if existing_digest:
        options.append(
            Option(
                "__keep__",
                f"沿用已登记的签名证书指纹（{existing_digest[:16]}…）",
                "不重新读取证书",
            )
        )
    for idx, cand in enumerate(discovered):
        kind = str(cand.get("kind") or "")
        src = str(cand.get("source") or "keystore")
        if kind == "ready":
            digest = str(cand["cert_sha256"])
            options.append(
                Option(
                    f"ready:{src}:{digest}",
                    f"{cand['subject']}（{digest[:12]}…）",
                    str(cand.get("hint") or ""),
                )
            )
        elif kind == "debug_init":
            options.append(
                Option(
                    "debug_init",
                    str(cand["subject"]),
                    str(cand.get("hint") or ""),
                )
            )
        elif kind == "keystore_prompt":
            key = f"ks:{idx}"
            ks_prompts[key] = (
                Path(str(cand["keystore_path"])),
                str(cand.get("key_alias") or ""),
            )
            options.append(
                Option(key, str(cand["subject"]), str(cand.get("hint") or ""))
            )
    for path in _recent_download_certs() if scan else ():
        options.append(Option(f"file:{path}", path.name, shorten_path(path.parent)))
    options.append(
        Option(
            "__manual__",
            "手动输入证书/密钥库文件路径或 SHA-256 指纹",
            "支持 .cer / .crt / .pem / .jks / .keystore 文件，或 64 位 SHA-256 指纹",
        )
    )
    if allow_skip:
        options.append(
            Option(
                "__skip__",
                "暂跳过 Android 预览登记",
                "稍后可随时运行 bugpilot android set 补齐",
            )
        )

    if len(options) > 1:
        picked = ui.select(
            "选择 Android 签名身份（自动识别本机密钥库/APK/Debug 签名，仅保存 SHA-256 指纹）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None or picked == "__skip__":
            _abort_or_skip(allow_skip)
        if picked == "__keep__":
            return None, "", "keep"
        if picked.startswith("ready:"):
            _, src, digest = picked.split(":", 2)
            return None, digest, src
        if picked == "debug_init":
            if not ui.confirm("确认在本机创建 Android Debug 签名密钥库？"):
                _abort_or_skip(allow_skip)
            ks_path, digest = android.ensure_debug_keystore()
            if ui.styled:
                ui.ok(
                    f"已初始化本机 Android Debug 签名（{shorten_path(ks_path)} · {digest[:12]}…）"
                )
            return None, digest, "debug"
        if picked in ks_prompts:
            ks_path, alias = ks_prompts[picked]
            digest = _prompt_keystore_password(
                ks_path, alias, ui, allow_skip=allow_skip
            )
            return None, digest, "keystore"
        if picked.startswith("file:"):
            candidate = Path(picked[5:])
            try:
                android.fingerprint(candidate)
                return candidate, "", "file"
            except shared.PreviewError as exc:
                ui.warn(str(exc))

    ui.note(
        "仅提取签名证书公开 SHA-256 指纹用于校验 APK，BugPilot 不保存证书、密钥库或口令。"
    )
    while True:
        raw = ui.text_input(
            "请输入签名证书/密钥库文件路径（.cer/.pem/.jks/.keystore）或 SHA-256 指纹（输入 q 取消）："
        )
        if raw.lower() in ("q", "quit", "exit"):
            _abort_or_skip(allow_skip)
        cleaned_hex = raw.strip().lower().replace(":", "")
        if re.fullmatch(r"[0-9a-f]{64}", cleaned_hex):
            return None, cleaned_hex, "hex"
        candidate = _strip_shell_path(raw)
        if candidate.is_file() and candidate.suffix.lower() in (
            ".jks",
            ".keystore",
            ".p12",
        ):
            digest = _prompt_keystore_password(candidate, "", ui, allow_skip=allow_skip)
            return None, digest, "keystore"
        try:
            android.fingerprint(candidate)
            return candidate, "", "file"
        except shared.PreviewError as exc:
            ui.warn(str(exc))


def _gradle_signing_mode(repo_path: Path) -> tuple[bool, bool]:
    """Return `(has_custom_release_signing, release_falls_back_to_debug)`."""
    has_key_props = any(
        (repo_path / rel).is_file()
        for rel in ("android/key.properties", "key.properties")
    )
    texts: list[str] = []
    for rel in (
        "android/app/build.gradle",
        "android/app/build.gradle.kts",
        "app/build.gradle",
        "app/build.gradle.kts",
    ):
        path = repo_path / rel
        if path.is_file() and not path.is_symlink():
            try:
                texts.append(path.read_bytes()[: 256 * 1024].decode("utf-8", "ignore"))
            except OSError:
                pass
    combined = "\n".join(texts)
    release_uses_debug = bool(
        re.search(
            r"release\s*\{[^}]*signingConfigs(?:\.getByName\(\s*[\"']debug[\"']\s*\)|\.debug)",
            combined,
            re.S,
        )
    )
    has_custom = has_key_props or bool(
        re.search(
            r"signingConfigs(?:\.getByName\(\s*[\"']release[\"']\s*\)|\.release)|keystoreProperties",
            combined,
        )
        and has_key_props
    )
    return has_custom, release_uses_debug


def _detect_android_build_commands(
    repo_path: Path, existing_cmd: str, *, cert_source: str = ""
) -> list[tuple[str, str]]:
    """Read-only candidate Android build commands from Flutter, package.json & Gradle wrapper."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(cmd: str, hint: str) -> None:
        cmd = cmd.strip()
        if cmd and cmd not in seen:
            seen.add(cmd)
            found.append((cmd, hint))

    if existing_cmd:
        add(existing_cmd, "当前已登记")

    has_custom_release, release_uses_debug = _gradle_signing_mode(repo_path)
    prefer_debug_build = (
        cert_source == "debug" and not has_custom_release and not release_uses_debug
    )

    if (repo_path / "pubspec.yaml").is_file():
        from .. import inspect_env

        has_fvm = (
            (repo_path / ".fvmrc").is_file()
            or (repo_path / ".fvm" / "fvm_config.json").is_file()
        ) and inspect_env._manager_installed("fvm", Path.home().resolve())
        prefix = "fvm flutter" if has_fvm else "flutter"
        if prefer_debug_build:
            add(
                f"{prefix} build apk --debug --no-pub",
                "Flutter Android Debug 构建（匹配所选本机 Debug 签名，推荐）",
            )
        add(
            f"{prefix} build apk --release --no-pub",
            "Flutter Android Release 构建（推荐，依赖已于前置阶段校验）",
        )
        if not prefer_debug_build:
            add(
                f"{prefix} build apk --debug --no-pub",
                "Flutter Android Debug 构建（使用本机 Debug 签名）",
            )
        if has_fvm:
            add(
                "flutter build apk --release --no-pub",
                "Flutter Android Release 构建（直接调用沙箱匹配 Flutter）",
            )

    pkg_file = repo_path / "package.json"
    if pkg_file.is_file() and not pkg_file.is_symlink():
        try:
            data = json.loads(pkg_file.read_bytes().decode("utf-8"))
            scripts = data.get("scripts") if isinstance(data, dict) else None
            if isinstance(scripts, dict):
                skip_toks = ("verify", "test", "check", "lint", "doctor", "debug")
                for name, script_cmd in sorted(scripts.items()):
                    low = str(name).lower()
                    if (
                        re.fullmatch(r"[a-z0-9_][a-z0-9_:.-]*", low)
                        and isinstance(script_cmd, str)
                        and script_cmd.strip()
                        and any(tok in low for tok in ("android", "apk"))
                        and not any(tok in low for tok in skip_toks)
                    ):
                        add(f"npm run {name}", "package.json 中的构建脚本")
        except (OSError, ValueError):
            pass

    if (repo_path / "gradlew").is_file():
        if prefer_debug_build:
            add(
                "./gradlew assembleDebug",
                "根目录 Gradle Debug 构建（匹配本机 Debug 签名，推荐）",
            )
            add("./gradlew assembleRelease", "根目录 Gradle Release 构建")
        else:
            add("./gradlew assembleRelease", "根目录 Gradle Release 构建")
            add("./gradlew assembleDebug", "根目录 Gradle Debug 构建")
    if (repo_path / "android" / "gradlew").is_file():
        add("./android/gradlew -p android assembleRelease", "android/ 目录 Gradle 构建")
    return found[:12]


def _detect_android_apk_globs(
    repo_path: Path,
    existing_globs: list[str],
    *,
    build_command: str = "",
    cert_source: str = "",
) -> list[tuple[str, str]]:
    """Candidate APK output glob patterns relative to repo root."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(glob_pat: str, hint: str) -> None:
        if glob_pat and glob_pat not in seen:
            seen.add(glob_pat)
            found.append((glob_pat, hint))

    if existing_globs:
        add(existing_globs[0], "当前已登记")
    cmd_low = build_command.lower()
    is_debug_cmd = "--debug" in cmd_low or "assembledebug" in cmd_low
    if (repo_path / "pubspec.yaml").is_file():
        if is_debug_cmd:
            add(
                "build/app/outputs/flutter-apk/app-debug.apk",
                "Flutter Debug APK 默认产物（推荐）",
            )
        add(
            "build/app/outputs/flutter-apk/app-release.apk",
            "Flutter Release APK 默认产物" + ("（推荐）" if not is_debug_cmd else ""),
        )
        if not is_debug_cmd:
            add(
                "build/app/outputs/flutter-apk/app-debug.apk",
                "Flutter Debug APK 默认产物",
            )
        add("build/app/outputs/flutter-apk/*.apk", "Flutter APK 产物目录")
    if (repo_path / "app").is_dir():
        if is_debug_cmd:
            add(
                "app/build/outputs/apk/debug/*.apk",
                "标准 Android Gradle Debug 产物（推荐）",
            )
        add("app/build/outputs/apk/release/*.apk", "标准 Android Gradle Release 产物")
        if not is_debug_cmd and cert_source == "debug":
            add("app/build/outputs/apk/debug/*.apk", "标准 Android Gradle Debug 产物")
        add("app/build/outputs/apk/**/*.apk", "标准 Android Gradle 产物")
    if (repo_path / "android" / "app").is_dir():
        add(
            "android/app/build/outputs/apk/release/*.apk", "android/ 子目录 Gradle 产物"
        )
    add("dist/**/*.apk", "通用 dist 目录 APK 产物")
    add("output/**/*.apk", "通用 output 目录 APK 产物")
    return found


def _ask_build_preview_enable_choice(
    *,
    platform_label: str,
    has_build_cmd: bool,
    single_repo: bool,
    already_enabled: bool,
    already_auto_build: bool,
    already_auto_merge: bool,
    ui: UI,
) -> tuple[bool, bool, bool]:
    """Only request new grants. Existing switches stay unchanged on re-registration."""
    if not ui.raw_tty or (
        already_enabled and (not has_build_cmd or already_auto_build)
    ):
        return False, False, False
    enable = not already_enabled
    if enable and not ui.confirm(
        f"启用 {platform_label} 安装包预览，允许项目成员下载已就绪的安装包？"
    ):
        return False, False, False
    auto_build = (
        has_build_cmd
        and ui.confirm(f"修复后自动执行 {platform_label} 构建命令并生成签名安装包？")
        and _allow_mobile_build(platform_label, ui)
    )
    if already_auto_build and not auto_build:
        ui.note("停用前已开启自动构建，未获重新授权，保留停用状态。")
        return False, False, False
    auto_merge = (
        has_build_cmd
        and single_repo
        and not already_auto_merge
        and ui.confirm(
            "复测确认关闭后，允许将唯一修复提交自动合入本地主分支（不推送）？"
        )
    )
    return enable, auto_build, auto_merge


def _android_set_wizard(
    args: argparse.Namespace,
    ui: UI,
    *,
    embedded_in_init: bool = False,
) -> argparse.Namespace:
    """Interactive arrow-key wizard for `bugpilot android set`."""
    from ..previews import android, shared

    with db.connect() as conn:
        pid = _choose_wizard_project(conn, args.project, ui, label="Android 预览")
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        if len(repos) != 1:
            raise RuntimeError("Android 预览仅支持单仓库项目，多仓库项目不能登记")
        existing = android.config(conn, pid)

    repo_path = Path(repos[0]["path"])
    if ui.styled:
        if embedded_in_init:
            ui.section("配置 Android 安装包预览", f"{pid} · {row['name']}")
        else:
            ui.banner("Android 安装包预览登记向导", f"{pid} · {row['name']}")
            ui.kv(
                "仓库",
                f"{shorten_path(repo_path)} @ {repos[0].get('branch') or '-'}",
                label_width=10,
            )
            ui.bar()

    # 1. 包名（--package）
    package = args.package or ""
    if not package:
        pkg_candidates = _detect_android_packages(
            repo_path, existing["package_name"] if existing else ""
        )
        if pkg_candidates:
            pkg_opts = [Option(name, name, hint) for name, hint in pkg_candidates] + [
                Option("__manual__", "手动输入其他包名", "例如 com.example.app")
            ]
            if embedded_in_init:
                pkg_opts.append(
                    Option("__skip__", "暂跳过 Android 预览登记", "稍后可再配置")
                )
            picked_pkg = ui.select(
                "确认 Android 应用包名（--package / applicationId）",
                pkg_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_pkg is None or picked_pkg == "__skip__":
                _abort_or_skip(embedded_in_init)
            package = "" if picked_pkg == "__manual__" else picked_pkg
        if not package:
            package = ui.text_input(
                "请输入 Android 应用包名（例如 com.example.app）：",
                validator=lambda v: bool(android.PACKAGE_NAME.fullmatch(v)),
                error_msg="包名格式无效：应为至少两段点分标识符，例如 com.example.app。",
            )

    # 2. 签名证书 / 密钥库 / Debug 默认签名
    cert, cert_sha256, cert_source = _pick_android_cert(
        repo_path,
        package,
        existing["cert_sha256"] if existing else "",
        args.cert,
        getattr(args, "cert_sha256", None),
        ui,
        allow_skip=embedded_in_init,
    )

    # 3. 构建配方（可选：自动打包 vs 仅手工上传）
    existing_cmd_list, existing_restore, existing_apk = (
        android.recipe(existing) if existing else ([], [], [])
    )
    existing_cmd = shlex.join(existing_cmd_list) if existing_cmd_list else ""
    build_command = args.build_command
    restore = list(args.restore) if args.restore is not None else None
    apk_globs = list(args.apk) if args.apk is not None else None
    clear_build = bool(args.clear_build)

    if not clear_build and build_command is None:
        cmd_candidates = _detect_android_build_commands(
            repo_path, existing_cmd, cert_source=cert_source
        )
        recipe_opts = [
            Option(
                "configure",
                "配置隔离构建命令（自动打包 APK 另行授权）",
                "自动推荐工程构建命令与 APK 产物路径",
            ),
            Option(
                "upload_only",
                "暂不配置构建命令（仅手工上传已签名 APK）",
                "后续随时可再运行 bugpilot android set 补齐",
            ),
        ]
        if existing_cmd:
            recipe_opts.append(
                Option("clear", "清除现有构建配方", "改为仅手工上传已签名 APK")
            )
        default_recipe = 0 if existing_cmd else 1
        recipe_choice = ui.select(
            "是否配置 Android 自动构建配方？",
            recipe_opts,
            default=default_recipe,
            allow_cancel=True,
        )
        if recipe_choice is None:
            _abort_or_skip(embedded_in_init)
        if recipe_choice == "clear":
            clear_build = True
        elif recipe_choice == "configure":
            cmd_opts = [Option(c, c, h) for c, h in cmd_candidates] + [
                Option(
                    "__manual__", "手动输入构建命令", "例如 ./gradlew assembleRelease"
                )
            ]
            picked_cmd = ui.select(
                "选择 Android 构建命令（--build-command）",
                cmd_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_cmd is None:
                _abort_or_skip(embedded_in_init)
            if picked_cmd == "__manual__":
                build_command = ui.text_input(
                    "请输入在仓库根目录执行的构建命令：",
                    validator=lambda v: bool(v.strip()),
                    error_msg="构建命令不能为空。",
                )
            else:
                build_command = picked_cmd

            if apk_globs is None:
                apk_candidates = _detect_android_apk_globs(
                    repo_path,
                    existing_apk,
                    build_command=build_command or "",
                    cert_source=cert_source,
                )
                apk_opts = [Option(g, g, h) for g, h in apk_candidates] + [
                    Option(
                        "__manual__",
                        "手动输入 APK 产物匹配规则",
                        "支持通配符，须恰好匹配一个文件",
                    )
                ]
                picked_apk = ui.select(
                    "选择 APK 产物路径规则（--apk）",
                    apk_opts,
                    default=0,
                    allow_cancel=True,
                )
                if picked_apk is None:
                    _abort_or_skip(embedded_in_init)
                if picked_apk == "__manual__":
                    while True:
                        raw_apk = ui.text_input(
                            "请输入 APK 产物相对路径规则（如 app/build/outputs/apk/release/*.apk）："
                        )
                        try:
                            apk_globs = shared.relative_paths([raw_apk], "产物规则")
                            break
                        except shared.PreviewError as exc:
                            ui.warn(str(exc))
                else:
                    apk_globs = [picked_apk]

            if restore is None:
                if ui.raw_tty:
                    restore = list(existing_restore) if existing_restore else None
                else:
                    ignored_candidates = _detect_ignored_candidates(
                        repo_path, existing_restore
                    )
                    if ignored_candidates:
                        ui.note(
                            "如果构建命令依赖被 Git 忽略的本地配置或签名目录（如 key.properties、.secrets/android），可在下一步勾选只读挂回。"
                        )
                        need_restore = ui.confirm(
                            "构建前是否需要只读挂回仓库内被 Git 忽略的文件/目录（--restore）？",
                            default=bool(existing_restore),
                        )
                        if need_restore:
                            picked_restore = ui.multiselect(
                                "选择要挂回的被忽略路径（空格勾选，回车确认）",
                                [Option(p, p, "") for p in ignored_candidates],
                                defaults=existing_restore,
                                allow_cancel=True,
                            )
                            if picked_restore is None:
                                _abort_or_skip(embedded_in_init)
                            restore = picked_restore
                        else:
                            restore = []

    # 4. 自动构建监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if existing else []
    watch = list(args.watch) if args.watch is not None else None
    clear_watch = bool(args.clear_watch)
    if (
        not clear_watch
        and watch is None
        and not (
            embedded_in_init
            and not _repo_workspace_dirs(repo_path)
            and not existing_watch
        )
    ):
        ws_dirs = _repo_workspace_dirs(repo_path)
        watch_candidates = _detect_watch_candidates(repo_path, existing_watch)
        if len(watch_candidates) > 1:
            mode = ui.select(
                "设置自动构建触发范围（--watch）",
                [
                    Option(
                        "all",
                        "所有修复均触发自动构建（默认，最稳妥）",
                        "任何修复提交都会触发，不用担心漏构",
                    ),
                    Option(
                        "filter",
                        "仅改动指定目录时自动构建（适合前后端同仓 Monorepo）",
                        "手动构建仍随时可用",
                    ),
                ],
                default=1 if existing_watch else 0,
                allow_cancel=True,
            )
            if mode is None:
                _abort_or_skip(embedded_in_init)
            if mode == "filter":
                ws_set = set(ws_dirs)
                default_watch = existing_watch or ws_dirs
                picked_watch = ui.multiselect(
                    "选择监听路径前缀（空格勾选，回车确认）",
                    [
                        Option(
                            p,
                            p,
                            "workspace 子包（推荐）" if p in ws_set else "",
                        )
                        for p in watch_candidates
                    ],
                    defaults=default_watch,
                    allow_cancel=True,
                )
                if picked_watch is None:
                    _abort_or_skip(embedded_in_init)
                watch = picked_watch
                if not watch and existing_watch:
                    clear_watch = True
            elif existing_watch:
                clear_watch = True

    # 5. 汇总确认
    if ui.styled:
        ui.section("Android 预览登记摘要" if embedded_in_init else "登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        ui.kv("包名", package, label_width=10)
        cert_text = (
            shorten_path(cert)
            if cert
            else f"{cert_sha256[:16]}…（本机 Android Debug 签名）"
            if cert_sha256 and cert_source == "debug"
            else f"{cert_sha256[:16]}…"
            if cert_sha256
            else f"沿用已登记指纹（{existing['cert_sha256'][:16]}…）"
        )
        ui.kv("签名证书", cert_text, label_width=10)
        if clear_build:
            ui.kv("构建配方", "清除（仅手工上传 APK）", label_width=10)
        elif build_command:
            ui.kv("构建命令", build_command, label_width=10)
            if apk_globs:
                ui.kv("产物规则", "、".join(apk_globs), label_width=10)
            if restore:
                ui.kv("挂回路径", "、".join(restore), label_width=10)
            elif ui.raw_tty:
                ui.kv(
                    "本地配置",
                    "编译时自动只读关联未入库签名与配置文件",
                    label_width=10,
                )
        else:
            ui.kv("构建配方", "暂不配置（仅手工上传 APK）", label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        elif clear_watch:
            ui.kv("监听路径", "已清除（所有修复均触发）", label_width=10)
        ui.bar()
    if not ui.confirm("确认保存以上 Android 预览配置？"):
        _abort_or_skip(embedded_in_init)

    has_final_cmd = bool(not clear_build and (build_command or existing_cmd))
    if (
        not embedded_in_init
        and not getattr(args, "enable", False)
        and not getattr(args, "auto_build", False)
    ):
        en, auto_b, auto_m = _ask_build_preview_enable_choice(
            platform_label="Android",
            has_build_cmd=has_final_cmd,
            single_repo=len(repos) == 1,
            already_enabled=bool(existing and existing["enabled"]),
            already_auto_build=bool(existing and existing["auto_build"]),
            already_auto_merge=bool(row["auto_merge"]),
            ui=ui,
        )
        if en:
            args.enable = True
        if auto_b:
            args.auto_build = True
        if auto_m:
            args.enable_auto_merge = True

    args.project = pid
    args.wizard_snapshot = (row["repos"], row["auto_merge"], existing)
    args.package = package
    args.cert = cert
    args.cert_sha256 = cert_sha256 or None
    args.build_command = build_command
    args.restore = restore
    args.apk = apk_globs
    args.clear_build = clear_build
    args.watch = watch
    args.clear_watch = clear_watch
    return args


def _detect_ios_bundle_ids(repo_path: Path, existing: str) -> list[tuple[str, str]]:
    """Read-only scan of Xcode project.pbxproj files for candidate iOS Bundle IDs."""
    from ..previews import ios

    found: list[tuple[str, str]] = []
    examples: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(bid: str, source: str) -> None:
        bid = bid.strip()
        if not bid or bid in seen or not ios.BUNDLE_ID.fullmatch(bid):
            return
        low = bid.lower()
        if low.endswith((".runner.runnertests", ".runnertests", ".tests", ".uitests")):
            return
        seen.add(bid)
        if low.startswith(("com.example.", "org.example.")) and bid != existing:
            examples.append((bid, f"{source} · 默认示例 Bundle ID"))
            return
        found.append((bid, source))

    if existing:
        add(existing, "当前已登记")

    skip_dirs = {
        ".git",
        "node_modules",
        "build",
        "dist",
        "Pods",
        ".dart_tool",
        "DerivedData",
    }
    bid_re = re.compile(
        r"""PRODUCT_BUNDLE_IDENTIFIER\s*=\s*["']?([A-Za-z0-9][A-Za-z0-9.-]+)["']?\s*;"""
    )
    root_resolved = repo_path.resolve()
    scanned = 0
    for root_dir, dirs, fnames in os.walk(repo_path):
        rel_parts = Path(root_dir).relative_to(repo_path).parts
        if len(rel_parts) > 5 or (
            rel_parts and rel_parts[0] in ("macos", "windows", "linux")
        ):
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in skip_dirs and not (Path(root_dir) / d).is_symlink()
        )
        for fname in sorted(fnames):
            if fname != "project.pbxproj":
                continue
            path = Path(root_dir) / fname
            if path.is_symlink():
                continue
            try:
                if (
                    not path.resolve().is_relative_to(root_resolved)
                    or path.lstat().st_size > 2 * 1024 * 1024
                ):
                    continue
                text = path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            scanned += 1
            rel = path.relative_to(repo_path).as_posix()
            for m in bid_re.finditer(text):
                add(m.group(1), rel)
            if scanned >= 12 or len(found) >= 8:
                return (found + examples)[:8]
    return (found + examples)[:8]


def _pick_ios_cert(
    bundle_id: str,
    existing_digest: str,
    existing_cert: Path | None,
    existing_hex: str | None,
    ui: UI,
    *,
    allow_skip: bool = False,
) -> tuple[Path | None, str]:
    """Interactive selector for iOS signing certificate (local Provisioning Profile or .cer)."""
    from ..previews import android, ios, shared

    if existing_cert is not None:
        return existing_cert, ""
    if existing_hex:
        return None, existing_hex.strip().lower()

    options: list[Option] = []
    if existing_digest:
        options.append(
            Option(
                "__keep__",
                f"沿用已登记的签名证书指纹（{existing_digest[:16]}…）",
                "不重新读取证书",
            )
        )
    scan = ui.confirm(
        "允许只读检查本机 iOS 描述文件和下载目录的证书，提取公开签名指纹？"
    )
    discovered_profiles = ios.discover_signing_candidates(bundle_id) if scan else []
    for cand in discovered_profiles:
        digest = str(cand["cert_sha256"])
        method_lbl = ios.EXPORT_METHOD_LABELS.get(
            str(cand["export_method"]), str(cand["export_method"])
        )
        dev_txt = (
            f" · {cand['device_count']} 台设备" if cand.get("device_count") else ""
        )
        exp_txt = f" · 有效至 {cand['expires_at']}" if cand.get("expires_at") else ""
        options.append(
            Option(
                f"hex:{digest}",
                f"{cand['subject']}（{digest[:12]}…）",
                f"{cand['profile_name']} · {method_lbl}{dev_txt}{exp_txt}",
            )
        )
    for path in _recent_download_certs() if scan else ():
        options.append(Option(f"file:{path}", path.name, shorten_path(path.parent)))
    if allow_skip and not discovered_profiles and not existing_digest:
        options.append(
            Option(
                "__skip__",
                "暂跳过 iOS 预览登记",
                "稍后在 Xcode 登录 Apple 开发者账号后运行 bugpilot ios set 即可补齐",
            )
        )
    options.append(
        Option(
            "__manual__",
            "手动输入签名证书文件路径或 64 位 SHA-256 指纹",
            "支持 .cer / .crt / .pem 文件，或 64 位十六进制指纹",
        )
    )
    if allow_skip and (discovered_profiles or existing_digest):
        options.append(
            Option(
                "__skip__",
                "暂跳过 iOS 预览登记",
                "稍后可随时运行 bugpilot ios set 补齐",
            )
        )
    if len(options) > 1:
        picked = ui.select(
            "选择 iOS 签名证书（自动从本机描述文件只读识别，仅保存 SHA-256 指纹）",
            options,
            default=0,
            allow_cancel=True,
        )
        if picked is None or picked == "__skip__":
            _abort_or_skip(allow_skip)
        if picked == "__keep__":
            return None, ""
        if picked.startswith("hex:"):
            return None, picked[4:]
        if picked.startswith("file:"):
            candidate = Path(picked[5:])
            try:
                android.fingerprint(candidate)
                return candidate, ""
            except shared.PreviewError as exc:
                ui.warn(str(exc))

    ui.note("仅记录签名证书 SHA-256 指纹用于校验 IPA，BugPilot 不拷贝私钥或描述文件。")
    while True:
        raw = ui.text_input(
            "请输入证书文件路径（.cer/.crt/.pem）或 64 位 SHA-256 指纹（输入 q 取消）："
        )
        if raw.lower() in ("q", "quit", "exit"):
            _abort_or_skip(allow_skip)
        cleaned_hex = raw.strip().lower().replace(":", "")
        if re.fullmatch(r"[0-9a-f]{64}", cleaned_hex):
            return None, cleaned_hex
        candidate = _strip_shell_path(raw)
        try:
            android.fingerprint(candidate)
            return candidate, ""
        except shared.PreviewError as exc:
            ui.warn(str(exc))


def _detect_ios_build_commands(
    repo_path: Path, existing_cmd: str
) -> list[tuple[str, str]]:
    """Read-only candidate iOS IPA build commands."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(cmd: str, hint: str) -> None:
        cmd = cmd.strip()
        if cmd and cmd not in seen:
            seen.add(cmd)
            found.append((cmd, hint))

    if existing_cmd:
        add(existing_cmd, "当前已登记")

    if (repo_path / "pubspec.yaml").is_file():
        from .. import inspect_env

        has_fvm = (
            (repo_path / ".fvmrc").is_file()
            or (repo_path / ".fvm" / "fvm_config.json").is_file()
        ) and inspect_env._manager_installed("fvm", Path.home().resolve())
        prefix = "fvm flutter" if has_fvm else "flutter"
        add(
            f"{prefix} build ipa --release --no-pub --export-method development",
            "Flutter iOS Development 导出（推荐，适配本机开发描述文件与已登记真机）",
        )
        add(
            f"{prefix} build ipa --release --no-pub --export-method ad-hoc",
            "Flutter iOS Ad Hoc 导出（适配 Ad Hoc 分发描述文件）",
        )
    return found[:10]


def _detect_ios_ipa_globs(
    repo_path: Path, existing_globs: list[str]
) -> list[tuple[str, str]]:
    """Candidate IPA output glob patterns relative to repo root."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(glob_pat: str, hint: str) -> None:
        if glob_pat and glob_pat not in seen:
            seen.add(glob_pat)
            found.append((glob_pat, hint))

    if existing_globs:
        add(existing_globs[0], "当前已登记")
    if (repo_path / "pubspec.yaml").is_file():
        add("build/ios/ipa/*.ipa", "Flutter build ipa 默认产物（推荐）")
    add("build/**/*.ipa", "通用 build 目录 IPA 产物")
    add("dist/**/*.ipa", "通用 dist 目录 IPA 产物")
    return found


def _ios_set_wizard(
    args: argparse.Namespace,
    ui: UI,
    *,
    embedded_in_init: bool = False,
) -> argparse.Namespace:
    """Interactive arrow-key wizard for `bugpilot ios set`."""
    from ..previews import ios, shared

    with db.connect() as conn:
        pid = _choose_wizard_project(conn, args.project, ui, label="iOS 预览")
        row = projects.find(conn, pid)
        repos = json.loads(row["repos"])
        if len(repos) != 1:
            raise RuntimeError("iOS 预览仅支持单仓库项目，多仓库项目不能登记")
        existing = ios.config(conn, pid)
        is_cfg = ios.is_configured(existing)

    repo_path = Path(repos[0]["path"])
    if ui.styled:
        if embedded_in_init:
            ui.section("配置 iOS 安装包预览", f"{pid} · {row['name']}")
        else:
            ui.banner("iOS 安装包预览登记向导", f"{pid} · {row['name']}")
            ui.kv(
                "仓库",
                f"{shorten_path(repo_path)} @ {repos[0].get('branch') or '-'}",
                label_width=10,
            )
            ui.bar()

    # 1. Bundle ID（--bundle-id）
    bundle_id = getattr(args, "bundle_id", None) or ""
    if not bundle_id:
        bid_candidates = _detect_ios_bundle_ids(
            repo_path, existing["package_name"] if is_cfg else ""
        )
        if bid_candidates:
            bid_opts = [Option(name, name, hint) for name, hint in bid_candidates] + [
                Option("__manual__", "手动输入其他 Bundle ID", "例如 com.example.app")
            ]
            if embedded_in_init:
                bid_opts.append(
                    Option("__skip__", "暂跳过 iOS 预览登记", "稍后可再配置")
                )
            picked_bid = ui.select(
                "确认 iOS 应用 Bundle ID（--bundle-id / CFBundleIdentifier）",
                bid_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_bid is None or picked_bid == "__skip__":
                _abort_or_skip(embedded_in_init)
            bundle_id = "" if picked_bid == "__manual__" else picked_bid
        if not bundle_id:
            bundle_id = ui.text_input(
                "请输入 iOS 应用 Bundle ID（例如 com.example.app）：",
                validator=lambda v: bool(ios.BUNDLE_ID.fullmatch(v)),
                error_msg="Bundle ID 格式无效：应为至少两段点分标识符，例如 com.example.app。",
            )

    # 2. 签名证书（本机描述文件自动识别 / .cer 文件 / 64 位 SHA-256）
    cert, cert_sha256 = _pick_ios_cert(
        bundle_id,
        existing["cert_sha256"] if is_cfg else "",
        args.cert,
        getattr(args, "cert_sha256", None),
        ui,
        allow_skip=embedded_in_init,
    )

    # 3. 构建配方（可选：自动打包 vs 仅手工上传）
    existing_cmd_list, existing_restore, existing_ipa = (
        ios.recipe(existing) if is_cfg else ([], [], [])
    )
    existing_cmd = shlex.join(existing_cmd_list) if existing_cmd_list else ""
    build_command = args.build_command
    restore = list(args.restore) if args.restore is not None else None
    ipa_globs = list(args.ipa) if args.ipa is not None else None
    clear_build = bool(args.clear_build)

    if not clear_build and build_command is None:
        cmd_candidates = _detect_ios_build_commands(repo_path, existing_cmd)
        recipe_opts = [
            Option(
                "configure",
                "配置隔离构建命令（自动打包 IPA 另行授权）",
                "需要提供构建命令与 IPA 产物规则",
            ),
            Option(
                "upload_only",
                "暂不配置构建命令（仅手工上传已签名 IPA）",
                "后续随时可再运行 bugpilot ios set 补齐",
            ),
        ]
        if existing_cmd:
            recipe_opts.append(
                Option("clear", "清除现有构建配方", "改为仅手工上传已签名 IPA")
            )
        default_recipe = 0 if existing_cmd else 1
        recipe_choice = ui.select(
            "是否配置 iOS 自动构建配方？",
            recipe_opts,
            default=default_recipe,
            allow_cancel=True,
        )
        if recipe_choice is None:
            _abort_or_skip(embedded_in_init)
        if recipe_choice == "clear":
            clear_build = True
        elif recipe_choice == "configure":
            cmd_opts = [Option(c, c, h) for c, h in cmd_candidates] + [
                Option(
                    "__manual__",
                    "手动输入构建命令",
                    "须导出 Development / Ad Hoc / Enterprise 签名的 .ipa",
                )
            ]
            picked_cmd = ui.select(
                "选择 iOS 构建命令（--build-command）",
                cmd_opts,
                default=0,
                allow_cancel=True,
            )
            if picked_cmd is None:
                _abort_or_skip(embedded_in_init)
            if picked_cmd == "__manual__":
                build_command = ui.text_input(
                    "请输入在仓库根目录执行的构建命令：",
                    validator=lambda v: bool(v.strip()),
                    error_msg="构建命令不能为空。",
                )
            else:
                build_command = picked_cmd

            if ipa_globs is None:
                ipa_candidates = _detect_ios_ipa_globs(repo_path, existing_ipa)
                ipa_opts = [Option(g, g, h) for g, h in ipa_candidates] + [
                    Option(
                        "__manual__",
                        "手动输入 IPA 产物匹配规则",
                        "支持通配符，须恰好匹配一个文件",
                    )
                ]
                picked_ipa = ui.select(
                    "选择 IPA 产物路径规则（--ipa）",
                    ipa_opts,
                    default=0,
                    allow_cancel=True,
                )
                if picked_ipa is None:
                    _abort_or_skip(embedded_in_init)
                if picked_ipa == "__manual__":
                    while True:
                        raw_ipa = ui.text_input(
                            "请输入 IPA 产物相对路径规则（如 build/ios/ipa/*.ipa）："
                        )
                        try:
                            ipa_globs = shared.relative_paths([raw_ipa], "产物规则")
                            break
                        except shared.PreviewError as exc:
                            ui.warn(str(exc))
                else:
                    ipa_globs = [picked_ipa]

            if restore is None:
                if ui.raw_tty:
                    restore = list(existing_restore) if existing_restore else None
                else:
                    ignored_candidates = _detect_ignored_candidates(
                        repo_path, existing_restore
                    )
                    if ignored_candidates:
                        need_restore = ui.confirm(
                            "构建前是否需要只读挂回仓库内被 Git 忽略的配置文件（--restore）？",
                            default=bool(existing_restore),
                        )
                        if need_restore:
                            picked_restore = ui.multiselect(
                                "选择要挂回的被忽略路径（空格勾选，回车确认）",
                                [Option(p, p, "") for p in ignored_candidates],
                                defaults=existing_restore,
                                allow_cancel=True,
                            )
                            if picked_restore is None:
                                _abort_or_skip(embedded_in_init)
                            restore = picked_restore
                        else:
                            restore = []

    # 4. 自动构建监听路径（--watch）
    existing_watch = shared.listed_json(existing["watch"]) if is_cfg else []
    watch = list(args.watch) if args.watch is not None else None
    clear_watch = bool(args.clear_watch)
    if (
        not clear_watch
        and watch is None
        and not (
            embedded_in_init
            and not _repo_workspace_dirs(repo_path)
            and not existing_watch
        )
    ):
        ws_dirs = _repo_workspace_dirs(repo_path)
        watch_candidates = _detect_watch_candidates(repo_path, existing_watch)
        if len(watch_candidates) > 1:
            mode = ui.select(
                "设置自动构建触发范围（--watch）",
                [
                    Option(
                        "all",
                        "所有修复均触发自动构建（默认，最稳妥）",
                        "任何修复提交都会触发，不用担心漏构",
                    ),
                    Option(
                        "filter",
                        "仅改动指定目录时自动构建（适合前后端同仓 Monorepo）",
                        "手动构建仍随时可用",
                    ),
                ],
                default=1 if existing_watch else 0,
                allow_cancel=True,
            )
            if mode is None:
                _abort_or_skip(embedded_in_init)
            if mode == "filter":
                ws_set = set(ws_dirs)
                default_watch = existing_watch or ws_dirs
                picked_watch = ui.multiselect(
                    "选择监听路径前缀（空格勾选，回车确认）",
                    [
                        Option(
                            p,
                            p,
                            "workspace 子包（推荐）" if p in ws_set else "",
                        )
                        for p in watch_candidates
                    ],
                    defaults=default_watch,
                    allow_cancel=True,
                )
                if picked_watch is None:
                    _abort_or_skip(embedded_in_init)
                watch = picked_watch
                if not watch and existing_watch:
                    clear_watch = True
            elif existing_watch:
                clear_watch = True

    # 5. 汇总确认
    if ui.styled:
        ui.section("iOS 预览登记摘要" if embedded_in_init else "登记摘要")
        ui.kv("项目", f"{pid} · {row['name']}", label_width=10)
        ui.kv("Bundle ID", bundle_id, label_width=10)
        cert_text = (
            shorten_path(cert)
            if cert
            else f"{cert_sha256[:16]}…"
            if cert_sha256
            else f"沿用已登记指纹（{existing['cert_sha256'][:16]}…）"
        )
        ui.kv("签名证书", cert_text, label_width=10)
        if clear_build:
            ui.kv("构建配方", "清除（仅手工上传 IPA）", label_width=10)
        elif build_command:
            ui.kv("构建命令", build_command, label_width=10)
            if ipa_globs:
                ui.kv("产物规则", "、".join(ipa_globs), label_width=10)
            if restore:
                ui.kv("挂回路径", "、".join(restore), label_width=10)
            elif ui.raw_tty:
                ui.kv("本地配置", "编译时自动只读关联未入库配置文件", label_width=10)
        else:
            ui.kv("构建配方", "暂不配置（仅手工上传 IPA）", label_width=10)
        if watch:
            ui.kv("监听路径", "、".join(watch), label_width=10)
        elif clear_watch:
            ui.kv("监听路径", "已清除（所有修复均触发）", label_width=10)
        ui.bar()
    if not ui.confirm("确认保存以上 iOS 预览配置？"):
        _abort_or_skip(embedded_in_init)

    has_final_cmd = bool(not clear_build and (build_command or existing_cmd))
    if (
        not embedded_in_init
        and not getattr(args, "enable", False)
        and not getattr(args, "auto_build", False)
    ):
        en, auto_b, auto_m = _ask_build_preview_enable_choice(
            platform_label="iOS",
            has_build_cmd=has_final_cmd,
            single_repo=len(repos) == 1,
            already_enabled=bool(is_cfg and existing["enabled"]),
            already_auto_build=bool(is_cfg and existing["auto_build"]),
            already_auto_merge=bool(row["auto_merge"]),
            ui=ui,
        )
        if en:
            args.enable = True
        if auto_b:
            args.auto_build = True
        if auto_m:
            args.enable_auto_merge = True

    args.project = pid
    args.wizard_snapshot = (row["repos"], row["auto_merge"], existing)
    args.bundle_id = bundle_id
    args.cert = cert
    args.cert_sha256 = cert_sha256 or None
    args.build_command = build_command
    args.restore = restore
    args.ipa = ipa_globs
    args.clear_build = clear_build
    args.watch = watch
    args.clear_watch = clear_watch
    return args


def _launch_preview_menu(pid: str, ui: UI) -> int:
    """Interactive submenu to view or configure WeChat / Android / iOS / Static previews."""
    action = ui.select(
        "构建预览操作",
        [
            Option(
                "status",
                "查看项目的微信 / Android / iOS 预览状态",
                "只读查看登记与工具就绪状态",
            ),
            Option(
                "wechat_set",
                "交互式登记微信小程序预览 (wechat set)",
                "自动识别构建脚本、产物目录与 AppID",
            ),
            Option(
                "android_set",
                "交互式登记 Android 安装包预览 (android set)",
                "自动识别包名、证书与构建配方",
            ),
            Option(
                "ios_set",
                "交互式登记 iOS 安装包预览 (ios set)",
                "自动识别 Bundle ID、本机签名证书与 IPA 构建配方",
            ),
            Option(
                "static",
                "查看或启用本机静态网页预览 (static-preview)",
                "适用于单仓 Vue / Vite 前端项目",
            ),
        ],
        default=0,
        allow_cancel=True,
    )
    if action is None:
        return 0
    if action == "status":
        return _show_preview_status(pid, ui)
    from ..previews.shared import PreviewError

    if action == "wechat_set":
        from ..previews.wechat import DEFAULT_ROBOTS, run_cli

        wizard_args = argparse.Namespace(
            cmd="wechat",
            wechat="set",
            project=pid,
            test_script="",
            test_dist="dist/build/mp-weixin",
            test_appid="",
            test_key=None,
            prod_script="",
            prod_dist="dist/build/mp-weixin",
            prod_appid="",
            prod_key=None,
            robot=DEFAULT_ROBOTS,
            node="",
            dir="",
            restore=[],
            build_network="none",
            watch=[],
            no_input=False,
        )
        wizard_args = _wechat_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "android_set":
        from ..previews.android import run_cli

        wizard_args = argparse.Namespace(
            cmd="android",
            android="set",
            project=pid,
            package=None,
            cert=None,
            cert_sha256=None,
            build_command=None,
            restore=None,
            apk=None,
            clear_build=False,
            watch=None,
            clear_watch=False,
            enable=False,
            auto_build=False,
            enable_auto_merge=False,
        )
        wizard_args = _android_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "ios_set":
        from ..previews.ios import run_cli

        wizard_args = argparse.Namespace(
            cmd="ios",
            ios="set",
            project=pid,
            bundle_id=None,
            cert=None,
            cert_sha256=None,
            build_command=None,
            restore=None,
            ipa=None,
            clear_build=False,
            watch=None,
            clear_watch=False,
            enable=False,
            auto_build=False,
            enable_auto_merge=False,
        )
        wizard_args = _ios_set_wizard(wizard_args, ui)
        try:
            return run_cli(wizard_args)
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
    if action == "static":
        from ..previews.static import configure

        static_act = ui.select(
            "网页静态预览操作",
            [
                Option("show", "查看当前网页静态预览状态", ""),
                Option(
                    "set",
                    "配置或更新网页静态预览（交互向导）",
                    "支持纯静态 HTML、build.sh、Vue / React / Vite / Astro 等",
                ),
                Option("enable", "启用网页静态预览", ""),
                Option("disable", "停用网页静态预览", ""),
            ],
            default=0,
            allow_cancel=True,
        )
        if static_act is None:
            return 0
        try:
            if static_act == "set":
                with db.connect() as conn:
                    info = db.project(conn, projects.find(conn, pid))
                if len(info.repos) != 1:
                    raise PreviewError("静态预览仅支持单仓库项目")
                result = _static_preview_set_wizard(pid, Path(info.repos[0].path), ui)
            else:
                result = configure(static_act, pid)
        except _WizardSkipped:
            return 0
        except PreviewError as exc:
            raise RuntimeError(str(exc)) from None
        _render_static_preview(result, ui, as_json=False)
        return 0
    return 0


def _static_preview_set_wizard(
    pid: str,
    root: Path,
    ui: UI,
    *,
    embedded_in_init: bool = False,
) -> dict:
    """Interactive wizard for registering Web static preview (direct HTML / script / Node)."""
    from ..previews import static as static_preview

    current = static_preview.configure("show", pid)
    if current["configured"] and not ui.confirm(
        "已有静态预览配方，是否重新配置？保存新配方时需重新选择访问范围、联网与自动构建权限。"
    ):
        return current
    detected = static_preview.detect_recipe(root)
    unsupported_node_lock = bool(
        detected
        and detected["mode"] == "node"
        and not detected.get("node_lock_supported", True)
    )
    if detected:
        summary_parts = [detected["label"]]
        if detected["dir"] != ".":
            summary_parts.append(f"目录 {detected['dir']}")
        if detected["mode"] == "node":
            summary_parts.append(f"npm run {detected['script']} → {detected['dist']}")
        elif detected["mode"] == "script":
            summary_parts.append(f"./{detected['script']} → {detected['dist']}")
        else:
            summary_parts.append(f"直出目录 {detected['dist']}")
        ui.ok("自动识别到网页静态预览配方：" + " · ".join(summary_parts))
        if unsupported_node_lock:
            lock_label = {
                "none": "未检测到 package-lock.json",
                "npm": "锁文件或包管理器声明不符合要求",
            }.get(detected.get("lock"), f"检测到 {detected.get('lock')} 锁文件")
            ui.warn(
                f"{lock_label}。Node 模式要求使用 npm 且只有 package-lock.json 一种锁文件。"
                "可选「自定义」登记本地打包脚本，或按 Esc 暂跳过。"
            )
    else:
        ui.note("未自动识别到标准静态网页入口，可手动选择构建模式与产物目录。")

    use_detected = False
    if detected:
        choice = ui.select(
            "确认网页静态预览构建方式",
            [
                Option(
                    "recommended",
                    f"使用推荐配方（{detected['label']}）",
                    f"模式 {detected['mode']} · 目录 {detected['dir']} · 产物 {detected['dist']}",
                ),
                Option(
                    "custom",
                    "自定义构建模式、脚本或产物目录",
                    "适合非标准目录、pnpm/yarn 自定义打包脚本等",
                ),
            ],
            default=1 if unsupported_node_lock else 0,
            allow_cancel=True,
        )
        if choice is None:
            raise _WizardSkipped()
        use_detected = choice == "recommended"

    if use_detected and detected:
        chosen_mode = detected["mode"]
        chosen_dir = detected["dir"]
        chosen_script = detected["script"]
        chosen_dist = detected["dist"]
        chosen_spa = bool(detected["spa"])
    else:
        mode_default = (
            {"direct": 0, "script": 1, "node": 2}.get(detected["mode"], 0)
            if detected
            else 0
        )
        chosen_mode = ui.select(
            "选择网页静态预览构建模式",
            [
                Option(
                    "direct",
                    "纯静态直出（免构建）",
                    "直接托管含 index.html 的静态目录，无需 Node 或打包脚本",
                ),
                Option(
                    "script",
                    "本地打包脚本（如 build.sh）",
                    "断网沙箱内执行仓内打包脚本并托管输出目录",
                ),
                Option(
                    "node",
                    "Node.js 前端构建（Vue / React / Vite / Astro 等）",
                    "按 package-lock.json 隔离安装依赖并执行 npm run <script>",
                ),
            ],
            default=mode_default,
            allow_cancel=True,
        )
        if chosen_mode is None:
            raise _WizardSkipped()
        default_dir = detected["dir"] if detected else "."
        chosen_dir = ui.text_input(
            "前端工程相对仓库根目录路径",
            default=default_dir,
            placeholder=". 或 web",
            allow_cancel=True,
        )
        if chosen_dir is None:
            raise _WizardSkipped()
        chosen_dir = chosen_dir.strip() or "."
        if chosen_mode == "direct":
            chosen_script = ""
            default_dist = (
                detected["dist"] if detected and detected["mode"] == "direct" else "."
            )
            chosen_dist = ui.text_input(
                "要托管的静态目录（相对工程目录）",
                default=default_dist,
                placeholder=". 或 public",
                allow_cancel=True,
            )
            if chosen_dist is None:
                raise _WizardSkipped()
            chosen_dist = chosen_dist.strip() or "."
            chosen_spa = False
        elif chosen_mode == "script":
            default_script = (
                detected["script"]
                if detected and detected["mode"] == "script"
                else "build.sh"
            )
            chosen_script = ui.text_input(
                "仓内打包脚本路径（相对工程目录）",
                default=default_script,
                placeholder="build.sh",
                allow_cancel=True,
            )
            if chosen_script is None:
                raise _WizardSkipped()
            default_dist = (
                detected["dist"]
                if detected and detected["mode"] == "script"
                else "dist"
            )
            chosen_dist = ui.text_input(
                "打包输出产物目录（相对工程目录，须含 index.html）",
                default=default_dist,
                placeholder="dist/sites 或 dist",
                allow_cancel=True,
            )
            if chosen_dist is None:
                raise _WizardSkipped()
            chosen_spa = ui.confirm(
                "这是单页应用（SPA，找不到路径时回退到 index.html）吗？",
                default=False,
            )
        else:
            default_script = (
                detected["script"]
                if detected and detected["mode"] == "node"
                else "build"
            )
            chosen_script = ui.text_input(
                "package.json 中的构建脚本名",
                default=default_script,
                placeholder="build",
                allow_cancel=True,
            )
            if chosen_script is None:
                raise _WizardSkipped()
            default_dist = (
                detected["dist"] if detected and detected["mode"] == "node" else "dist"
            )
            chosen_dist = ui.text_input(
                "构建产物输出目录（相对工程目录，须含 index.html）",
                default=default_dist,
                placeholder="dist 或 build 或 out",
                allow_cancel=True,
            )
            if chosen_dist is None:
                raise _WizardSkipped()
            chosen_spa = ui.confirm(
                "这是单页应用（SPA，前端路由回退到 index.html）吗？",
                default=bool(detected["spa"]) if detected else True,
            )

    has_lan = bool(db.lan_ip())
    access_opts = [
        Option(
            "lan",
            "局域网 HTTPS（支持本机和手机扫码复测）",
            f"https://{db.lan_ip()}:<随机端口> · 复用 BugPilot 局域网证书，项目成员可见"
            if has_lan
            else "当前未检测到局域网 IPv4，可改选仅本机回环",
            disabled=not has_lan,
        ),
        Option(
            "loopback",
            "仅本机回环（127.0.0.1 HTTP）",
            "仅限当前这台 Mac 的管理员本机打开，不向局域网暴露",
        ),
    ]
    chosen_access = ui.select(
        "选择网页预览访问范围",
        access_opts,
        default=1,
        allow_cancel=True,
    )
    if chosen_access is None:
        raise _WizardSkipped()

    install_network = "none"
    if chosen_mode == "node" and ui.confirm(
        "允许安装依赖时通过受控 HTTPS 下载锁定的 npm 包？"
    ):
        install_network = "https"
    if chosen_mode != "direct":
        command = f"npm run {chosen_script}" if chosen_mode == "node" else chosen_script
        ui.note(f"网页预览将在断网沙箱内执行仓库命令：{command}")
    enabled = ui.confirm("登记后启用网页静态预览，允许管理员手动启动预览？")
    auto_preview = (
        enabled
        and not embedded_in_init
        and ui.confirm("修复完成后自动构建并启动网页预览？")
    )

    watch: list[str] | None = None
    if chosen_dir != ".":
        if ui.confirm(
            f"仅当修复改动命中 {chosen_dir}/ 目录时才自动触发网页预览？（推荐，避免后端改动触发前端重建）",
            default=False,
        ):
            watch = [chosen_dir]

    if not ui.confirm(
        f"确认保存静态预览配方（目录 {chosen_dir}，产物 {chosen_dist}，访问范围 {chosen_access}）？"
    ):
        raise _WizardSkipped()
    result = static_preview.configure(
        "set",
        pid,
        expected=(root, current),
        mode=chosen_mode,
        project_dir=chosen_dir,
        script=chosen_script,
        dist=chosen_dist,
        install_network=install_network,
        build_network="none",
        access=chosen_access,
        spa=chosen_spa,
        csp_mode="standard",
        watch=watch,
        enable=enabled,
        auto_preview=auto_preview,
    )
    ui.ok(
        f"已登记{'并启用' if enabled else ''}网页静态预览（{chosen_mode} · 产物 {chosen_dist} · "
        f"{'局域网 HTTPS' if chosen_access == 'lan' else '仅本机 127.0.0.1'}）"
    )
    return result


def _list_all_projects(conn: sqlite3.Connection) -> list[Project]:
    return [
        db.project(conn, row)
        for row in conn.execute("SELECT * FROM projects ORDER BY id")
    ]


def _pick_project(
    conn: sqlite3.Connection, ui: UI, title: str = "选择要操作的项目"
) -> Project | None:
    items = _list_all_projects(conn)
    if not items:
        return None
    options: list[Option] = []
    for info in items:
        lamp = ui.lamp("启用", "green") if info.enabled else ui.lamp("暂停", "dim")
        access = "LAN+外网" if info.access == "both" else "仅局域网"
        pending = info.counts.get("pending", 0)
        extra = f" · 待处理 {pending}" if pending else ""
        options.append(
            Option(info.id, f"{info.id}  {info.name}", f"{lamp} · {access}{extra}")
        )
    chosen = ui.select(title, options, allow_cancel=True)
    if chosen is None:
        return None
    return next((p for p in items if p.id == chosen), None)


def _render_static_preview(result: dict, ui: UI, *, as_json: bool) -> None:
    if as_json or not ui.styled:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    pid = result.get("project_id", "")
    configured = bool(result.get("configured"))
    enabled = bool(result.get("enabled"))
    eligible = bool(result.get("eligible"))
    ui.banner("静态预览配置", pid)
    if not configured:
        state_lamp = ui.lamp("未登记", "dim")
    elif eligible:
        state_lamp = ui.lamp("已启用 · 就绪", "green")
    elif enabled:
        state_lamp = ui.lamp("已启用 · 有阻塞", "yellow")
    else:
        state_lamp = ui.lamp("已登记 · 未启用", "dim")
    ui.kv("状态", state_lamp, label_width=10)
    if result.get("repo_name") or result.get("repo"):
        repo_label = result.get("repo_name") or ""
        repo_path = shorten_path(result.get("repo", "")) if result.get("repo") else ""
        text = f"{repo_label}  {ui.dim(repo_path)}".strip()
        ui.kv("仓库", text, label_width=10)
    if configured:
        mode_labels = {
            "direct": "纯静态直出（免构建）",
            "script": "本地打包脚本",
            "node": "Node.js 前端构建",
        }
        mode = result.get("mode", "")
        if mode:
            ui.kv("构建模式", mode_labels.get(mode, mode), label_width=10)
        if result.get("dir") and result.get("dir") != ".":
            ui.kv("工程目录", result["dir"], label_width=10)
        if result.get("script"):
            script_text = (
                f"npm run {result['script']}" if mode == "node" else result["script"]
            )
            ui.kv("构建脚本", script_text, label_width=10)
        if result.get("dist"):
            ui.kv("产物目录", result["dist"], label_width=10)
        access = result.get("access", "loopback")
        ui.kv(
            "访问范围",
            "局域网 HTTPS（支持手机扫码）"
            if access == "lan"
            else "仅本机 127.0.0.1 HTTP",
            label_width=10,
        )
        ui.kv(
            "自动预览",
            ui.green("已开启（修复后自动构建）")
            if result.get("auto_preview")
            else ui.dim("未开启（管理员手动启动）"),
            label_width=10,
        )
        if result.get("watch"):
            ui.kv("监听路径", ", ".join(result["watch"]), label_width=10)
    if result.get("updated_at"):
        ui.kv("更新时间", result["updated_at"].replace("T", " ")[:19], label_width=10)
    for reason in result.get("reasons", []):
        ui.warn(reason)
    ui.end()


def _try_current_project(conn: sqlite3.Connection) -> Project | None:
    try:
        return db.project(conn, projects.find(conn, None))
    except ValueError:
        return None
