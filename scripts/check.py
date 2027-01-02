"""Unified incremental (L0/L1) and parallel full-regression (L2) verifier for BugPilot."""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Event
import time

ROOT = Path(__file__).resolve().parents[1]

# Approximate serial weights (seconds) for Longest-Processing-Time-first (LPT) scheduling.
# Newly added test_*.py modules default to _DEFAULT_WEIGHT so they never lag at the tail.
_DEFAULT_WEIGHT = 10.0
_MODULE_WEIGHTS: dict[str, float] = {
    "test_wechat_preview": 90.0,
    "test_android_preview": 75.0,
    "test_release_merge": 70.0,
    "test_cli": 65.0,
    "test_apk": 45.0,
    "test_ios_preview": 40.0,
    "test_build_preview": 35.0,
    "test_cli_ui": 35.0,
    "test_repair": 35.0,
    "test_notify": 30.0,
    "test_worker": 25.0,
    "test_ipa": 25.0,
    "test_pi_agent": 25.0,
    "test_install_link": 20.0,
    "test_mergeback": 20.0,
    "test_install": 18.0,
    "test_static_preview": 17.0,
    "test_agents_api": 15.0,
    "test_guides": 13.0,
    "test_api": 12.0,
    "test_linux_host": 10.0,
    "test_inspect_env": 9.0,
    "test_agent_isolation": 7.0,
    "test_preview_flow": 6.0,
    "test_transactions": 6.0,
    "test_preview": 5.0,
    "test_detect": 4.0,
    "test_agent_connect": 3.0,
    "test_mcp": 2.5,
    "test_lists": 2.0,
    "test_team": 2.0,
    "test_site": 1.5,
    "test_scan_schedule_api": 1.2,
    "test_queue_study": 1.0,
    "test_domain": 1.0,
    "test_host": 0.8,
    "test_cert": 0.6,
    "test_runlog": 0.5,
    "test_schedule": 0.5,
    "test_tunnel": 0.5,
    "test_concurrency": 0.5,
}

# Cross-cutting foundation files that directly escalate backend tests to full L2 suite.
_L2_FOUNDATION_FILES = frozenset(
    {
        "src/bugpilot/__init__.py",
        "src/bugpilot/db.py",
        "src/bugpilot/security.py",
        "src/bugpilot/isolation.py",
        "src/bugpilot/host.py",
        "src/bugpilot/repair.py",
        "src/bugpilot/runlog.py",
        "src/bugpilot/previews/shared.py",
        "src/bugpilot/previews/placeholder_qr.py",
        "requirements.txt",
        "requirements.lock",
        ".python-version",
    }
)

# Robust permission, visibility, and transaction boundary suite for API/model edits.
_API_CONTRACT_BUNDLE = frozenset(
    {
        "test_api",
        "test_team",
        "test_lists",
        "test_transactions",
        "test_agents_api",
        "test_scan_schedule_api",
    }
)

# High-fanout hub modules where reverse-import expansion stops to avoid exploding L1 to all tests.
_IMPORT_HUBS = frozenset(
    {
        "api",
        "models",
        "mcp_server",
        "operations",
        "__main__",
        "db",
        "worker",
        "preview",
        "cli",
        "cli.__init__",
        "cli.parser",
        "cli.onboarding",
        "cli.diagnostics",
    }
)

# Frontend changes that erase runtime import edges or affect global test harness.
_FULL_VITEST_TRIGGERS = frozenset(
    {
        "web/package.json",
        "web/package-lock.json",
        "web/vite.config.ts",
        "web/tsconfig.json",
        "web/eslint.config.js",
        "web/.prettierignore",
        "web/.prettierrc.json",
        "web/src/schema.d.ts",
        "web/src/main.ts",
        "web/src/router.ts",
        "web/src/App.vue",
        "web/src/styles.scss",
        "web/tests/fixtures.ts",
        ".node-version",
    }
)

_CONTRACT_FILES = {
    "src/bugpilot/api.py",
    "src/bugpilot/models.py",
    "scripts/openapi.py",
}
_SITE_FILES = {
    "src/bugpilot/site.mjs",
    "src/bugpilot/site.py",
    "src/bugpilot/site.example.toml",
    "tests/site.test.mjs",
    "tests/test_site.py",
}
_BROWSER_FILES = {"tests/browser.py", "tests/browser.cjs"}


@dataclass(frozen=True)
class TaskResult:
    label: str
    ok: bool
    elapsed: float
    output: str


def _python_bin() -> Path:
    local = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if local.is_file() and os.access(local, os.X_OK):
        return local
    return Path(sys.executable)


def _ruff_bin(python_bin: Path) -> Path:
    # A venv's Python is often a symlink. Its tools live beside the link.
    sibling = python_bin.with_name("ruff.exe" if os.name == "nt" else "ruff")
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    found = shutil.which("ruff")
    if not found:
        raise RuntimeError("未找到 Ruff，请检查所选 Python 环境或 PATH。")
    return Path(found).absolute()


def _clean_base_env(node_dir: Path | None = None) -> dict[str, str]:
    # Only the Git queries in _git should see the caller's index. Keep HOME for
    # discovery of version-scoped toolchains, not for test data or Git config.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("BUGPILOT_", "GIT_", "PYTHON", "PI_CODING_AGENT_"))
        and k.upper()
        not in {
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "NODE_OPTIONS",
            "NODE_PATH",
            "NODE_ENV",
            "NO_COLOR",
            "FORCE_COLOR",
            "CLICOLOR_FORCE",
            "COLUMNS",
            "LINES",
            "TERM",
            "CI",
            "VITEST",
            "VITEST_MODE",
        }
    }
    env.update(
        NO_PROXY="127.0.0.1,localhost,::1",
        no_proxy="127.0.0.1,localhost,::1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        PYTHONUTF8="1",
    )
    if node_dir is not None:
        env["PATH"] = os.pathsep.join((str(node_dir), env.get("PATH", os.defpath)))
    return env


def _node_bin_dir(root: Path) -> Path | None:
    wanted = (
        (root / ".node-version").read_text(encoding="utf-8").strip().removeprefix("v")
    )
    env = _clean_base_env()

    def matching(exe: str | Path) -> bool:
        try:
            proc = subprocess.run(
                [exe, "-v"],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
            )
            return (
                proc.returncode == 0 and proc.stdout.strip().removeprefix("v") == wanted
            )
        except (OSError, subprocess.TimeoutExpired):
            return False

    current = shutil.which("node")
    if current and matching(current):
        return Path(current).absolute().parent

    # Reuse the service's standard-library-only discovery of n, nvm, fnm,
    # Volta, mise, asdf and Homebrew. Verify the binary, not just its folder.
    sys.path.insert(0, str(root / "src"))
    try:
        from bugpilot import host
    finally:
        sys.path.pop(0)
    home = Path.home().resolve()
    prefixes = [home / ".n", *host.homebrew_roots()]
    if os.environ.get("N_PREFIX"):
        prefixes.insert(0, Path(os.environ["N_PREFIX"]).resolve())
    for version, exe, _ in host.node_installations(home, n_roots=tuple(prefixes)):
        if version == wanted and matching(exe):
            return exe.parent
    return None


def _kill_group(proc: subprocess.Popen) -> bool:
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3,
                check=True,
            )
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=3)
        return True

    killed = False
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        killed = True
    except (ProcessLookupError, PermissionError):
        if proc.poll() is None:
            try:
                proc.kill()
                killed = True
            except ProcessLookupError:
                pass
    proc.wait(timeout=3)
    # A job can start another process group without leaving our session. Use
    # getsid rather than ps's session column, which is unreliable on macOS.
    if sys.platform == "linux":
        pids = [p for p in os.listdir("/proc") if p.isdecimal()]
    else:
        ps_out = subprocess.check_output(
            ["/bin/ps", "-U", str(os.getuid()), "-o", "pid=,stat="],
            text=True,
            timeout=3,
        )
        pids = [
            parts[0]
            for line in ps_out.splitlines()
            if len(parts := line.split()) >= 2
            and parts[0].isdecimal()
            and not parts[1].startswith("Z")
        ]
    for pid in map(int, pids):
        try:
            if os.getsid(pid) == proc.pid:
                os.kill(pid, signal.SIGKILL)
                killed = True
        except (ProcessLookupError, PermissionError):
            continue
    return killed


def _run_process_group(
    label: str,
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float = 120.0,
    cancel: Event | None = None,
) -> TaskResult:
    start = time.monotonic()
    if cancel is not None and cancel.is_set():
        return TaskResult(label, False, 0.0, "已取消")
    # A grandchild may inherit stdout and start its own session. A regular file
    # has no pipe EOF to wait for, even after a timeout or Ctrl+C.
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
        error = ""
        try:
            while True:
                remaining = start + timeout - time.monotonic()
                if cancel is not None and cancel.is_set():
                    error = "已取消\n"
                    break
                if remaining <= 0:
                    error = f"[TIMEOUT > {timeout:g}s] {label}\n"
                    break
                try:
                    proc.wait(timeout=min(remaining, 0.2))
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if error or proc.returncode is None:
                _kill_group(proc)
            elif os.name == "posix" and _kill_group(proc):
                error = f"{label} 退出后仍有同会话进程，已终止。\n"
        size = output.tell()
        output.seek(0)
        out = output.read(size).decode("utf-8", errors="replace")
    return TaskResult(
        label, not error and proc.returncode == 0, time.monotonic() - start, error + out
    )


def _run_isolated_unittest(
    root: Path, python_bin: Path, module: str, env: dict[str, str], cancel: Event
) -> TaskResult:
    with tempfile.TemporaryDirectory(prefix=f"bp-chk-{module}-") as tmp:
        base = Path(tmp).resolve()
        test_env = dict(
            env,
            PYTHONPATH=os.pathsep.join(map(str, (root / "src", root / "tests", root))),
            TMPDIR=str(base),
            TEMP=str(base),
            TMP=str(base),
            XDG_DATA_HOME=str(base / "xdg-data"),
            XDG_CONFIG_HOME=str(base / "xdg-config"),
            XDG_CACHE_HOME=str(base / "xdg-cache"),
            # Default to a loopback-only installation. Resolving the runner's
            # transient hostname can block every request that builds a LAN URL.
            BUGPILOT_LAN_IP="",
        )
        # These suites spawn enough subprocesses to exceed four minutes when
        # competing for CPU on a shared macOS Actions runner.
        slow_ci_module = (
            sys.platform == "darwin"
            and os.getenv("GITHUB_ACTIONS") == "true"
            and module in {"test_release_merge", "test_wechat_preview", "test_cli"}
        )
        return _run_process_group(
            f"unittest:{module}",
            [str(python_bin), "-P", "-m", "unittest", "-v", module],
            cwd=root,
            env=test_env,
            timeout=420 if slow_ci_module else 240,
            cancel=cancel,
        )


def _git(*args: str) -> str:
    env = _clean_base_env()
    # Git resolves a relative alternate index against the caller's cwd.
    if index := os.environ.get("GIT_INDEX_FILE"):
        env["GIT_INDEX_FILE"] = os.path.abspath(index)
    proc = subprocess.run(
        ["git", "--no-optional-locks", *args],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    if proc.returncode:
        raise RuntimeError(
            os.fsdecode(proc.stdout + proc.stderr).strip() or f"git {args[0]} 失败"
        )
    return os.fsdecode(proc.stdout)


def _collect_git_changes(*, staged: bool) -> list[str]:
    if staged:
        names = _git(
            "diff",
            "--cached",
            "--no-renames",
            "--ita-invisible-in-index",
            "--name-only",
            "-z",
        )
        return sorted(set(names.split("\0")) - {""})
    # Treat renames as delete + add, including moves between components.
    status = _git(
        "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all"
    )
    return sorted({item[3:] for item in status.split("\0") if item})


def _export_index(root: Path, changed: set[str]) -> None:
    # Attribute lookup (including whitespace and checkout filters) must use
    # the index, never an unstaged .gitattributes in the caller's working tree.
    git_dir = _git("rev-parse", "--absolute-git-dir").rstrip("\n")
    tree = ("-C", str(root), f"--git-dir={git_dir}", f"--work-tree={root}")
    # checkout-index also writes zero-byte placeholders for git add -N. They
    # are absent from the next commit, even when a test would import one.
    visible = _git(
        "diff",
        "--cached",
        "--no-renames",
        "--ita-visible-in-index",
        "--name-only",
        "-z",
    )
    _git(*tree, "checkout-index", "--all", "--ignore-skip-worktree-bits")
    for path in set(visible.split("\0")) - changed - {""}:
        (root / path).unlink(missing_ok=True)
    _git(*tree, "diff", "--cached", "--check")


def _staged_diff() -> str:
    # Compare paths, modes and full blob IDs without writing objects or refreshing
    # the index. Re-staging the same names during a long run invalidates it.
    return _git("diff", "--cached", "--raw", "--no-abbrev", "--no-renames", "-z")


def _explicit_paths(files: list[str]) -> list[str]:
    paths = set()
    for name in files:
        path = Path(os.path.abspath(name))
        if not path.is_relative_to(ROOT) or path.is_dir() or not name.strip():
            raise ValueError(f"--files 需要仓库内的文件路径：{name!r}")
        paths.add(path.relative_to(ROOT).as_posix())
    return sorted(paths)


def _requires_full(root: Path, changed: set[str]) -> bool:
    if (
        changed & _L2_FOUNDATION_FILES
        or len({p for p in changed if _src_module_key(p)}) >= 3
    ):
        return True
    api = "src/bugpilot/api.py"
    if api not in changed:
        return False

    def middleware(source: str) -> list[str]:
        return [
            ast.dump(node)
            for node in ast.walk(ast.parse(source))
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and any(
                isinstance(d, ast.Call)
                and isinstance(d.func, ast.Attribute)
                and d.func.attr == "middleware"
                for d in node.decorator_list
            )
        ]

    try:
        before = middleware(_git("show", f"HEAD:{api}"))
        after = middleware((root / api).read_text(encoding="utf-8"))
    except (OSError, RuntimeError, SyntaxError):
        # Without a base revision we cannot prove this is a local route change.
        return True
    return not before or before != after


def _src_module_key(rel_posix: str) -> str | None:
    if not rel_posix.startswith("src/bugpilot/") or not rel_posix.endswith(".py"):
        return None
    inner = rel_posix.removeprefix("src/bugpilot/").removesuffix(".py")
    parts = inner.split("/")
    if parts == ["__init__"]:
        return "__init__"
    if parts[-1] == "__init__":
        return ".".join(parts[:-1])
    return ".".join(parts)


def _extract_bugpilot_imports(
    file_path: Path, current_mod: str | None, known_mods: set[str]
) -> set[str]:
    tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))

    pkg_parts = current_mod.split(".")[:-1] if current_mod else []
    if current_mod in {"cli", "previews"}:
        pkg_parts = [current_mod]

    deps: set[str] = set()

    def record_candidate(dotted: str) -> None:
        if dotted in known_mods:
            deps.add(dotted)
        elif "." in dotted:
            parent = dotted.rsplit(".", 1)[0]
            if parent in known_mods:
                deps.add(parent)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "bugpilot":
                    deps.add("__init__")
                elif alias.name.startswith("bugpilot."):
                    record_candidate(alias.name.removeprefix("bugpilot."))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                if node.module == "bugpilot":
                    for alias in node.names:
                        record_candidate(alias.name)
                elif node.module and node.module.startswith("bugpilot."):
                    sub = node.module.removeprefix("bugpilot.")
                    record_candidate(sub)
                    for alias in node.names:
                        record_candidate(f"{sub}.{alias.name}")
            elif current_mod is not None:
                up = node.level - 1
                base_parts = (
                    pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                )
                prefix = ".".join(
                    [*base_parts, *([node.module] if node.module else [])]
                )
                if prefix:
                    record_candidate(prefix)
                for alias in node.names:
                    cand = f"{prefix}.{alias.name}" if prefix else alias.name
                    record_candidate(cand)
    deps.discard(current_mod or "")
    return deps


def _fixture_users(root: Path, fixtures: set[str], tests: set[str]) -> set[str]:
    """Tests import helpers by bare name under unittest discovery, also inside setUp."""

    def imports(test: str, source: str) -> set[str]:
        deps = set()
        for node in ast.walk(ast.parse(source, filename=f"tests/{test}.py")):
            if isinstance(node, ast.Import) or (
                isinstance(node, ast.ImportFrom) and node.module in {None, "tests"}
            ):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            deps.update(name.removeprefix("tests.").split(".")[0] for name in names)
        return deps

    # Most test modules have no consumers. Parse only possible importers and
    # confirm each edge via AST before following it.
    sources = {
        test: (root / "tests" / f"{test}.py").read_text(encoding="utf-8")
        for test in tests - fixtures
    }
    dependencies = {}
    affected = set(fixtures)
    pending = list(fixtures)
    while pending:
        name = pending.pop()
        for test in tests - affected:
            if name not in sources[test]:
                continue
            if test not in dependencies:
                dependencies[test] = imports(test, sources[test])
            if name in dependencies[test]:
                affected.add(test)
                pending.append(test)
    return affected & tests


def _derive_backend_tests(
    root: Path, changed: set[str], all_tests: set[str]
) -> set[str]:
    selected: set[str] = set()
    fixtures: set[str] = set()
    changed_src_mods = {mod for p in changed if (mod := _src_module_key(p)) is not None}
    if changed_src_mods and "test_guardrails" in all_tests:
        selected.add("test_guardrails")
    for path in changed:
        if path in _CONTRACT_FILES:
            selected.update(_API_CONTRACT_BUNDLE)
        elif path.startswith("src/bugpilot/plugin_assets/"):
            selected.update({"test_agent_connect", "test_mcp"})
        elif path == "src/bugpilot/project_views.py":
            selected.update(
                {"test_api", "test_lists", "test_install", "test_scan_schedule_api"}
            )
        elif path in _SITE_FILES:
            selected.add("test_site")
        elif path in _BROWSER_FILES:
            selected.update({"test_api", "test_worker"})
        elif path == "src/bugpilot/pi/bugpilot_guard.ts":
            selected.add("test_pi_agent")
        elif path == "src/bugpilot/previews/ci_preview.cjs" or path.startswith(
            "src/bugpilot/previews/miniprogram-ci/"
        ):
            selected.update({"test_wechat_preview", "test_install"})
        elif path == "tests/linux_host.sh":
            selected.add("test_linux_host")
        elif path == "get-started.md":
            selected.add("test_install")
        elif path == "LICENSE":
            selected.add("test_agent_connect")
        elif path in {"scripts/install.py", "scripts/package.py", "tests/release.py"}:
            selected.update({"test_install", "test_domain", "test_cli"})
        elif path in {
            "scripts/check.py",
            "AGENTS.md",
            ".gitignore",
            "pyproject.toml",
        } or path.startswith(".github/"):
            selected.update({"test_check", "test_repair"})
        elif path.startswith("tests/") and path.endswith(".py"):
            fixtures.add(Path(path).stem)
        elif (
            _src_module_key(path) or path.startswith("web/") or path == ".node-version"
        ):
            continue
        elif path.startswith(("src/", "tests/", "scripts/")) or not path.endswith(
            (".md", ".rst", ".txt")
        ):
            raise ValueError(f"没有为 {path} 配置增量检查，请核对路径或运行 --full。")
    if fixtures:
        # Removed modules have no import graph left to inspect.
        if any(not (root / "tests" / f"{name}.py").is_file() for name in fixtures):
            return all_tests
        selected.update(_fixture_users(root, fixtures, all_tests))
        if "pi_stub" in fixtures:
            selected.update({"test_pi_agent", "test_worker", "test_cli"})
        if fixtures - all_tests - {"pi_stub"}:
            return all_tests

    # The contract bundle covers the API and model hubs. Avoid parsing the
    # entire project for a routine field change.
    changed_src_mods -= {"api", "models"}
    if changed_src_mods:
        src_files: dict[str, Path] = {}
        for py in (root / "src/bugpilot").rglob("*.py"):
            rel = py.relative_to(root).as_posix()
            if mod_key := _src_module_key(rel):
                src_files[mod_key] = py
        if changed_src_mods - src_files.keys():
            return all_tests
        known_mods = set(src_files)
        src_imports = {
            mod: _extract_bugpilot_imports(py, mod, known_mods)
            for mod, py in src_files.items()
        }
        test_imports = {
            t: _extract_bugpilot_imports(root / "tests" / f"{t}.py", None, known_mods)
            for t in all_tests
        }

        cli_hubs = {
            "__main__",
            "cli",
            "cli.__init__",
            "cli.parser",
            "cli.onboarding",
            "cli.diagnostics",
        }
        for mod in changed_src_mods:
            if mod == "mcp_server":
                selected.add("test_mcp")
                continue
            if mod == "operations":
                selected.update({"test_api", "test_mcp"})
                continue
            associated: set[str] = set()
            affected = {mod} | {
                s
                for s, deps in src_imports.items()
                if mod in deps and s not in _IMPORT_HUBS
            }
            for test_mod, t_deps in test_imports.items():
                if t_deps & affected:
                    associated.add(test_mod)
            if mod in src_imports.get("api", set()):
                associated.add("test_api")
            if mod in src_imports.get("mcp_server", set()):
                associated.add("test_mcp")
            if mod in src_imports.get("operations", set()):
                associated.update({"test_api", "test_mcp"})
            if mod in cli_hubs or any(
                mod in src_imports.get(h, set()) for h in cli_hubs
            ):
                associated.add("test_cli")
            if mod == "worker" or mod in src_imports.get("worker", set()):
                associated.update({"test_worker", "test_release_merge"})
            if mod == "preview" or mod in src_imports.get("preview", set()):
                associated.update({"test_preview", "test_build_preview"})

            stem = mod.rsplit(".", 1)[-1]
            if stem and stem != "__init__":
                for test_mod in all_tests:
                    tokens = test_mod.removeprefix("test_").split("_")
                    if test_mod == f"test_{stem}" or stem in tokens:
                        associated.add(test_mod)

            if not associated and not mod.startswith("plugin_assets."):
                return all_tests
            selected.update(associated)
    if missing := selected - all_tests:
        raise ValueError(f"缺少关联测试模块：{', '.join(sorted(missing))}")
    return selected


# Invoke the installed JS entry points through the selected Node, including
# on Windows where node_modules/.bin contains shell and .cmd wrappers.
_VITEST = ["node", "node_modules/vitest/vitest.mjs"]
_VITEST_ALL = [*_VITEST, "run", "--passWithNoTests=false"]


def _web_commands(root: Path, changed: set[str], full: bool) -> dict[str, list[str]]:
    web = root / "web"
    files = sorted(p.removeprefix("web/") for p in changed if p.startswith("web/"))
    existing = [p for p in files if (web / p).is_file()]
    contract = bool(changed & _CONTRACT_FILES)
    commands = {}
    if full or contract or changed & {"web/src/schema.d.ts", "web/scripts/schema.mjs"}:
        commands["web:schema:check"] = ["node", "scripts/schema.mjs", "--check"]
    if full or contract or files or ".node-version" in changed:
        commands["web:typecheck"] = [
            "node",
            "node_modules/vue-tsc/bin/vue-tsc.js",
            "--noEmit",
        ]
    if not (full or files or ".node-version" in changed):
        return commands

    lint = ["node", "node_modules/eslint/bin/eslint.js"]
    fmt = ["node", "node_modules/prettier/bin/prettier.cjs", "--check"]
    code = [
        p
        for p in existing
        if p.endswith((".ts", ".vue", ".js", ".mjs", ".cjs")) and p != "src/schema.d.ts"
    ]
    formatted = [
        p
        for p in existing
        if p.endswith(
            (".ts", ".vue", ".js", ".mjs", ".cjs", ".scss", ".css", ".json", ".html")
        )
        and p not in ("src/schema.d.ts", "package-lock.json")
    ]
    if full or changed & {
        "web/eslint.config.js",
        "web/package.json",
        "web/package-lock.json",
    }:
        commands["web:lint"] = [*lint, "."]
    elif code:
        commands["web:eslint"] = [*lint, "--", *code]
    if full or changed & {
        "web/.prettierignore",
        "web/.prettierrc.json",
        "web/package.json",
        "web/package-lock.json",
    }:
        commands["web:format:check"] = [*fmt, "."]
    elif formatted:
        commands["web:prettier"] = [*fmt, "--", *formatted]

    # related cannot reconstruct removed edges, dynamic views or style/asset
    # imports. For one ordinary source, fall back if Vitest finds no tests.
    if (
        full
        or changed & _FULL_VITEST_TRIGGERS
        or len(code) != len(files)
        or len(code) != 1
        or code[0].startswith(("src/views/", "scripts/"))
        or re.search(
            r"\bimport\s*(?:\(|\.meta\.glob)",
            (web / code[0]).read_text(encoding="utf-8"),
        )
    ):
        commands["web:vitest"] = _VITEST_ALL
    else:
        commands["web:vitest:related"] = [
            *_VITEST,
            "related",
            "--run",
            "--passWithNoTests=false",
            *code,
        ]
    if full or "web:vitest" in commands or any(p.endswith(".vue") for p in files):
        commands["web:build"] = ["node", "node_modules/vite/bin/vite.js", "build"]
    return commands


def _run_command(
    root: Path, label: str, argv: list[str], env: dict[str, str], cancel: Event
) -> TaskResult:
    cwd = root / "web" if label.startswith("web:") else root
    result = _run_process_group(label, argv, cwd=cwd, env=env, cancel=cancel)
    if (
        label == "web:vitest:related"
        and not result.ok
        and "No test files found" in result.output
        and not cancel.is_set()
    ):
        print("Vitest related 未命中，补跑全量前端单测。", flush=True)
        fallback = _run_process_group(
            "web:vitest", _VITEST_ALL, cwd=cwd, env=env, cancel=cancel
        )
        return TaskResult(
            fallback.label,
            fallback.ok,
            result.elapsed + fallback.elapsed,
            fallback.output,
        )
    return result


def _report(results: list[TaskResult], start: float) -> int:
    units = [r for r in results if r.label.startswith("unittest:")]
    failed = [r for r in results if not r.ok]
    if units:
        total = skipped = live = 0
        for r in units:
            ran = re.search(r"^Ran (\d+) tests? in ", r.output, re.M)
            if ran:
                total += int(ran[1])
            if r.ok and (not ran or int(ran[1]) == 0):
                failed.append(
                    TaskResult(r.label, False, r.elapsed, "未检测到 unittest 执行结果")
                )
            reasons = re.findall(r"\.\.\. skipped (.+)$", r.output, re.M)
            for reason in sorted(set(reasons)):
                count = reasons.count(reason)
                skipped += count
                if "显式启用后调用本机真实 Pi 模型" in reason:
                    live += count
                else:
                    print(f"  SKIP  {r.label} ×{count}  {reason}")
        print(
            f"unittest 共 {total}，跳过 {skipped}（真实模型关闭 {live}，其他缺口 {skipped - live}），失败模块 {sum(not r.ok for r in units)}"
        )
        slowest = sorted(units, key=lambda r: -r.elapsed)[:5]
        print(
            "最慢模块: "
            + ", ".join(
                f"{r.label.removeprefix('unittest:')}={r.elapsed:.1f}s" for r in slowest
            )
        )
    checks = [r for r in results if not r.label.startswith("unittest:")]
    if checks:
        print("检查耗时: " + ", ".join(f"{r.label}={r.elapsed:.1f}s" for r in checks))
    elapsed = time.monotonic() - start
    if failed:
        print(
            f"验证未通过（失败 {len(failed)} 项，总耗时 {elapsed:.2f}s）。",
            file=sys.stderr,
        )
        for item in failed:
            print(f"\n--- {item.label} ({item.elapsed:.2f}s) ---", file=sys.stderr)
            print("\n".join(item.output.strip().splitlines()[-45:]), file=sys.stderr)
        return 1
    print(f"所选检查通过（共 {len(results)} 项任务，总墙钟耗时 {elapsed:.2f}s）。")
    return 0


def _check(
    root: Path, changed: set[str], args: argparse.Namespace, start: float
) -> int:
    full = args.full or _requires_full(root, changed)
    if (
        full
        and not args.frontend_only
        and (
            sys.platform != "darwin" or not os.access("/usr/bin/sandbox-exec", os.X_OK)
        )
    ):
        raise RuntimeError(
            "完整后端回归必须在支持 Seatbelt 的 macOS 上运行。可用 --frontend-only 单独检查前端。"
        )
    all_tests = {p.stem for p in (root / "tests").glob("test_*.py")}
    python_bin = _python_bin()
    commands = {}
    tests = set()
    if not args.frontend_only:
        tests = all_tests if full else _derive_backend_tests(root, changed, all_tests)
        if not all_tests and (
            full or any(p.startswith(("tests/", "src/", "scripts/")) for p in changed)
        ):
            raise RuntimeError("未发现后端单测模块。")
        targets = (
            ["src", "tests", "scripts"]
            if full
            else sorted(
                p for p in changed if p.endswith(".py") and (root / p).is_file()
            )
        )
        if targets:
            ruff = str(_ruff_bin(python_bin))
            commands["ruff:check"] = [ruff, "check", "--", *targets]
            commands["ruff:format"] = [ruff, "format", "--check", "--", *targets]
        if full or changed & _SITE_FILES:
            commands["node:site.test.mjs"] = ["node", "--test", "tests/site.test.mjs"]
        if full or changed & _BROWSER_FILES:
            commands["node:browser"] = ["node", "--check", "tests/browser.cjs"]
        if full or "src/bugpilot/pi/bugpilot_guard.ts" in changed:
            commands["node:guard"] = [
                "node",
                "--check",
                "src/bugpilot/pi/bugpilot_guard.ts",
            ]
    if not args.backend_only:
        commands.update(_web_commands(root, changed, full))
    if args.skip_web_build and commands.pop("web:build", None):
        print("已显式跳过 web:build，本次仅作局部验证。")
    if args.frontend_only or args.backend_only:
        print("本次仅验证" + ("前端" if args.frontend_only else "后端") + "。")
    if not tests and not commands:
        if args.frontend_only or args.backend_only:
            raise ValueError("所选范围没有可执行的检查。")
        print("[L0] 纯说明文字改动，无需运行单测。")
        return 0

    needs_node = any(argv[0] == "node" for argv in commands.values()) or bool(
        tests
        & {
            "test_pi_agent",
            "test_wechat_preview",
            "test_build_preview",
            "test_android_preview",
            "test_ios_preview",
            "test_static_preview",
        }
    )
    node_dir = _node_bin_dir(root) if needs_node or tests else None
    if needs_node and node_dir is None:
        raise RuntimeError("未找到 .node-version 指定的 Node.js，请核对版本和 PATH。")
    env = _clean_base_env(node_dir)
    if args.staged and any(cmd.startswith("web:") for cmd in commands):
        # Vite and Vitest write caches below node_modules. Don't share the
        # caller's writable dependency directory with the staged checkout.
        shutil.copytree(
            ROOT / "web/node_modules",
            root / "web/node_modules",
            symlinks=True,
            ignore=shutil.ignore_patterns(".vite", ".vite-temp"),
        )
    for key, argv in commands.items():
        if key.startswith("web:") and not (root / "web" / argv[1]).is_file():
            raise RuntimeError(f"{key} 缺少 {argv[1]}，请检查前端依赖。")

    mode = "L2" if full else "L1"
    source = "--full" if args.full else "--staged" if args.staged else "incremental"
    print(
        f"[{mode} {source}] 并行度={args.jobs} | 后端单测模块={len(tests)}/{len(all_tests)}",
        flush=True,
    )
    results = []
    cancel = Event()
    build = commands.pop("web:build", None)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        futures = []
        try:
            for mod in sorted(
                tests, key=lambda m: (-_MODULE_WEIGHTS.get(m, _DEFAULT_WEIGHT), m)
            ):
                futures.append(
                    pool.submit(
                        _run_isolated_unittest, root, python_bin, mod, env, cancel
                    )
                )
            for label, argv in commands.items():
                task_env = (
                    dict(env, BUGPILOT_SCHEMA_PYTHON=str(python_bin))
                    if label == "web:schema:check"
                    else env
                )
                futures.append(
                    pool.submit(_run_command, root, label, argv, task_env, cancel)
                )
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                if not result.ok:
                    print(f"  FAIL  {result.elapsed:5.2f}s  {result.label}", flush=True)
        except BaseException:
            cancel.set()
            for future in futures:
                future.cancel()
            raise

    if build and all(r.ok for r in results):
        results.append(_run_command(root, "web:build", build, env, cancel))
    return _report(results, start)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BugPilot 增量（L0/L1）与多核并行全量（L2）验证"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--staged", action="store_true", help="检查 Git 暂存区快照")
    mode.add_argument(
        "--files", nargs="+", metavar="PATH", help="指定相对当前目录或绝对文件路径"
    )
    mode.add_argument("--full", action="store_true", help="运行 L2 全量回归")
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=min(4, max(2, os.cpu_count() or 4)),
        help="并行工作线程上限",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument(
        "--backend-only", action="store_true", help="仅执行后端检查与单测"
    )
    scope.add_argument("--frontend-only", action="store_true", help="仅执行前端检查")
    parser.add_argument(
        "--skip-web-build", action="store_true", help="显式省略 Vite 构建，仅作局部验证"
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs 必须为正数")
    start = time.monotonic()
    try:
        if args.full:
            return _check(ROOT, set(), args, start)
        initial = _staged_diff() if args.staged else None
        changed = set(
            _explicit_paths(args.files)
            if args.files
            else _collect_git_changes(staged=args.staged)
        )
        if not changed:
            print("未检测到待验证的改动（如需全量回归请加 --full）。")
            return 0
        if not args.staged:
            return _check(ROOT, changed, args, start)
        with tempfile.TemporaryDirectory(prefix="bp-index-") as tmp:
            root = Path(tmp).resolve()
            _export_index(root, changed)
            if initial != _staged_diff():
                raise RuntimeError("导出时暂存区发生变化，请重新验证。")
            result = _check(root, changed, args, start)
            if not result and initial != _staged_diff():
                raise RuntimeError("验证期间暂存区发生变化，请重新验证。")
            return result
    except KeyboardInterrupt:
        print("验证已取消。", file=sys.stderr)
        return 130
    except (
        OSError,
        ValueError,
        RuntimeError,
        SyntaxError,
        subprocess.SubprocessError,
    ) as exc:
        print(f"验证失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
