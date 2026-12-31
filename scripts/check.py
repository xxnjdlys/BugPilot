"""Unified incremental (L0/L1) and parallel full-regression (L2) verifier for BugPilot."""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "bugpilot"
TESTS_DIR = ROOT / "tests"
WEB_DIR = ROOT / "web"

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
        "web/src/schema.d.ts",
        "web/src/main.ts",
        "web/src/styles.scss",
        "web/tests/fixtures.ts",
        ".node-version",
    }
)

_STRIP_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "BUGPILOT_HOME",
    "BUGPILOT_PREVIEWS",
    "BUGPILOT_WORKTREES",
    "BUGPILOT_CACHE",
    "BUGPILOT_PREVIEW_ID",
    "BUGPILOT_PREVIEW_COMMIT",
    "BUGPILOT_LIVE_TEST",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@dataclass(frozen=True)
class TaskResult:
    label: str
    ok: bool
    elapsed: float
    output: str


def _python_bin() -> tuple[Path, bool]:
    venv_py = ROOT / ".venv" / "bin" / "python"
    if venv_py.is_file() and os.access(venv_py, os.X_OK):
        return venv_py, True
    return Path(sys.executable), False


def _ruff_bin(python_bin: Path) -> Path | None:
    candidates = [
        ROOT / ".venv" / "bin" / "ruff",
        python_bin.resolve().parent / "ruff",
    ]
    found_on_path = shutil.which("ruff")
    if found_on_path:
        candidates.append(Path(found_on_path))
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _declared_node_version() -> str:
    pin = ROOT / ".node-version"
    return pin.read_text(encoding="utf-8").strip() if pin.is_file() else ""


def _node_bin_dir() -> Path:
    wanted = _declared_node_version()
    current = shutil.which("node")
    if current:
        if not wanted:
            return Path(current).resolve().parent
        try:
            proc = subprocess.run(
                [current, "-v"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip().lstrip("v") == wanted:
                return Path(current).resolve().parent
        except OSError:
            pass

    if wanted:
        prefixes: list[Path] = []
        env_prefix = os.environ.get("N_PREFIX", "").strip()
        if env_prefix:
            prefixes.append(Path(env_prefix))
        prefixes.append(Path.home() / ".n")
        try:
            pw_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
            prefixes.append(pw_home / ".n")
        except (KeyError, AttributeError):
            pass
        prefixes.extend((Path("/opt/homebrew"), Path("/usr/local")))
        for prefix in dict.fromkeys(prefixes):
            node_exe = prefix / "n" / "versions" / "node" / wanted / "bin" / "node"
            if node_exe.is_file() and os.access(node_exe, os.X_OK):
                return node_exe.parent

    raise RuntimeError(
        f"未找到 .node-version 要求的 Node.js {wanted or '运行时'}，请先通过 n 确认本机已安装该版本。"
    )


def _clean_base_env(extra_path: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in _STRIP_ENV_KEYS:
        env.pop(key, None)
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"
    if extra_path is not None:
        env["PATH"] = f"{extra_path}{os.pathsep}{env.get('PATH', '')}"
    return env


def _run_process_group(
    label: str,
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float = 120.0,
) -> TaskResult:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        elapsed = time.perf_counter() - t0
        return TaskResult(label, proc.returncode == 0, elapsed, out)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        elapsed = time.perf_counter() - t0
        return TaskResult(
            label,
            False,
            elapsed,
            f"[TIMEOUT > {timeout:.0f}s] {' '.join(argv)}\n{out}",
        )
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise


def _run_isolated_unittest(
    python_bin: Path,
    module_name: str,
    *,
    timeout: float = 240.0,
) -> TaskResult:
    with tempfile.TemporaryDirectory(prefix=f"bp-chk-{module_name}-") as tmp:
        tmp_root = Path(tmp).resolve()
        (tmp_root / "tmp").mkdir(mode=0o700, exist_ok=True)
        env = _clean_base_env()
        env.update(
            {
                "PYTHONPATH": f"{ROOT / 'src'}{os.pathsep}{TESTS_DIR}",
                "TMPDIR": str(tmp_root / "tmp"),
                "XDG_DATA_HOME": str(tmp_root / "xdg-data"),
                "XDG_CONFIG_HOME": str(tmp_root / "xdg-config"),
                "XDG_CACHE_HOME": str(tmp_root / "xdg-cache"),
            }
        )
        return _run_process_group(
            f"unittest:{module_name}",
            [str(python_bin), "-m", "unittest", f"tests.{module_name}"],
            cwd=ROOT,
            env=env,
            timeout=timeout,
        )


def _collect_git_changes(*, staged: bool) -> list[str]:
    env = _clean_base_env()
    if staged:
        check = subprocess.run(
            ["git", "--no-optional-locks", "diff", "--cached", "--check"],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if check.returncode != 0:
            sys.stderr.write(check.stdout + check.stderr)
            raise RuntimeError("git diff --cached --check 未通过（含空白或冲突标记）。")
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "diff",
                "--cached",
                "--name-status",
                "-z",
            ],
            cwd=ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )
        tokens = [tok for tok in proc.stdout.split("\0") if tok]
        paths: list[str] = []
        idx = 0
        while idx < len(tokens):
            status = tokens[idx]
            if status.startswith(("R", "C")) and idx + 2 < len(tokens):
                paths.extend((tokens[idx + 1], tokens[idx + 2]))
                idx += 3
            elif idx + 1 < len(tokens):
                paths.append(tokens[idx + 1])
                idx += 2
            else:
                break
        return sorted(set(paths))

    proc = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
        ],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    entries = proc.stdout.split("\0")
    paths = []
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        if len(entry) < 4:
            idx += 1
            continue
        xy = entry[:2]
        path = entry[3:]
        paths.append(path)
        if ("R" in xy or "C" in xy) and idx + 1 < len(entries) and entries[idx + 1]:
            paths.append(entries[idx + 1])
            idx += 2
        else:
            idx += 1
    return sorted(set(paths))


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
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return set()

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


def _all_test_modules() -> list[str]:
    return sorted(p.stem for p in TESTS_DIR.glob("test_*.py"))


def _derive_backend_tests(changed: list[str], all_tests: list[str]) -> list[str]:
    all_set = set(all_tests)
    if any(p in _L2_FOUNDATION_FILES for p in changed):
        return all_tests

    changed_src_mods = {mod for p in changed if (mod := _src_module_key(p)) is not None}
    if len(changed_src_mods) >= 3:
        return all_tests

    selected: set[str] = set()
    backend_touched = False

    for path in changed:
        if path in {
            "src/bugpilot/api.py",
            "src/bugpilot/models.py",
            "scripts/openapi.py",
        }:
            backend_touched = True
            selected.update(_API_CONTRACT_BUNDLE & all_set)
        if path.startswith("src/bugpilot/plugin_assets/"):
            backend_touched = True
            selected.update({"test_agent_connect", "test_mcp"} & all_set)
        elif path == "src/bugpilot/project_views.py":
            backend_touched = True
            selected.update({"test_api", "test_lists", "test_install"} & all_set)
        elif path in {"src/bugpilot/site.mjs", "tests/site.test.mjs"}:
            selected.update({"test_site"} & all_set)
        elif path == "tests/linux_host.sh":
            selected.update({"test_linux_host"} & all_set)
        elif path in {"scripts/install.py", "scripts/package.py", "tests/release.py"}:
            backend_touched = True
            selected.update({"test_install", "test_domain", "test_cli"} & all_set)
        elif path in {"scripts/check.py", "AGENTS.md"}:
            selected.update({"test_repair"} & all_set)
        elif path.startswith("tests/") and path.endswith(".py"):
            stem = Path(path).stem
            if stem in all_set:
                selected.add(stem)
            elif stem == "pi_stub":
                selected.update({"test_pi_agent", "test_worker", "test_cli"} & all_set)
            elif stem == "browser":
                selected.update({"test_api"} & all_set)

    if changed_src_mods:
        backend_touched = True
        src_files: dict[str, Path] = {}
        for py in SRC_PKG.rglob("*.py"):
            rel = py.relative_to(ROOT).as_posix()
            if mod_key := _src_module_key(rel):
                src_files[mod_key] = py
        known_mods = set(src_files)
        src_imports = {
            mod: _extract_bugpilot_imports(py, mod, known_mods)
            for mod, py in src_files.items()
        }
        test_imports = {
            t: _extract_bugpilot_imports(TESTS_DIR / f"{t}.py", None, known_mods)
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
            if mod in {"api", "models"}:
                # Handled by _API_CONTRACT_BUNDLE above; do not pull in every
                # preview suite that merely imports create_app() or Pydantic models.
                continue
            if mod == "mcp_server":
                selected.add("test_mcp")
                continue
            if mod == "operations":
                selected.update({"test_api", "test_mcp"} & all_set)
                continue
            affected = {mod} | {
                s
                for s, deps in src_imports.items()
                if mod in deps and s not in _IMPORT_HUBS
            }
            for test_mod, t_deps in test_imports.items():
                if t_deps & affected:
                    selected.add(test_mod)
            if mod in src_imports.get("api", set()):
                selected.add("test_api")
            if mod in src_imports.get("mcp_server", set()):
                selected.add("test_mcp")
            if mod in src_imports.get("operations", set()):
                selected.update({"test_api", "test_mcp"} & all_set)
            if mod in cli_hubs or any(
                mod in src_imports.get(h, set()) for h in cli_hubs
            ):
                selected.add("test_cli")
            if mod == "worker" or mod in src_imports.get("worker", set()):
                selected.update({"test_worker", "test_release_merge"} & all_set)
            if mod == "preview" or mod in src_imports.get("preview", set()):
                selected.update({"test_preview", "test_build_preview"} & all_set)

            stem = mod.rsplit(".", 1)[-1]
            if stem and stem != "__init__":
                for test_mod in all_tests:
                    tokens = test_mod.removeprefix("test_").split("_")
                    if test_mod == f"test_{stem}" or stem in tokens:
                        selected.add(test_mod)

    if backend_touched and not selected:
        return all_tests

    return sorted(
        selected & all_set,
        key=lambda m: (-_MODULE_WEIGHTS.get(m, _DEFAULT_WEIGHT), m),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="BugPilot 智能增量（L0/L1）与多核并行全量（L2）验证工具"
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--staged", action="store_true", help="按 Git 暂存区改动运行提交前门禁验证"
    )
    mode_group.add_argument(
        "--files",
        nargs="+",
        metavar="PATH",
        help="显式指定变更相对路径列表（不调用 git）",
    )
    mode_group.add_argument(
        "--full", action="store_true", help="运行 L2 多核并行全量回归验证"
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=min(4, max(2, os.cpu_count() or 4)),
        help="并行工作线程上限（默认 4，规避 macOS sandbox-exec / git 内核锁争用）",
    )
    parser.add_argument(
        "--backend-only", action="store_true", help="仅执行后端检查与单测"
    )
    parser.add_argument("--frontend-only", action="store_true", help="仅执行前端检查")
    parser.add_argument(
        "--skip-web-build", action="store_true", help="--full 模式下跳过最终 vite build"
    )
    args = parser.parse_args(argv)

    t_start = time.perf_counter()
    python_bin, has_venv = _python_bin()
    ruff_bin = _ruff_bin(python_bin)
    all_tests = _all_test_modules()

    if args.full:
        changed: list[str] = []
    elif args.files is not None:
        changed = sorted(
            {Path(p).as_posix().lstrip("./") for p in args.files if p.strip()}
        )
    else:
        changed = _collect_git_changes(staged=args.staged)
        if not changed:
            print("未检测到待验证的改动（如需全量回归请加 --full）。")
            return 0

    # Determine required tasks.
    run_backend = not args.frontend_only
    run_frontend = not args.backend_only

    selected_tests: list[str] = []
    ruff_targets: list[str] = []
    run_site_mjs = False
    run_schema_check = False
    run_vue_tsc = False
    run_web_build = False
    eslint_rel_files: list[str] = []
    prettier_rel_files: list[str] = []
    vitest_mode: str = "none"  # "none" | "related" | "full"
    vitest_rel_files: list[str] = []

    if args.full:
        if run_backend:
            selected_tests = sorted(
                all_tests,
                key=lambda m: (-_MODULE_WEIGHTS.get(m, _DEFAULT_WEIGHT), m),
            )
            ruff_targets = ["src", "tests", "scripts"]
            run_site_mjs = (TESTS_DIR / "site.test.mjs").is_file()
        if run_frontend:
            run_schema_check = has_venv
            run_vue_tsc = True
            vitest_mode = "full"
            run_web_build = not args.skip_web_build
    else:
        existing = [p for p in changed if (ROOT / p).is_file()]
        if run_backend:
            selected_tests = _derive_backend_tests(changed, all_tests)
            ruff_targets = [p for p in existing if p.endswith(".py")]
            if any(
                p in {"src/bugpilot/site.mjs", "tests/site.test.mjs"} for p in changed
            ):
                run_site_mjs = (TESTS_DIR / "site.test.mjs").is_file()

        if run_frontend:
            api_contract_changed = any(
                p
                in {
                    "src/bugpilot/api.py",
                    "src/bugpilot/models.py",
                    "scripts/openapi.py",
                }
                for p in changed
            )
            web_changed = [p for p in changed if p.startswith("web/")]
            web_existing_rel = [
                p.removeprefix("web/") for p in existing if p.startswith("web/")
            ]
            if (
                api_contract_changed
                or "web/src/schema.d.ts" in changed
                or "web/scripts/schema.mjs" in changed
            ):
                run_schema_check = has_venv
            if api_contract_changed or any(
                p.endswith((".vue", ".ts"))
                or p in {"web/tsconfig.json", "web/package.json"}
                for p in changed
            ):
                run_vue_tsc = True

            eslint_rel_files = [
                rel
                for rel in web_existing_rel
                if rel.endswith((".ts", ".vue", ".js", ".mjs"))
                and rel != "src/schema.d.ts"
            ]
            prettier_rel_files = [
                rel
                for rel in web_existing_rel
                if rel.endswith(
                    (".ts", ".vue", ".js", ".mjs", ".scss", ".css", ".json", ".html")
                )
            ]

            if any(p in _FULL_VITEST_TRIGGERS for p in changed):
                vitest_mode = "full"
            elif web_changed:
                rel_candidates = [
                    rel
                    for rel in web_existing_rel
                    if rel.endswith((".ts", ".vue", ".js", ".mjs"))
                ]
                if rel_candidates:
                    vitest_mode = "related"
                    vitest_rel_files = rel_candidates

            if any(
                p
                in {
                    "web/package.json",
                    "web/package-lock.json",
                    "web/vite.config.ts",
                    "web/index.html",
                }
                for p in changed
            ):
                run_web_build = not args.skip_web_build

    needs_node = (
        run_site_mjs
        or run_schema_check
        or run_vue_tsc
        or run_web_build
        or vitest_mode != "none"
        or bool(eslint_rel_files)
        or bool(prettier_rel_files)
        or (args.full and run_frontend)
    )
    node_dir = _node_bin_dir() if needs_node else None
    base_env = _clean_base_env(node_dir)

    has_any_task = bool(
        selected_tests
        or ruff_targets
        or run_site_mjs
        or run_schema_check
        or run_vue_tsc
        or run_web_build
        or vitest_mode != "none"
        or eslint_rel_files
        or prettier_rel_files
        or (args.full and run_frontend)
    )
    if not has_any_task:
        elapsed = time.perf_counter() - t_start
        print(f"[L0] 纯文档或非执行资产变更，无需运行单测（{elapsed:.2f}s）。")
        return 0

    mode_tag = (
        "L2 --full"
        if args.full
        else ("L1 --staged" if args.staged else "L1 incremental")
    )
    print(
        f"[{mode_tag}] 并行度={args.jobs} | 后端单测模块={len(selected_tests)}/{len(all_tests)}",
        flush=True,
    )

    results: list[TaskResult] = []
    unit_results: list[TaskResult] = []

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures: dict[Future[TaskResult], str] = {}

        # 1. Backend unittest modules (LPT order).
        for mod in selected_tests:
            fut = pool.submit(_run_isolated_unittest, python_bin, mod)
            futures[fut] = f"unittest:{mod}"

        # 2. Ruff lint & format check.
        if ruff_targets:
            if ruff_bin is None:
                print(
                    "未找到 ruff 可执行文件，请检查 pyenv / 开发环境。", file=sys.stderr
                )
                return 1
            futures[
                pool.submit(
                    _run_process_group,
                    "ruff:check",
                    [str(ruff_bin), "check", "--", *ruff_targets],
                    cwd=ROOT,
                    env=base_env,
                )
            ] = "ruff:check"
            futures[
                pool.submit(
                    _run_process_group,
                    "ruff:format",
                    [str(ruff_bin), "format", "--check", "--", *ruff_targets],
                    cwd=ROOT,
                    env=base_env,
                )
            ] = "ruff:format"

        # 3. Edge Worker site.test.mjs.
        if run_site_mjs:
            futures[
                pool.submit(
                    _run_process_group,
                    "node:site.test.mjs",
                    ["node", "--test", "tests/site.test.mjs"],
                    cwd=ROOT,
                    env=base_env,
                )
            ] = "node:site.test.mjs"

        # 4. Frontend read-only checks (parallelized!).
        if run_schema_check:
            futures[
                pool.submit(
                    _run_process_group,
                    "web:schema:check",
                    ["node", "scripts/schema.mjs", "--check"],
                    cwd=WEB_DIR,
                    env=base_env,
                )
            ] = "web:schema:check"

        if args.full and run_frontend:
            futures[
                pool.submit(
                    _run_process_group,
                    "web:lint",
                    ["npm", "run", "lint"],
                    cwd=WEB_DIR,
                    env=base_env,
                )
            ] = "web:lint"
            futures[
                pool.submit(
                    _run_process_group,
                    "web:format:check",
                    ["npm", "run", "format:check"],
                    cwd=WEB_DIR,
                    env=base_env,
                )
            ] = "web:format:check"
        else:
            if eslint_rel_files:
                futures[
                    pool.submit(
                        _run_process_group,
                        "web:eslint",
                        ["./node_modules/.bin/eslint", "--", *eslint_rel_files],
                        cwd=WEB_DIR,
                        env=base_env,
                    )
                ] = "web:eslint"
            if prettier_rel_files:
                futures[
                    pool.submit(
                        _run_process_group,
                        "web:prettier",
                        [
                            "./node_modules/.bin/prettier",
                            "--check",
                            "--",
                            *prettier_rel_files,
                        ],
                        cwd=WEB_DIR,
                        env=base_env,
                    )
                ] = "web:prettier"

        if run_vue_tsc:
            futures[
                pool.submit(
                    _run_process_group,
                    "web:typecheck",
                    ["./node_modules/.bin/vue-tsc", "--noEmit"],
                    cwd=WEB_DIR,
                    env=base_env,
                )
            ] = "web:typecheck"

        if vitest_mode == "full":
            futures[
                pool.submit(
                    _run_process_group,
                    "web:vitest",
                    ["./node_modules/.bin/vitest", "run"],
                    cwd=WEB_DIR,
                    env=base_env,
                )
            ] = "web:vitest"
        elif vitest_mode == "related" and vitest_rel_files:
            futures[
                pool.submit(
                    _run_process_group,
                    "web:vitest:related",
                    [
                        "./node_modules/.bin/vitest",
                        "related",
                        "--run",
                        *vitest_rel_files,
                    ],
                    cwd=WEB_DIR,
                    env=base_env,
                )
            ] = "web:vitest:related"

        for fut in as_completed(futures):
            res = fut.result()
            results.append(res)
            if res.label.startswith("unittest:"):
                unit_results.append(res)
            if not res.ok:
                print(f"  FAIL  {res.elapsed:5.2f}s  {res.label}", flush=True)

    failed = [r for r in results if not r.ok]

    # Run vite build sequentially after parallel read-only checks to avoid web/dist races.
    if not failed and run_web_build:
        build_res = _run_process_group(
            "web:build",
            ["./node_modules/.bin/vite", "build"],
            cwd=WEB_DIR,
            env=base_env,
            timeout=120.0,
        )
        results.append(build_res)
        if not build_res.ok:
            failed.append(build_res)
            print(f"  FAIL  {build_res.elapsed:5.2f}s  {build_res.label}", flush=True)

    total_elapsed = time.perf_counter() - t_start

    if unit_results:
        slowest = sorted(unit_results, key=lambda r: -r.elapsed)[:5]
        top_summary = ", ".join(
            f"{r.label.removeprefix('unittest:')}={r.elapsed:.1f}s" for r in slowest
        )
        print(f"最慢模块: {top_summary}")

    non_unit = [r for r in results if not r.label.startswith("unittest:")]
    if non_unit:
        other_summary = ", ".join(
            f"{r.label}={r.elapsed:.1f}s"
            for r in sorted(non_unit, key=lambda r: -r.elapsed)
        )
        print(f"检查耗时: {other_summary}")

    if failed:
        print(
            f"\n验证未通过（失败 {len(failed)} 项，总耗时 {total_elapsed:.2f}s）：",
            file=sys.stderr,
        )
        for item in failed:
            print(f"\n--- {item.label} ({item.elapsed:.2f}s) ---", file=sys.stderr)
            tail = "\n".join(item.output.strip().splitlines()[-45:])
            print(tail, file=sys.stderr)
        return 1

    print(
        f"全部检查通过（共 {len(results)} 项任务，总墙钟耗时 {total_elapsed:.2f}s）。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
