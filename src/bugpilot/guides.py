"""Managed repository development guides, fallback toolchains and sandbox smoke checks.

Managed guides live in BugPilot's local SQLite (`repo_guides`), leaving registered
business repositories strictly read-only. Whenever a repository's registered main
branch already tracks a standard guide file (`AGENTS.override.md`, `AGENTS.md`,
`CLAUDE.md` or `.github/copilot-instructions.md`), the repository's own baseline
guide takes precedence and the managed guide stays dormant.
"""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import db, detect, host, isolation, projects, repair, runlog

MAX_GUIDE_CHARS = repair.MAX_GUIDE_CHARS
DEFAULT_VERIFY_TIMEOUT = 300
MAX_VERIFY_TIMEOUT = 900
_VERIFY_MAX_FILES = 30_000
_VERIFY_MAX_FILE_BYTES = 32 * 1024 * 1024
_VERIFY_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_VERIFY_CAPTURE_LIMIT = 8 * 1024 * 1024
_VERIFY_TAIL_BYTES = 32 * 1024

SUPPORTED_TOOLS: tuple[str, ...] = (
    "node",
    "python",
    "java",
    "gradle",
    "maven",
    "flutter",
    "go",
)
_JAVA_TAG = re.compile(rf"{detect._VERSION}(?:-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)?\Z")
_INSTALL_HINTS: dict[str, str] = {
    "node": 'N_PREFIX="$HOME/.n" n download <版本>',
    "python": "pyenv install <版本>",
    "java": 'source "$HOME/.sdkman/bin/sdkman-init.sh" && sdk install java <完整标识>',
    "gradle": 'source "$HOME/.sdkman/bin/sdkman-init.sh" && sdk install gradle <版本>',
    "maven": 'source "$HOME/.sdkman/bin/sdkman-init.sh" && sdk install maven <版本>',
    "flutter": "fvm install <版本>",
    "go": 'source "$HOME/.gvm/scripts/gvm" && gvm install go<版本> -B',
}


def _install_hint_for(tool: str, home: Path) -> str:
    from . import inspect_env

    default_mgr = {
        "node": "n",
        "python": "pyenv",
        "java": "sdkman",
        "gradle": "sdkman",
        "maven": "sdkman",
        "flutter": "fvm",
        "go": "gvm",
    }.get(tool, "")
    chosen = inspect_env._preferred_manager(default_mgr, home) if default_mgr else ""
    alt_hints = {
        ("node", "fnm"): "fnm install <版本>",
        ("node", "nvm"): 'source "$HOME/.nvm/nvm.sh" && nvm install <版本>',
        ("node", "volta"): "volta fetch node@<版本>",
        ("node", "mise"): "mise install node@<版本>",
        ("node", "asdf"): "asdf install nodejs <版本>",
        ("python", "uv"): "uv python install <版本>",
        ("python", "mise"): "mise install python@<版本>",
        ("python", "asdf"): "asdf install python <版本>",
        ("java", "mise"): "mise install java@<版本>",
        ("java", "asdf"): "asdf install java <完整标识>",
        ("gradle", "mise"): "mise install gradle@<版本>",
        ("gradle", "asdf"): "asdf install gradle <版本>",
        ("maven", "mise"): "mise install maven@<版本>",
        ("maven", "asdf"): "asdf install maven <版本>",
        ("flutter", "mise"): "mise install flutter@<版本>",
        ("flutter", "asdf"): "asdf install flutter <版本>",
        ("go", "mise"): "mise install go@<版本>",
        ("go", "asdf"): "asdf install golang <版本>",
    }
    return alt_hints.get((tool, chosen)) or _INSTALL_HINTS[tool]


PLAYWRIGHT_INSTALL_CMD = (
    "npm install --global playwright && playwright install chromium"
)


def _format_ver(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def validate_content(raw: str) -> str:
    """Validate UTF-8 guide text against size, control-char and credential checks."""
    if not isinstance(raw, str):
        raise ValueError("开发规范必须是 UTF-8 文本")
    text = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ValueError("开发规范内容不能为空；如需清除请运行 bugpilot guide remove")
    if "\x00" in text or any(ord(ch) < 32 and ch not in ("\n", "\t") for ch in text):
        raise ValueError("开发规范包含不支持的控制字符")
    if len(text) > MAX_GUIDE_CHARS:
        raise ValueError(
            f"开发规范超过 {MAX_GUIDE_CHARS} 字符上限（当前 {len(text)} 字符），请精简后重试"
        )
    for index, line in enumerate(text.splitlines(), 1):
        if runlog.contains_credential(line):
            raise ValueError(
                f"开发规范第 {index} 行包含疑似凭据或键值赋值示例（如 API_KEY=...）；"
                "请仅保留配置变量名、移除赋值符号与示例值后重试"
            )
    if runlog.contains_credential(text):
        raise ValueError("开发规范包含疑似凭据，请移除敏感内容后重试")
    return text + "\n"


def parse_toolchains_json(raw: str) -> dict[str, str]:
    try:
        parsed = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in parsed.items()
        if k in SUPPORTED_TOOLS and isinstance(v, str) and v.strip()
    }


def resolve_toolchain_executable(
    tool: str, spec: str, repo_root: Path
) -> tuple[str, Path] | None:
    """Resolve an installed trusted SDK matching `tool=spec` outside `repo_root`."""
    key = tool.strip().lower()
    value = spec.strip()
    if key == "go":
        value = value.removeprefix("go")
    elif key != "java":
        value = value.removeprefix("v")
    if key not in SUPPORTED_TOOLS or not value:
        return None

    plan = detect._Plan(repo_root)
    if key == "java":
        if not _JAVA_TAG.fullmatch(value):
            return None
        tags = (value,) if "-" in value else ()
        numeric = value.split("-", 1)[0]
        test = detect._prefix(numeric)
        for ver, exe, _ in detect.installed_java(plan, tags):
            if test(ver):
                return _format_ver(ver), exe
        return None

    if not re.fullmatch(detect._VERSION, value):
        return None
    test = detect._prefix(value)
    if key == "node":
        prefix = Path(os.environ.get("N_PREFIX") or plan.home / ".n")
        for ver, exe, scope in detect.installed_nodes(prefer=prefix):
            if (
                not (scope.is_relative_to(repo_root) or repo_root.is_relative_to(scope))
                and plan.tool(exe, scope)
                and test(ver)
            ):
                return _format_ver(ver), exe
        return None
    if key == "python":
        for ver, exe, _ in detect.installed_pythons(plan, [test]):
            if test(ver):
                return _format_ver(ver), exe
        return None
    if key == "go":
        for ver, exe, _ in detect.installed_go(plan):
            if test(ver):
                return _format_ver(ver), exe
        return None
    if key == "flutter":
        for ver, exe, _ in detect.installed_flutter(plan, []):
            if test(ver):
                return _format_ver(ver), exe
        return None
    if key == "gradle":
        for ver, exe, _ in detect.installed_gradle(plan):
            if test(ver):
                return _format_ver(ver), exe
        return None
    if key == "maven":
        for ver, exe, _ in detect.installed_maven(plan):
            if test(ver):
                return _format_ver(ver), exe
        return None
    return None


def validate_toolchains(
    updates: dict[str, str], repo_root: Path, existing: dict[str, str] | None = None
) -> dict[str, str]:
    """Merge and validate fallback toolchain specs against trusted local installations."""
    merged = dict(existing or {})
    for raw_tool, raw_ver in updates.items():
        tool = raw_tool.strip().lower()
        if tool not in SUPPORTED_TOOLS:
            supported = "、".join(SUPPORTED_TOOLS)
            raise ValueError(f"不支持的工具名称 {raw_tool}（可选：{supported}）")
        ver = raw_ver.strip()
        if not ver:
            merged.pop(tool, None)
            continue
        cleaned = (
            ver.removeprefix("go")
            if tool == "go"
            else (ver if tool == "java" else ver.removeprefix("v"))
        )
        valid_syntax = (
            bool(_JAVA_TAG.fullmatch(cleaned))
            if tool == "java"
            else bool(re.fullmatch(detect._VERSION, cleaned))
        )
        if not valid_syntax:
            raise ValueError(f"工具 {tool} 的版本格式无效：{raw_ver}")
        if resolve_toolchain_executable(tool, cleaned, repo_root) is None:
            hint = _install_hint_for(tool, Path.home().resolve())
            raise ValueError(
                f"本机受信任目录中未找到满足 {tool}={cleaned} 的已安装版本（参考：{hint}）"
            )
        merged[tool] = cleaned
    return merged


def _git_bytes(
    repo_root: Path, *args: str, limit: int = 4 * 1024 * 1024
) -> bytes | None:
    git = next(
        (
            tool
            for folder in detect._HOST_BIN
            if (tool := detect._host_tool(Path(folder) / "git", "git"))
        ),
        None,
    )
    if not git:
        return None
    try:
        proc = subprocess.run(
            [
                str(git[0]),
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "protocol.allow=never",
                "-C",
                str(repo_root),
                *args,
            ],
            env={
                "PATH": os.pathsep.join(detect._SYSTEM),
                "LC_ALL": "C",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_TERMINAL_PROMPT": "0",
            },
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or len(proc.stdout) > limit:
        return None
    return proc.stdout


def _safe_worktree_file(path: Path, root: Path) -> bool:
    try:
        mode = path.lstat().st_mode
        return stat.S_ISREG(mode) and path.resolve(strict=True).is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def inspect_repo_guides(
    repo_root: Path,
    branch: str,
    *,
    guide_dir: str = ".",
    registered_paths: tuple[str, ...] = (),
    managed_content: str = "",
    managed_updated_at: str = "",
    toolchains: dict[str, str] | None = None,
) -> dict:
    """Compare baseline-tracked guides, working-tree guides and BugPilot managed guide."""
    candidates = repair.guide_candidate_paths(guide_dir, registered_paths)
    working_tree_files = [
        rel for rel in candidates if _safe_worktree_file(repo_root / rel, repo_root)
    ]
    tracked_candidates: list[str] = []
    usable_baseline_files: list[str] = []
    sizes = {}
    notes: list[str] = []

    if branch and not branch.startswith("-"):
        ref = f"refs/heads/{branch}"
        listing = _git_bytes(repo_root, "ls-tree", "-r", "-z", "--end-of-options", ref)
        if listing is not None:
            tracked_set = {
                entry.partition(b"\t")[2].decode("utf-8", "replace")
                for entry in listing.split(b"\0")
                if entry.startswith((b"100644 blob ", b"100755 blob "))
            }
            for rel in candidates:
                if rel not in tracked_set:
                    continue
                tracked_candidates.append(rel)
                blob = _git_bytes(
                    repo_root,
                    "show",
                    f"{ref}:{rel}",
                    limit=repair._MAX_FILE + 1024,
                )
                text, reason = repair.guide_text(blob)
                if text:
                    usable_baseline_files.append(rel)
                    sizes[rel] = len(text)
                    if rel in working_tree_files and blob is not None:
                        try:
                            local_bytes = (repo_root / rel).read_bytes()
                            if local_bytes != blob:
                                notes.append(
                                    f"工作区对 {rel} 有尚未合入主分支 {branch} 的修改，隔离修复将读取主分支已提交版本"
                                )
                        except OSError:
                            pass
                else:
                    notes.append(f"主分支 {branch} 上的 {rel} {reason}")

    uncommitted_files = [
        rel for rel in working_tree_files if rel not in tracked_candidates
    ]
    has_managed = bool(managed_content.strip())
    managed = repair.managed_guide_text(managed_content)
    if has_managed and not managed:
        notes.append("托管规范内容无效，修复时将跳过，请重新登记")
    if usable_baseline_files:
        effective_source = "repository"
        if managed:
            notes.append(
                f"主分支 {branch} 已包含规范（{'、'.join(usable_baseline_files)}），"
                "BugPilot 内部规范已自动休眠（可运行 bugpilot guide export 对比或 remove 清理）"
            )
    elif managed:
        effective_source = "managed"
        sizes["AGENTS.md"] = len(managed)
    else:
        effective_source = "none"
        if uncommitted_files and branch:
            notes.append(
                f"工作区存在 {'、'.join(uncommitted_files)}，但尚未提交至主分支 {branch}，隔离修复不可见"
            )

    for path, length in sizes.items():
        if length > MAX_GUIDE_CHARS:
            notes.append(
                f"{path} 超过 {MAX_GUIDE_CHARS} 字符，单份规范将截断，修复时需补读原文件"
            )
    return {
        "guide_sizes": sizes,
        "effective_source": effective_source,
        "ready": effective_source != "none",
        "baseline_branch": branch,
        "baseline_files": usable_baseline_files,
        "working_tree_files": working_tree_files,
        "uncommitted_files": uncommitted_files,
        "managed_configured": has_managed,
        "managed_active": effective_source == "managed",
        "managed_length": len(managed_content),
        "managed_updated_at": managed_updated_at if has_managed else "",
        "toolchains": dict(toolchains or {}),
        "notes": notes,
    }


def load_for_project(
    conn: sqlite3.Connection, pid: str
) -> dict[str, dict[str, object]]:
    """Return `{repo_path: {'content': str, 'toolchains': dict, 'updated_at': str}}`."""
    try:
        rows = conn.execute(
            "SELECT repo_path, content, toolchains, updated_at FROM repo_guides "
            "WHERE project_id=? ORDER BY repo_path",
            (pid,),
        ).fetchall()
    except sqlite3.OperationalError:
        # Read-only inspection against an older unmigrated database file.
        return {}
    return {
        row["repo_path"]: {
            "content": row["content"] or "",
            "toolchains": parse_toolchains_json(row["toolchains"]),
            "updated_at": row["updated_at"] or "",
        }
        for row in rows
    }


def select_project_repos(row: sqlite3.Row, selector: str | None = None) -> list[dict]:
    """Select all or one repository entry of a registered project by name or path."""
    repos = json.loads(row["repos"])
    if not selector:
        return repos
    needle = selector.strip()
    resolved_needle: str | None = None
    try:
        candidate = Path(needle).expanduser()
        if candidate.exists():
            resolved_needle = str(candidate.resolve())
    except OSError:
        resolved_needle = None
    matched = [
        repo
        for repo in repos
        if repo["name"] == needle
        or repo["name"].casefold() == needle.casefold()
        or repo["path"] == needle
        or (resolved_needle is not None and repo["path"] == resolved_needle)
    ]
    if not matched:
        names = "、".join(r["name"] for r in repos)
        raise ValueError(
            f"项目 {row['id']} 中未找到匹配的仓库 {selector}（已关联：{names}）"
        )
    return matched


def _guide_snapshot(
    row: sqlite3.Row, repo: dict, stored: dict, *, commit: str | None = None
) -> str:
    """Bind a wizard decision to the checkout, registered settings and existing guide."""
    root = Path(repo["path"])
    if commit is None:
        oid = _git_bytes(
            root,
            "rev-parse",
            "--verify",
            "--end-of-options",
            "refs/heads/" + repo["branch"] + "^{commit}",
        )
        commit = oid.decode("ascii").strip() if oid else ""
    return db.digest(
        json.dumps(
            [
                projects.registration_snapshot(root, root, [row]),
                stored.get(repo["path"]),
                commit,
            ],
            sort_keys=True,
        )
    )


def save_repo_guide(
    pid: str,
    *,
    repo_selector: str | None = None,
    content: str | None = None,
    toolchain_updates: dict[str, str] | None = None,
    clear_toolchains: bool = False,
    expected: str | None = None,
) -> dict:
    """Validate and persist a managed guide and/or fallback toolchains for one repository."""
    if content is None and not toolchain_updates and not clear_toolchains:
        raise ValueError(
            "请通过 --stdin / --file 提供规范内容，或通过 --toolchain 指定工具版本"
        )

    validated_text = validate_content(content) if content is not None else None
    with db.connect() as conn:
        row = projects.find(conn, pid)
        actual_pid = row["id"]
        selected = select_project_repos(row, repo_selector)
        if len(selected) != 1:
            names = "、".join(r["name"] for r in selected)
            raise ValueError(f"多仓库项目请用 --repo 指定目标仓库（可选：{names}）")
        target = selected[0]
        repo_path = target["path"]
        repo_root = Path(repo_path)
        existing_map = load_for_project(conn, actual_pid)
        before = _guide_snapshot(row, target, existing_map)
        if expected is not None and before != expected:
            raise ValueError("项目、主分支或托管规范已变化，未保存，请重新确认")
        current = existing_map.get(
            repo_path, {"content": "", "toolchains": {}, "updated_at": ""}
        )

    base_toolchains = {} if clear_toolchains else dict(current["toolchains"])  # type: ignore[arg-type]
    new_toolchains = (
        validate_toolchains(toolchain_updates or {}, repo_root, base_toolchains)
        if (toolchain_updates or clear_toolchains)
        else base_toolchains
    )
    new_content = (
        validated_text if validated_text is not None else str(current["content"])
    )
    stamp = db.now()

    with db.connect(write=True) as conn:
        row = projects.find(conn, actual_pid)
        current_paths = {r["path"] for r in json.loads(row["repos"])}
        if repo_path not in current_paths:
            raise ValueError("目标仓库已不再关联该项目，请刷新后重试")
        if _guide_snapshot(row, target, load_for_project(conn, actual_pid)) != before:
            raise ValueError("项目、主分支或托管规范已变化，未保存，请重新确认")
        if not new_content and not new_toolchains:
            conn.execute(
                "DELETE FROM repo_guides WHERE project_id=? AND repo_path=?",
                (actual_pid, repo_path),
            )
        else:
            conn.execute(
                "INSERT INTO repo_guides(project_id, repo_path, content, toolchains, updated_at) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(project_id, repo_path) DO UPDATE SET "
                "content=excluded.content, toolchains=excluded.toolchains, updated_at=excluded.updated_at",
                (
                    actual_pid,
                    repo_path,
                    new_content,
                    json.dumps(new_toolchains, ensure_ascii=False, sort_keys=True),
                    stamp,
                ),
            )
    return project_guides_report(actual_pid, repo_selector=target["name"])


def remove_repo_guide(
    pid: str,
    *,
    repo_selector: str | None = None,
    keep_toolchains: bool = False,
) -> dict:
    """Remove managed guide (and optionally toolchains) for the selected repository."""
    with db.connect(write=True) as conn:
        row = projects.find(conn, pid)
        actual_pid = row["id"]
        selected = select_project_repos(row, repo_selector)
        if len(selected) != 1 and repo_selector is not None:
            raise ValueError("未找到唯一匹配的关联仓库")
        for repo in selected:
            repo_path = repo["path"]
            if keep_toolchains:
                existing = conn.execute(
                    "SELECT toolchains FROM repo_guides WHERE project_id=? AND repo_path=?",
                    (actual_pid, repo_path),
                ).fetchone()
                tc = parse_toolchains_json(existing["toolchains"]) if existing else {}
                if tc:
                    conn.execute(
                        "UPDATE repo_guides SET content='', updated_at=? "
                        "WHERE project_id=? AND repo_path=?",
                        (db.now(), actual_pid, repo_path),
                    )
                    continue
            conn.execute(
                "DELETE FROM repo_guides WHERE project_id=? AND repo_path=?",
                (actual_pid, repo_path),
            )
    return project_guides_report(actual_pid, repo_selector=repo_selector)


def project_guides_report(
    pid: str | None, *, repo_selector: str | None = None, for_wizard: bool = False
) -> dict:
    """Inspect effective guide status across a project's repositories."""
    with db.connect() as conn:
        row = projects.find(conn, pid)
        actual_pid = row["id"]
        selected = {repo["path"] for repo in select_project_repos(row, repo_selector)}
        stored = load_for_project(conn, actual_pid)

    items = []
    # The repair budget covers the project, even when the CLI shows only one repo.
    for repo in select_project_repos(row):
        repo_path = repo["path"]
        entry = stored.get(
            repo_path, {"content": "", "toolchains": {}, "updated_at": ""}
        )
        content = str(entry["content"])
        snapshot = (
            _guide_snapshot(row, repo, stored)
            if for_wizard and repo_path in selected
            else None
        )
        info = inspect_repo_guides(
            Path(repo_path),
            repo.get("branch", ""),
            guide_dir=repo.get("guide_dir") or ".",
            registered_paths=tuple(repo.get("guides") or []),
            managed_content=content,
            managed_updated_at=str(entry["updated_at"]),
            toolchains=dict(entry["toolchains"]),  # type: ignore[arg-type]
        )
        items.append(
            {
                "name": repo["name"],
                "path": repo_path,
                "stack": repo.get("stack", ""),
                "guide_dir": repo.get("guide_dir") or ".",
                **info,
                "managed_content": content,
                **({"snapshot": snapshot} if for_wizard else {}),
            }
        )
    limits = repair.guide_plan([item["guide_sizes"] for item in items])
    for item, plan in zip(items, limits):
        sizes = item["guide_sizes"]
        status = repair.guide_status(item["effective_source"], sizes, plan)
        item["guide_status"] = status
        if status["source"] == "managed" and (status["truncated"] or status["omitted"]):
            item["ready"] = False
            item["notes"].append(
                "多仓规范总预算不足，托管规范无法完整提供，请缩短规范，否则涉及该仓库的修复须转人工"
            )
            continue
        for path in status["truncated"]:
            if plan[path] < min(sizes[path], MAX_GUIDE_CHARS):
                item["notes"].append(
                    f"{path} 受多仓规范总预算限制，预计截断到 {plan[path]} 字符，修复时需补读原文件"
                )
        if status["omitted"]:
            item["notes"].append(
                f"以下规范超出本轮自动输入预算，修复时需补读：{'、'.join(status['omitted'])}"
            )
    return {
        "ok": True,
        "project_id": actual_pid,
        "project_name": row["name"],
        "repositories": [item for item in items if item["path"] in selected],
    }


def probe_playwright(home: Path | None = None) -> dict[str, object]:
    """Read-only filesystem check for sandbox-accessible Playwright and Chromium."""
    resolved_home = (home or Path.home()).expanduser().resolve()
    pkg_found = False
    for folder in isolation._global_node_modules().split(os.pathsep):
        if not folder:
            continue
        base = Path(folder)
        for pkg in ("playwright", "playwright-core"):
            manifest = base / pkg / "package.json"
            try:
                if (
                    manifest.is_file()
                    and not manifest.is_symlink()
                    and manifest.resolve(strict=True).is_relative_to(base.resolve())
                ):
                    pkg_found = True
                    break
            except (OSError, RuntimeError):
                continue
        if pkg_found:
            break

    browsers_dir = resolved_home / host.PLAYWRIGHT_CACHE
    chromium_found = False
    try:
        if browsers_dir.is_dir() and not browsers_dir.is_symlink():
            canonical = browsers_dir.resolve(strict=True)
            if canonical == browsers_dir:
                for child in browsers_dir.iterdir():
                    if (
                        not child.is_symlink()
                        and child.is_dir()
                        and (
                            child.name.startswith("chromium-")
                            or child.name.startswith("chromium_headless_shell-")
                        )
                    ):
                        chromium_found = True
                        break
    except (OSError, RuntimeError):
        chromium_found = False

    return {
        "ready": pkg_found and chromium_found,
        "package_installed": pkg_found,
        "chromium_installed": chromium_found,
        "browsers_path": str(browsers_dir),
        "install_cmd": host.playwright_install_hint(resolved_home),
    }


def _is_watch_script(script_body: str) -> bool:
    low = script_body.lower()
    if any(
        tok in low
        for tok in ("--watch", " -w ", "vite dev", "next dev", "nuxt dev", "nodemon")
    ):
        return True
    if low.strip() in ("vite", "nuxt", "next"):
        return True
    return False


def detect_validation_commands(
    repo_root: Path, stacks: list[dict]
) -> list[tuple[str, str]]:
    """Read-only detection of single-shot (non-watch) test & check commands for `init`."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(cmd: str, hint: str) -> None:
        cleaned = cmd.strip()
        if cleaned and cleaned not in seen and not runlog.contains_credential(cleaned):
            seen.add(cleaned)
            candidates.append((cleaned, hint))

    stack_names = {str(item.get("stack") or "") for item in stacks}

    # 1. Flutter / Dart
    if (stack_names & {"flutter", "dart"}) or (repo_root / "pubspec.yaml").is_file():
        from . import inspect_env

        has_fvm_pin = (repo_root / ".fvmrc").is_file() or (
            repo_root / ".fvm" / "fvm_config.json"
        ).is_file()
        has_fvm_cli = inspect_env._manager_installed("fvm", Path.home().resolve())
        fl = "fvm flutter" if (has_fvm_pin and has_fvm_cli) else "flutter"
        test_dir = repo_root / "test"
        has_dart_tests = False
        if test_dir.is_dir() and not test_dir.is_symlink():
            try:
                has_dart_tests = any(
                    not p.is_symlink() and p.is_file()
                    for p in test_dir.rglob("*_test.dart")
                )
            except OSError:
                has_dart_tests = False
        if has_dart_tests:
            add(
                f"{fl} pub get && {fl} analyze && {fl} test",
                "依赖拉取 + Dart/Flutter 静态分析 + 单元测试（推荐）",
            )
            add(
                f"{fl} pub get && {fl} test",
                "依赖拉取 + Flutter 单元测试（跳过存量静态分析警告）",
            )
        add(
            f"{fl} pub get && {fl} analyze",
            "依赖拉取 + Dart/Flutter 静态代码检查"
            + ("（推荐）" if not has_dart_tests else ""),
        )

    # 2. Node / Web / uni-app
    js_items = [
        item
        for item in stacks
        if item.get("ecosystem") == "node"
        or item.get("stack")
        in {"vue", "react", "nuxt", "nextjs", "svelte", "astro", "uni-app", "node"}
    ]
    for item in js_items[:2]:
        subdir = str(item.get("subdir") or ".")
        base = repo_root if subdir in ("", ".") else repo_root / subdir
        pkg_file = base / "package.json"
        if not pkg_file.is_file() or pkg_file.is_symlink():
            continue
        try:
            pkg = json.loads(pkg_file.read_bytes().decode("utf-8", "replace"))
        except (OSError, ValueError):
            continue
        raw_scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
        if not isinstance(raw_scripts, dict):
            continue
        scripts = {
            str(k): str(v).strip()
            for k, v in raw_scripts.items()
            if isinstance(k, str) and isinstance(v, str) and str(v).strip()
        }
        pkg_mgr = str(pkg.get("packageManager") or "").strip().lower()
        has_pnpm = (
            (base / "pnpm-lock.yaml").is_file()
            or (repo_root / "pnpm-lock.yaml").is_file()
            or pkg_mgr.startswith("pnpm@")
        )
        has_yarn = not has_pnpm and (
            (base / "yarn.lock").is_file()
            or (repo_root / "yarn.lock").is_file()
            or pkg_mgr.startswith("yarn@")
        )
        has_bun = (
            not has_pnpm
            and not has_yarn
            and (
                (base / "bun.lock").is_file()
                or (base / "bun.lockb").is_file()
                or (repo_root / "bun.lock").is_file()
                or (repo_root / "bun.lockb").is_file()
                or pkg_mgr.startswith("bun@")
            )
        )
        if has_pnpm:
            has_lock = (base / "pnpm-lock.yaml").is_file() or (
                repo_root / "pnpm-lock.yaml"
            ).is_file()
            install_cmd = (
                "pnpm install --frozen-lockfile" if has_lock else "pnpm install"
            )
            pm_bin = "pnpm"
            test_cmd = "pnpm test"
            vitest_cmd = "pnpm exec vitest run"
        elif has_yarn:
            has_lock = (base / "yarn.lock").is_file() or (
                repo_root / "yarn.lock"
            ).is_file()
            install_cmd = (
                "yarn install --frozen-lockfile" if has_lock else "yarn install"
            )
            pm_bin = "yarn"
            test_cmd = "yarn test"
            vitest_cmd = "yarn vitest run"
        elif has_bun:
            has_lock = any(
                (d / name).is_file()
                for d in (base, repo_root)
                for name in ("bun.lock", "bun.lockb")
            )
            install_cmd = "bun install --frozen-lockfile" if has_lock else "bun install"
            pm_bin = "bun"
            test_cmd = "bun test"
            vitest_cmd = "bun x vitest run"
        else:
            has_npm_lock = (base / "package-lock.json").is_file() or (
                repo_root / "package-lock.json"
            ).is_file()
            install_cmd = (
                "npm ci" if has_npm_lock else "npm install --no-audit --no-fund"
            )
            pm_bin = "npm"
            test_cmd = "npm test"
            vitest_cmd = "npx vitest run"

        prefix = "" if subdir in ("", ".") else f"cd {shlex.quote(subdir)} && "
        steps: list[str] = [install_cmd]
        if "check" in scripts and not _is_watch_script(scripts["check"]):
            steps.append(f"{pm_bin} run check")
        else:
            for key in ("typecheck", "type-check", "lint"):
                if key in scripts and not _is_watch_script(scripts[key]):
                    steps.append(f"{pm_bin} run {key}")
            if "test" in scripts and "no test specified" not in scripts["test"].lower():
                t_body = scripts["test"]
                if t_body.strip() == "vitest":
                    steps.append(vitest_cmd)
                elif not _is_watch_script(t_body):
                    steps.append(test_cmd)
        if "build" in scripts and not _is_watch_script(scripts["build"]):
            steps.append(f"{pm_bin} run build")
        elif item.get("stack") == "uni-app":
            mp_script = next(
                (
                    k
                    for k, v in scripts.items()
                    if "mp-weixin" in k.lower()
                    and "build" in k.lower()
                    and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*", k)
                    and not _is_watch_script(v)
                ),
                "",
            )
            if mp_script:
                steps.append(f"{pm_bin} run {mp_script}")
        if len(steps) > 1:
            loc_hint = "" if subdir in ("", ".") else f"（{subdir}）"
            add(
                prefix + " && ".join(steps),
                f"Node 前端/工程依赖安装与检查构建{loc_hint}（推荐）",
            )

    # 3. Python
    if "python" in stack_names:
        interpreter = next(
            (
                Path(item["matched_executable"]).name
                for item in stacks
                if item.get("stack") == "python" and item.get("matched_executable")
            ),
            "python",
        )
        has_tests_dir = (repo_root / "tests").is_dir() or (repo_root / "test").is_dir()
        py_texts = ""
        for fname in ("pyproject.toml", "requirements.txt", "requirements-dev.txt"):
            fpath = repo_root / fname
            if fpath.is_file() and not fpath.is_symlink():
                try:
                    py_texts += fpath.read_bytes()[:65536].decode("utf-8", "ignore")
                except OSError:
                    pass
        prefix = ""
        if sys.platform == "linux" and (repo_root / "requirements.txt").is_file():
            constraints = (
                " -c requirements.lock"
                if (repo_root / "requirements.lock").is_file()
                else ""
            )
            prefix = (
                f"{interpreter} -m venv .venv && .venv/bin/python -m pip install "
                f"--no-index --only-binary=:all: -r requirements.txt{constraints} && .venv/bin/python -m "
            )
        if "pytest" in py_texts.lower():
            add(prefix + "pytest -q", "运行 Pytest 自动化测试（推荐）")
        elif has_tests_dir:
            add(
                (prefix or f"{interpreter} -m ") + "unittest discover",
                "运行 Python 标准库 unittest 测试（推荐）",
            )
        add(f"{interpreter} -m compileall -q .", "Python 全仓字节码语法检查")

    # 4. Go
    if "go" in stack_names:
        add("go test ./...", "Go 全包编译与单元测试（推荐）")

    # 5. JVM / Native Android
    if stack_names & {"android", "java-gradle"}:
        gw = "./gradlew" if (repo_root / "gradlew").is_file() else "gradle"
        add(f"{gw} test", "Gradle 单元测试（推荐）")
        if "android" in stack_names:
            add(f"{gw} assembleDebug", "Android Debug 编译校验")
    elif "java-maven" in stack_names:
        add("mvn -B test", "Maven 单元测试（推荐）")

    # 6. Swift Package
    if "swift" in stack_names and (repo_root / "Package.swift").is_file():
        add("swift test", "Swift Package 编译与测试")

    return candidates[:6]


def generate_default_guide(
    repo_root: Path,
    stacks: list[dict],
    verify_command: str = "",
    *,
    verified: bool = False,
    custom: bool = False,
) -> str:
    """Build a safe, concise Simplified Chinese managed guide tailored to detected stacks."""
    if verify_command.strip():
        verify_command = validate_verify_command(verify_command)
    stack_labels: list[str] = []
    for item in stacks:
        name = str(item.get("stack") or "")
        sub = str(item.get("subdir") or ".")
        if not name:
            continue
        label = name if sub in ("", ".") else f"{name}（{sub}）"
        if label not in stack_labels:
            stack_labels.append(label)

    safe_dir_re = re.compile(r"^[A-Za-z0-9_.-]{1,32}\Z")
    skip_dirs = {
        ".git",
        ".github",
        ".vscode",
        ".idea",
        ".dart_tool",
        ".fvm",
        ".gradle",
        ".venv",
        "venv",
        "node_modules",
        "build",
        "dist",
        "Pods",
        "coverage",
    }
    top_dirs: list[str] = []
    try:
        for entry in sorted(repo_root.iterdir()):
            if (
                entry.is_dir()
                and not entry.is_symlink()
                and entry.name not in skip_dirs
                and not entry.name.startswith(".")
                and safe_dir_re.fullmatch(entry.name)
            ):
                top_dirs.append(f"`{entry.name}/`")
                if len(top_dirs) >= 10:
                    break
    except OSError:
        pass

    stack_names = {str(item.get("stack") or "") for item in stacks}
    lines = [
        "# 项目开发与修复规范（BugPilot 托管）",
        "",
        "## 工程结构与技术栈",
        f"- 识别技术栈：{'、'.join(stack_labels) if stack_labels else '通用 Git 工程'}",
    ]
    if top_dirs:
        lines.append(f"- 顶层主要目录：{'、'.join(top_dirs)}")

    lines.extend(
        [
            "",
            "## 隔离工作树自动化验证",
            "- 修复完成后必须在当前隔离工作树内执行单次非交互（non-watch）验证，严禁启动常驻监听进程。",
            "- 若当前工作树或子目录已预克隆依赖目录（如 `node_modules/` 已存在），请直接跳过 `npm ci` / `pnpm install` / `yarn install` 安装前缀、仅运行后续检查与测试命令，避免清空已克隆依赖。",
        ]
    )
    source = "用户指定" if custom else "自动推荐"
    if verify_command.strip() and verified:
        lines.extend(
            [
                f"- 标准自动化验证命令（{source}，登记时在主分支沙箱实测通过）",
                "  ```sh",
                f"  {verify_command.strip()}",
                "  ```",
            ]
        )
    else:
        if verify_command.strip():
            candidate = json.dumps(verify_command.strip(), ensure_ascii=False)
            lines.append(
                f"- {source}的候选命令未验证通过，仅供排查，不要直接执行。{candidate}"
            )
        lines.append(
            "- 请按仓库清单运行非交互语法检查、静态分析与单元测试，并在报告中如实记录。"
        )

    lines.extend(
        [
            "",
            "## 修复约束与转人工边界",
            "- 遵循仓库既有架构、命名风格与目录分层，做最小必要改动，先定位根因与复现测试再修改代码。",
        ]
    )
    if stack_names & {"flutter", "android", "swift", "uni-app"}:
        lines.append(
            "- 构建控制面保护：为确保修复后可自动隔离打包预览（Android APK / iOS IPA / 小程序预览），"
            "请勿修改依赖声明、锁文件（`pubspec.lock`、`package-lock.json`）、"
            "Gradle 构建脚本、`Podfile`、`Info.plist`、`*.entitlements` 或 Xcode 工程签名配置；"
            "仅当问题明确要求修改应用版本号时，允许改动 `pubspec.yaml` 或 `package.json` 的顶层 `version` 字段"
            "（勿改锁文件及其他字段；Flutter 修改 `version: x.y.z+N` 且未指定新构建号时须保留原 `+N` 或按要求递增，切勿丢失 `+N`）；"
            "若问题确实需要升级第三方依赖或调整原生权限与签名配置，请勿强改，直接调用 `bugpilot_report` 报 `manual` 并写明变更建议。"
        )
    else:
        lines.append(
            "- 请勿擅自升级第三方依赖版本或修改数据库迁移、线上部署与鉴权密钥配置"
            "（问题明确要求修改应用版本号时，可仅更新 `package.json` 的顶层 `version` 字段且不动锁文件）；"
            "涉及产品需求歧义、冻结接口破坏性变更或外部凭据缺失时，调用 `bugpilot_report` 报 `manual` 或 `more`。"
        )
    lines.append(
        "- 提交主题使用简明中文（如 `fix: 修复列表空状态渲染异常`），分析与验证结论简明扼要。"
    )
    return validate_content("\n".join(lines))


def validate_verify_command(command: str) -> str:
    """Validate before any interactive echo, persistence or sandbox execution."""
    cmd = command.strip()
    if not cmd:
        raise ValueError("请提供要在隔离沙箱中验证的命令")
    if runlog.contains_credential(cmd):
        raise ValueError("验证命令包含疑似凭据，已拒绝执行。请移除敏感值后重试。")
    return cmd


def verify_in_sandbox(
    pid: str | None,
    command: str,
    *,
    repo_selector: str | None = None,
    timeout: int = DEFAULT_VERIFY_TIMEOUT,
    expected: str | None = None,
    fetch_deps: list[str] | None = None,
) -> dict[str, object]:
    """Run a non-destructive validation command in a disposable baseline snapshot sandbox.

    Uses the exact same `bash_profile` and `bash_env` as a real Pi repair,
    leaving the business repository untouched while warming `~/.bugpilot/cache`.
    """
    from .previews import shared

    cmd = validate_verify_command(command)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int)
        or not (1 <= timeout <= MAX_VERIFY_TIMEOUT)
    ):
        raise ValueError(f"超时时间须为 1 至 {MAX_VERIFY_TIMEOUT} 秒之间的整数")

    status = host.probe_host(sandbox_path=isolation.SANDBOX)
    if not status.supported or not status.sandbox_ready:
        raise ValueError(status.reason or "当前环境缺少可用的 macOS sandbox-exec")

    with db.connect() as conn:
        row = projects.find(conn, pid)
        actual_pid = row["id"]
        selected = select_project_repos(row, repo_selector)
        if len(selected) != 1:
            names = "、".join(r["name"] for r in selected)
            raise ValueError(f"多仓库项目请用 --repo 指定要验证的仓库（可选：{names}）")
        target = selected[0]
        guides = load_for_project(conn, actual_pid)
        if expected is not None and _guide_snapshot(row, target, guides) != expected:
            raise ValueError("项目、主分支或托管规范已变化，未执行，请重新确认")
        stored = guides.get(target["path"], {})
        toolchains = dict(stored.get("toolchains") or {})  # type: ignore[arg-type]

    repo_root = Path(target["path"])
    branch = target.get("branch", "")
    if not branch or branch.startswith("-"):
        raise ValueError(f"仓库 {target['name']} 缺少有效的登记主分支")

    with tempfile.TemporaryDirectory(prefix="bugpilot-guide-verify-") as tmp:
        temp_root = Path(tmp).resolve()
        git_home = temp_root / "git"
        task_root = temp_root / "task"
        snapshot_dir = task_root / target["name"]
        session_dir = temp_root / "session"
        for folder in (
            git_home,
            task_root,
            snapshot_dir,
            session_dir,
            session_dir / "home",
            session_dir / "tmp",
        ):
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)

        repo_entry = repair.Repo(
            name=target["name"],
            source=repo_root.resolve(strict=True),
            worktree=snapshot_dir,
            branch=branch,
            stack=target.get("stack", ""),
            checks=[],
            guides=[],
        )
        try:
            repair._baseline(repo_entry, git_home)
            if expected is not None:
                # Bind the archive to the exact object just checked by repair._baseline.
                # Resolving the branch again here would miss a concurrent move and reset.
                with db.connect() as conn:
                    row = projects.find(conn, actual_pid)
                    current = _guide_snapshot(
                        row,
                        target,
                        load_for_project(conn, actual_pid),
                        commit=repo_entry.base,
                    )
                    if current != expected:
                        raise ValueError(
                            "项目、主分支或托管规范已变化，未执行，请重新确认"
                        )
            archive = repair._git(
                repo_entry.source, git_home, "archive", "--format=tar", repo_entry.base
            )
            file_count = shared.extract(
                archive,
                snapshot_dir,
                files=_VERIFY_MAX_FILES,
                file_size=_VERIFY_MAX_FILE_BYTES,
                total=_VERIFY_MAX_TOTAL_BYTES,
            )
            profile_text = isolation.bash_profile(
                task_root, [], session_dir, cwd=snapshot_dir, secrets=[repo_root]
            )
        except (
            repair.RepairError,
            shared.PreviewError,
            isolation.IsolationError,
        ) as exc:
            raise ValueError(str(exc)) from None

        started = time.monotonic()
        run_cmd = cmd
        fetched = None
        if sys.platform == "linux":
            from . import linux_deps

            args = json.loads(profile_text)
            if fetch_deps:
                try:
                    fetched = linux_deps.fetch(
                        snapshot_dir,
                        repo_root,
                        fetch_deps,
                        session_dir,
                        started + timeout,
                    )
                except (
                    OSError,
                    KeyError,
                    AttributeError,
                    TypeError,
                    RecursionError,
                    ImportError,
                    http.client.HTTPException,
                ) as exc:
                    raise ValueError(
                        f"依赖预取失败（{type(exc).__name__}），未执行验证命令"
                    ) from None
                if fetched["npm"]:
                    args.extend(
                        [
                            "--ro-bind",
                            str(session_dir / "tarballs"),
                            "/run/bugpilot-npm",
                        ]
                    )
                    run_cmd = (
                        '(cd "$HOME" && npm cache add --offline --ignore-scripts --no-audit /run/bugpilot-npm/*.tgz) || exit $?\n'
                        + cmd
                    )
            args.extend(linux_deps.mounts([repo_root]))
            profile_text = json.dumps(args)
        elif fetch_deps:
            raise ValueError("--fetch-deps 仅用于 Linux 沙箱")

        profile_file = session_dir / "verify.sb"
        profile_file.write_text(profile_text, encoding="utf-8")
        profile_file.chmod(0o600)

        env = {
            **isolation.bash_env(
                session_dir,
                repositories=[snapshot_dir],
                toolchains={str(snapshot_dir): toolchains} if toolchains else None,
            ),
            "CI": "true",
        }

        remaining = timeout - (time.monotonic() - started) if fetch_deps else timeout
        if remaining <= 0:
            raise ValueError("依赖预取超时，未运行验证命令")
        timed_out = False
        tail = bytearray()
        total_bytes = 0
        proc = subprocess.Popen(
            isolation.bash_command(profile_file, run_cmd),
            cwd=snapshot_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        assert proc.stdout is not None

        def drain() -> None:
            nonlocal total_bytes
            while chunk := proc.stdout.read1(65536):
                total_bytes += len(chunk)
                if total_bytes <= _VERIFY_CAPTURE_LIMIT:
                    tail.extend(chunk)
                    if len(tail) > _VERIFY_TAIL_BYTES:
                        del tail[:-_VERIFY_TAIL_BYTES]

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            proc.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            timed_out = True
            shared.kill_group(proc)
        finally:
            if proc.poll() is None:
                shared.kill_group(proc)
            escaped = shared.session_members(proc.pid)
            if escaped:
                shared.end_processes(escaped, grace=2)
            reader.join(timeout=5)
            proc.stdout.close()

        duration = round(time.monotonic() - started, 2)
        scrubbed = shared.scrub(bytes(tail)).decode("utf-8", "replace")
        scrubbed = "\n".join(runlog.safe_line(line) for line in scrubbed.split("\n"))
        path_entries = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        return {
            "ok": (not timed_out) and proc.returncode == 0,
            "project_id": actual_pid,
            "repo": target["name"],
            "branch": branch,
            "baseline_commit": repo_entry.base,
            **({"prefetched": fetched} if fetched else {}),
            "files": file_count,
            "command": cmd,
            "exit_code": -1 if timed_out else proc.returncode,
            "timed_out": timed_out,
            "duration_seconds": duration,
            "toolchains": toolchains,
            "selected_env": {
                "PATH_head": path_entries[:4],
                "JAVA_HOME": env.get("JAVA_HOME", ""),
                "ANDROID_HOME": env.get("ANDROID_HOME", ""),
                "FLUTTER_ROOT": env.get("FLUTTER_ROOT", ""),
                "FVM_CACHE_PATH": env.get("FVM_CACHE_PATH", ""),
                "PUB_HOSTED_URL": env.get("PUB_HOSTED_URL", ""),
            },
            "output": scrubbed,
            "output_truncated": total_bytes > _VERIFY_TAIL_BYTES,
        }
