"""Managed repository development guides, fallback toolchains and sandbox smoke checks.

Managed guides live in BugPilot's local SQLite (`repo_guides`), leaving registered
business repositories strictly read-only. Whenever a repository's registered main
branch already tracks a standard guide file (`AGENTS.override.md`, `AGENTS.md`,
`CLAUDE.md` or `.github/copilot-instructions.md`), the repository's own baseline
guide takes precedence and the managed guide stays dormant.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time

from . import db, detect, host, isolation, projects, repair

MAX_GUIDE_CHARS = 6000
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
PLAYWRIGHT_INSTALL_CMD = (
    'N_PREFIX="$HOME/.n" n exec 24.20.0 npm install --global --prefix "$HOME/.n" playwright'
    ' && N_PREFIX="$HOME/.n" n exec 24.20.0 "$HOME/.n/bin/playwright" install chromium'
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
        if repair._SECRET.search(line):
            raise ValueError(
                f"开发规范第 {index} 行包含疑似凭据或键值赋值示例（如 API_KEY=...）；"
                "请仅保留配置变量名、移除赋值符号与示例值后重试"
            )
    if repair._SECRET.search(text):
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
        for ver, exe, _ in detect.installed_sdkman(plan, "java", tags):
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
    if key in ("gradle", "maven"):
        for ver, exe, _ in detect.installed_sdkman(plan, key):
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
            hint = _INSTALL_HINTS[tool]
            raise ValueError(
                f"本机受信任目录中未找到满足 {tool}={cleaned} 的已安装版本（参考：{hint}）"
            )
        merged[tool] = cleaned
    return merged


def guide_candidate_paths(guide_dir: str = ".") -> list[str]:
    """Ordered standard guide paths from repository root down to `guide_dir`."""
    rel = PurePosixPath(guide_dir or ".")
    chain = [PurePosixPath(".")]
    if rel != PurePosixPath(".") and repair._posix_path(rel.as_posix()):
        parts: list[str] = []
        for part in rel.parts:
            parts.append(part)
            chain.append(PurePosixPath(*parts))
    candidates: list[str] = []
    for folder in chain:
        for name in detect._GUIDES:
            item = (
                name if folder == PurePosixPath(".") else f"{folder.as_posix()}/{name}"
            )
            if item not in candidates:
                candidates.append(item)
    return candidates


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


def _usable_blob_text(raw: bytes | None) -> tuple[bool, str]:
    """Check whether a tracked guide blob satisfies `repair._safe_text` constraints."""
    if raw is None:
        return False, "无法读取主分支文件内容"
    if len(raw) > repair._MAX_FILE or b"\0" in raw:
        return (
            False,
            f"超过 {repair._MAX_FILE // 1024} KiB 或包含二进制字节，修复时将跳过",
        )
    try:
        text = raw.decode("utf-8", "strict")
    except UnicodeError:
        return False, "不是有效的 UTF-8 文本，修复时将跳过"
    if not text.strip():
        return False, "文件为空"
    if repair._SECRET.search(text):
        return False, "包含疑似凭据或键值赋值示例，修复时将跳过"
    return True, ""


def inspect_repo_guides(
    repo_root: Path,
    branch: str,
    *,
    guide_dir: str = ".",
    managed_content: str = "",
    managed_updated_at: str = "",
    toolchains: dict[str, str] | None = None,
) -> dict:
    """Compare baseline-tracked guides, working-tree guides and BugPilot managed guide."""
    candidates = guide_candidate_paths(guide_dir)
    working_tree_files = [
        rel for rel in candidates if _safe_worktree_file(repo_root / rel, repo_root)
    ]
    tracked_candidates: list[str] = []
    usable_baseline_files: list[str] = []
    notes: list[str] = []

    if branch and not branch.startswith("-"):
        ref = f"refs/heads/{branch}"
        listing = _git_bytes(
            repo_root, "ls-tree", "-r", "--name-only", "-z", "--end-of-options", ref
        )
        if listing is not None:
            tracked_set = {
                entry.decode("utf-8", "replace")
                for entry in listing.split(b"\0")
                if entry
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
                ok, reason = _usable_blob_text(blob)
                if ok:
                    usable_baseline_files.append(rel)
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
    if usable_baseline_files:
        effective_source = "repository"
        if has_managed:
            notes.append(
                f"主分支 {branch} 已包含规范（{'、'.join(usable_baseline_files)}），"
                "BugPilot 内部规范已自动休眠（可运行 bugpilot guide export 对比或 remove 清理）"
            )
    elif has_managed:
        effective_source = "managed"
    else:
        effective_source = "none"
        if uncommitted_files and branch:
            notes.append(
                f"工作区存在 {'、'.join(uncommitted_files)}，但尚未提交至主分支 {branch}，隔离修复不可见"
            )

    return {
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


def save_repo_guide(
    pid: str,
    *,
    repo_selector: str | None = None,
    content: str | None = None,
    toolchain_updates: dict[str, str] | None = None,
    clear_toolchains: bool = False,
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


def project_guides_report(pid: str | None, *, repo_selector: str | None = None) -> dict:
    """Inspect effective guide status across a project's repositories."""
    with db.connect() as conn:
        row = projects.find(conn, pid)
        actual_pid = row["id"]
        selected = select_project_repos(row, repo_selector)
        stored = load_for_project(conn, actual_pid)

    items = []
    for repo in selected:
        repo_path = repo["path"]
        entry = stored.get(
            repo_path, {"content": "", "toolchains": {}, "updated_at": ""}
        )
        content = str(entry["content"])
        info = inspect_repo_guides(
            Path(repo_path),
            repo.get("branch", ""),
            guide_dir=repo.get("guide_dir") or ".",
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
            }
        )
    return {
        "ok": True,
        "project_id": actual_pid,
        "project_name": row["name"],
        "repositories": items,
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

    browsers_dir = resolved_home / "Library/Caches/ms-playwright"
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
        "install_cmd": PLAYWRIGHT_INSTALL_CMD,
    }


def verify_in_sandbox(
    pid: str | None,
    command: str,
    *,
    repo_selector: str | None = None,
    timeout: int = DEFAULT_VERIFY_TIMEOUT,
) -> dict[str, object]:
    """Run a non-destructive validation command in a disposable baseline snapshot sandbox.

    Uses the exact same Seatbelt `bash_profile` and `bash_env` as a real Pi repair,
    leaving the business repository untouched while warming `~/.bugpilot/cache`.
    """
    from .previews import shared

    cmd = command.strip()
    if not cmd:
        raise ValueError("请提供要在隔离沙箱中验证的命令")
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
        stored = load_for_project(conn, actual_pid).get(target["path"], {})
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
        except (repair.RepairError, shared.PreviewError) as exc:
            raise ValueError(str(exc)) from None

        profile_text = isolation.bash_profile(
            task_root, [], session_dir, cwd=snapshot_dir
        )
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

        started = time.monotonic()
        timed_out = False
        tail = bytearray()
        total_bytes = 0
        proc = subprocess.Popen(
            [isolation.SANDBOX, "-f", str(profile_file), "/bin/bash", "-c", cmd],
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
            proc.wait(timeout=timeout)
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
        path_entries = [p for p in env.get("PATH", "").split(os.pathsep) if p]
        return {
            "ok": (not timed_out) and proc.returncode == 0,
            "project_id": actual_pid,
            "repo": target["name"],
            "branch": branch,
            "baseline_commit": repo_entry.base,
            "files": file_count,
            "command": cmd,
            "exit_code": -1 if timed_out else proc.returncode,
            "timed_out": timed_out,
            "duration_seconds": duration,
            "toolchains": toolchains,
            "selected_env": {
                "PATH_head": path_entries[:4],
                "JAVA_HOME": env.get("JAVA_HOME", ""),
                "FLUTTER_ROOT": env.get("FLUTTER_ROOT", ""),
            },
            "output": scrubbed,
            "output_truncated": total_bytes > _VERIFY_TAIL_BYTES,
        }
