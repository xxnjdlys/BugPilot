"""Read-only Git inventory and conservative, shell-free validation plans."""

import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tomllib
from urllib.parse import unquote, urlparse

from . import host
from .isolation import BRANCH_PREFIX

RESERVED_BRANCH = BRANCH_PREFIX.rstrip("/")

_SYSTEM = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
_BREW = (Path("/opt/homebrew"), Path("/usr/local"))
_HOST_BIN = (*(str(root / "bin") for root in _BREW), *_SYSTEM)
_JVM_ROOTS = (Path("/Library/Java/JavaVirtualMachines"),)
_STUDIO_APPS = (Path("/Applications/Android Studio.app"),)
_SANDBOX = Path("/usr/bin/sandbox-exec")
_VERSION_LIBS = (
    "gettext",
    "openssl@3",
    "icu4c",
    "icu4c@78",
    "libuv",
    "simdjson",
    "simdutf",
    "brotli",
    "c-ares",
    "nghttp2",
    "libnghttp2",
    "libnghttp3",
    "libngtcp2",
    "uvwasi",
    "llhttp",
    "ada",
    "ada-url",
    "hdrhistogram_c",
    "merve",
    "nbytes",
    "zstd",
    "sqlite",
    "xz",
    "bzip2",
    "mpdecimal",
    "libffi",
)
_GUIDES = (
    "AGENTS.override.md",
    "AGENTS.md",
    "CLAUDE.md",
    ".github/copilot-instructions.md",
)
_VERSION = r"[0-9]{1,6}(?:\.[0-9]{1,6}){0,2}"
_MAX_METADATA = 2 * 1024 * 1024


def _under(path, root):
    return path.resolve().is_relative_to(root)


def _contained(path, scope):
    """Return a canonical path inside a fixed, non-redirected installation scope."""
    try:
        if (
            not path.is_absolute()
            or os.pathsep in str(path)
            or scope.resolve(strict=True) != scope
        ):
            return None
        target = path.resolve(strict=True)
        return target if target.is_relative_to(scope) else None
    except (OSError, RuntimeError):
        return None


def _executable(path, scope):
    target = _contained(path, scope)
    return (
        target if target and target.is_file() and os.access(target, os.X_OK) else None
    )


def _brew_scope(target, formula_pattern):
    for root in _BREW:
        cellar = root / "Cellar"
        if target.is_relative_to(cellar):
            parts = target.relative_to(cellar).parts
            if (
                len(parts) >= 3
                and re.fullmatch(formula_pattern, parts[0])
                and re.fullmatch(r"\d[\w.+-]*", parts[1])
            ):
                return cellar / parts[0] / parts[1]
    return None


def _host_tool(path, kind):
    if kind == "python":
        valid_name = bool(re.fullmatch(r"python(?:3(?:\.\d+)?)?", path.name))
    else:
        valid_name = path.name == kind
    if (
        not valid_name
        or str(path.parent) not in _HOST_BIN
        or not _contained(path.parent, path.parent)
    ):
        return None
    direct = _executable(path, path.parent)
    if direct and direct.name == kind:
        return direct, path.parent
    try:
        target = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    formula = {
        "node": r"node(?:@\d+)?",
        "python": r"python(?:@\d+\.\d+)?",
        "git": "git",
    }[kind]
    scope = _brew_scope(target, formula)
    if kind == "python" and scope is None:
        framework = Path("/Library/Frameworks/Python.framework/Versions")
        if target != framework and target.is_relative_to(framework):
            version = target.relative_to(framework).parts[0]
            if re.fullmatch(r"\d+\.\d+", version):
                scope = framework / version
    name = r"python(?:3(?:\.\d+)?)?" if kind == "python" else kind
    in_bin = bool(
        scope
        and (
            target.parent in (scope / "bin", scope / "libexec/bin")
            or (
                kind == "python"
                and target.parent.name == "bin"
                and target.is_relative_to(
                    scope / "Frameworks/Python.framework/Versions"
                )
            )
        )
    )
    if (
        scope
        and in_bin
        and re.fullmatch(name, target.name)
        and _executable(target, scope)
    ):
        return target, scope
    return None


def _probe(argv, cwd=Path("/"), extra=None):
    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            env={"PATH": os.pathsep.join(_SYSTEM), "LC_ALL": "C", **(extra or {})},
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.rstrip("\n") if result.returncode == 0 else ""


def _version_probe(executable, scope, *, python=False):
    # Revalidate immediately before spawning, and execute only the canonical file.
    target = _executable(executable, scope)
    if not target or sys.platform != "darwin" or not os.access(_SANDBOX, os.X_OK):
        return ""
    read_scopes = [
        Path("/System/Library"),
        Path("/Library/Apple/System/Library"),
        Path("/usr/lib"),
        scope,
    ]
    lib_aliases = []
    # Homebrew builds and pyenv may link these exact formula installations at startup.
    for root in _BREW:
        for name in _VERSION_LIBS:
            alias = root / "opt" / name / "lib"
            try:
                lib = alias.resolve(strict=True)
            except (OSError, RuntimeError):
                continue
            brew_scope = _brew_scope(lib, re.escape(name))
            if brew_scope and lib == brew_scope / "lib":
                read_scopes.append(lib)
                lib_aliases.append(alias)
    metadata = dict.fromkeys(
        parent
        for directory in (*read_scopes, *lib_aliases)
        for parent in directory.parents
    )
    executable_rule = f"(literal {json.dumps(str(target))})"
    reads = " ".join(
        f"(subpath {json.dumps(str(directory))})" for directory in read_scopes
    )
    ancestors = " ".join(
        f"(literal {json.dumps(str(directory))})" for directory in metadata
    )
    profile = f"""(version 1)
(deny default)
(allow process-exec {executable_rule})
(allow file-read* (literal "/") (literal "/dev/null") (literal "/dev/urandom") {reads})
(allow file-read-metadata {ancestors})
(allow sysctl-read)
"""
    args = ("-I", "-S") if python else ()
    return _probe([str(_SANDBOX), "-p", profile, str(target), *args, "--version"])


def _git(path, *args):
    git = next(
        (
            tool
            for folder in _HOST_BIN
            if (tool := _host_tool(Path(folder) / "git", "git"))
        ),
        None,
    )
    if not git:
        raise ValueError("未找到本机 Git")
    return _probe(
        [str(git[0]), *args],
        path,
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
        },
    )


def _git_root(path):
    try:
        location = path.resolve(strict=True)
        if location.is_file():
            location = location.parent
        root = _git(location, "rev-parse", "--path-format=absolute", "--show-toplevel")
        if not root:
            raise ValueError("路径不在可用的 Git 工作树中")
        root = Path(root).resolve(strict=True)
        if not location.is_relative_to(root):
            raise ValueError("路径不在 Git 根目录内")
        return root, location
    except (OSError, RuntimeError) as exc:
        raise ValueError("不能解析 Git 工作树路径") from exc


_MAIN = ("develop", "master", "main")


def _all_branches(root):
    names = _git(root, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    return [name for name in names.splitlines() if name]


def reserved_branch_conflict(names: list[str]) -> str | None:
    """Return the first local branch colliding with the `bugpilot/` ref namespace."""
    reserved = RESERVED_BRANCH.casefold()
    return next((name for name in names if name.casefold() == reserved), None)


def reserved_branch_message(branch: str) -> str:
    return (
        f"仓库存在名为 {branch} 的本地分支，与修复分支前缀 {BRANCH_PREFIX} 冲突，"
        "请先重命名该分支"
    )


def is_reserved_branch_blocker(message: str) -> bool:
    return f"与修复分支前缀 {BRANCH_PREFIX} 冲突" in message


def _branches(root):
    # Local branches in `git branch` order; BugPilot's own repair branches and the
    # colliding namespace name (`bugpilot`) never qualify.
    prefix = BRANCH_PREFIX.casefold()
    reserved = RESERVED_BRANCH.casefold()
    return [
        name
        for name in _all_branches(root)
        if name.casefold() != reserved and not name.casefold().startswith(prefix)
    ]


def default_branch(names: list[str]) -> str:
    """develop, master or main if one exists, otherwise the first listed branch."""
    prefix = BRANCH_PREFIX.casefold()
    reserved = RESERVED_BRANCH.casefold()
    usable = [
        name
        for name in names
        if name.casefold() != reserved and not name.casefold().startswith(prefix)
    ]
    return next((name for name in _MAIN if name in usable), usable[0] if usable else "")


def branches(path: Path) -> list[str]:
    """Candidate main branches of the registered repository at `path`, read-only."""
    root, _ = _git_root(path)
    if root != path:
        raise ValueError("仓库根与登记路径不一致")
    return _branches(root)


def _version(raw):
    if not re.fullmatch(_VERSION, raw):
        raise ValueError("只支持稳定数字版本")
    return tuple(int(part) for part in (raw.split(".") + ["0", "0"])[:3])


def _prefix(spec):
    lower = _version(spec)
    width = len(spec.split("."))
    return lambda candidate: candidate[:width] == lower[:width]


def _constraints(raw, *, python=False):
    """Parse common stable npm/PEP 440/Dart ranges; reject unknown syntax."""
    if not isinstance(raw, str) or len(raw) > 256 or not raw.isprintable():
        raise ValueError("版本表达式过长或包含控制字符")

    def clause(token):
        match = re.fullmatch(
            r"(\^|~=|~|!=|==|>=|<=|>|<|=)?v?(\d+(?:\.\d+){0,2})(?:\.([xX*]))?", token
        )
        if not match:
            if token in ("*", "x", "X") and not python:
                return lambda actual: True
            raise ValueError("不支持的版本表达式")
        op, text, wildcard = match.groups()
        low = _version(text)
        count = len(text.split("."))
        if wildcard:
            valid_ops = ("==", "!=") if python else (None, "=", "==", "!=")
            if count >= 3 or op not in valid_ops:
                raise ValueError("不支持的通配版本")
            return lambda actual: _prefix(text)(actual) != (op == "!=")
        if python and op not in {"==", "!=", "~=", ">=", "<=", ">", "<"}:
            raise ValueError("不支持的 Python 版本运算符")
        if op in ("^", "~", "~="):
            if op == "~=" and (not python or count < 2):
                raise ValueError("不支持的兼容表达式")
            if op == "^":
                index = next((i for i, part in enumerate(low) if part), count - 1)
            elif op == "~=":
                index = count - 2
            else:
                index = min(1, count - 1)
            high = low[:index] + (low[index] + 1,) + (0,) * (2 - index)
            return lambda actual: low <= actual < high
        if op == "!=":
            return lambda actual: actual != low
        if op == ">=":
            return lambda actual: actual >= low
        if op == "<":
            return lambda actual: actual < low
        if op == ">":
            return lambda actual: (
                actual > low if python or count == 3 else actual[:count] > low[:count]
            )
        if op == "<=":
            return lambda actual: (
                actual <= low if python or count == 3 else actual[:count] <= low[:count]
            )
        if python:
            if op != "==":
                raise ValueError("不支持的 Python 版本运算符")
            return lambda actual: actual == low
        return _prefix(text)

    if not raw.strip() or (python and "||" in raw):
        raise ValueError("无效版本约束")
    alternatives = []
    for part in raw.split("||"):
        hyphen = re.fullmatch(rf"\s*v?({_VERSION})\s+-\s+v?({_VERSION})\s*", part)
        if hyphen and not python:
            part = f">={hyphen[1]} <={hyphen[2]}"
        tokens = (
            re.sub(r"([<>=~^!]+)\s+", r"\1", part.strip()).replace(",", " ").split()
        )
        if not tokens:
            raise ValueError("无效版本范围")
        alternatives.append([clause(token) for token in tokens])
    return lambda actual: any(
        all(test(actual) for test in group) for group in alternatives
    )


class _Plan:
    def __init__(self, root):
        self.root = root
        self.home = Path.home().resolve()
        self.blockers = []
        self.checks = []
        self.managers = []
        self.bins = []
        self.extra_env = {}
        self.stack = "unknown"

    def block(self, reason):
        if reason not in self.blockers:
            self.blockers.append(reason)

    def file(self, relative):
        path = self.root / relative
        try:
            mode = path.lstat().st_mode
            if not stat.S_ISREG(mode) or not _under(path, self.root):
                self.block(f"不读取不安全的元数据路径：{relative}")
                return None
            return path
        except FileNotFoundError:
            return None
        except (OSError, RuntimeError):
            self.block(f"无法读取元数据：{relative}")
            return None

    def read(self, relative):
        path = self.file(relative)
        if path is None:
            return None
        try:
            with path.open("rb") as source:
                data = source.read(_MAX_METADATA + 1)
            if len(data) > _MAX_METADATA:
                raise ValueError("metadata too large")
            return data.decode("utf-8-sig")
        except (OSError, ValueError):
            self.block(f"元数据超限或不是 UTF-8 文本：{relative}")
            return None

    def parse(self, relative, parser):
        text = self.read(relative)
        if text is not None:
            try:
                value = parser(text)
                if isinstance(value, dict):
                    return value
            except (ValueError, RecursionError):
                pass
            self.block(f"元数据格式无效：{relative}")
        return {}

    def tool(self, path, scope):
        target = _executable(path, scope)
        return bool(
            target
            and not (scope.is_relative_to(self.root) or self.root.is_relative_to(scope))
        )

    def add_bin(self, executable):
        if executable is not None and str(executable.parent) not in self.bins:
            self.bins.append(str(executable.parent))

    def check(self, *argv):
        text = shlex.join(argv)
        if text not in self.checks:
            self.checks.append(text)

    def env(self):
        return {
            "PATH": os.pathsep.join(dict.fromkeys((*self.bins, *_SYSTEM))),
            **self.extra_env,
        }


def _dirs(directory):
    try:
        return (
            sorted(directory.iterdir(), reverse=True)
            if _contained(directory, directory)
            else []
        )
    except OSError:
        return []


def _pins(plan, pins):
    tests = []
    for source, value in pins:
        try:
            tests.append(_prefix(value))
        except ValueError:
            plan.block(f"无法识别 {source} 的版本声明")
    for i, (source, value) in enumerate(pins):
        for other_source, other in pins[:i]:
            if re.fullmatch(_VERSION, value) and re.fullmatch(_VERSION, other):
                if not _prefix(value)(_version(other)) and not _prefix(other)(
                    _version(value)
                ):
                    plan.block(
                        f"版本声明冲突：{other_source}={other}，{source}={value}"
                    )
    return tests


def _range(plan, tests, source, raw, *, python=False):
    try:
        tests.append(_constraints(raw, python=python))
    except ValueError:
        plan.block(f"无法可靠解析 {source} 的版本范围")


def _select(plan, label, installed, tests):
    for version, executable, scope in installed:
        if plan.tool(executable, scope) and all(test(version) for test in tests):
            plan.add_bin(executable)
            return executable
    plan.block(f"没有本机已安装且符合声明的{label}版本")
    return None


def installed_nodes(prefer=None):
    """Every Node.js of the fixed trusted layout as (version, executable, scope).

    `scope` is the installation the executable has to stay inside; PATH and anything from a
    repository are never consulted. Covers n, nvm, fnm, Volta, mise, asdf and Homebrew
    (including keg-only `node@*` formulas), preferring version-scoped caches ahead of
    mutable bin aliases. `prefer` only reorders known n roots."""
    home = Path.home().resolve()
    known = (home / ".n", *_BREW)
    prefix = Path(prefer) if prefer else None
    roots = (prefix, *known) if prefix in known else known
    active, cached = [], []
    seen_execs: set[Path] = set()

    def add_cached(ver, exe, scope):
        resolved = _executable(exe, scope)
        if resolved and resolved not in seen_execs:
            seen_execs.add(resolved)
            cached.append((ver, exe, scope))

    for base in dict.fromkeys(roots):
        cache = []
        for folder in _dirs(base / "n/versions/node"):
            if re.fullmatch(_VERSION, folder.name) and _executable(
                folder / "bin/node", folder
            ):
                item = (_version(folder.name), folder / "bin/node", folder)
                cache.append(item)
                add_cached(*item)
        tool = base / "bin/node"
        if _executable(tool, tool.parent):
            version = _version_probe(tool, tool.parent).removeprefix("v")
            if re.fullmatch(_VERSION, version):
                active.append((_version(version), tool, tool.parent))
        else:
            # A stock n alias may point into its own numeric cache, never into a repo.
            for item in cache:
                if _executable(tool, item[2]) == item[1]:
                    active.append(item)
                    break

    # Multi-manager version-scoped Node caches (nvm, fnm, Volta, mise, asdf).
    nvm_default = host._read_nvm_default_prefix(home / ".nvm")
    nvm_default_test = (
        _prefix(nvm_default)
        if nvm_default and re.fullmatch(_VERSION, nvm_default)
        else None
    )
    for base, tail, is_nvm in (
        (home / ".nvm/versions/node", "bin/node", True),
        (
            home / "Library/Application Support/fnm/node-versions",
            "installation/bin/node",
            False,
        ),
        (home / ".local/share/fnm/node-versions", "installation/bin/node", False),
        (home / ".volta/tools/image/node", "bin/node", False),
        (home / ".local/share/mise/installs/node", "bin/node", False),
        (home / ".asdf/installs/nodejs", "bin/node", False),
    ):
        for folder in _dirs(base):
            raw = folder.name.removeprefix("v")
            if not re.fullmatch(_VERSION, raw):
                continue
            exe = folder / tail
            if _executable(exe, folder):
                item = (_version(raw), exe, folder)
                add_cached(*item)
                if is_nvm and nvm_default_test and nvm_default_test(item[0]):
                    active.append(item)

    # Homebrew Cellar formulas (node and versioned keg-only node@24 / node@22, etc.)
    # read version statically from Cellar folder names, avoiding extra probes.
    for base in _BREW:
        for formula in _dirs(base / "Cellar"):
            if not re.fullmatch(r"node(?:@\d+)?", formula.name):
                continue
            for folder in _dirs(formula):
                raw = folder.name.split("_", 1)[0]
                if re.fullmatch(_VERSION, raw) and _executable(
                    folder / "bin/node", folder
                ):
                    add_cached(_version(raw), folder / "bin/node", folder)
        if found := _host_tool(base / "bin/node", "node"):
            tool, scope = found
            if (
                scope != base / "bin"
                and _executable(tool, scope)
                and tool not in seen_execs
            ):
                version = _version_probe(tool, scope).removeprefix("v")
                if re.fullmatch(_VERSION, version):
                    add_cached(_version(version), tool, scope)

    cached.sort(reverse=True)
    # Prefer the version-scoped cache of the active version over n's mutable bin.
    ordered = []
    for item in active:
        ordered.extend(entry for entry in cached if entry[0] == item[0])
        ordered.append(item)
    return ordered + cached


# Match static, non-watch validation commands only. No npm lifecycle, shell syntax,
# npm exec/npx, custom flags, release commands, or arbitrary command names.
_NODE_CLI = {
    ("eslint", "."): ("eslint/bin/eslint.js", "."),
    ("vue-tsc", "--noEmit"): ("vue-tsc/bin/vue-tsc.js", "--noEmit"),
    ("tsc", "--noEmit"): ("typescript/bin/tsc", "--noEmit"),
    ("jest",): ("jest/bin/jest.js", "--ci", "--runInBand"),
    ("jest", "--ci"): ("jest/bin/jest.js", "--ci", "--runInBand"),
    ("vitest",): ("vitest/vitest.mjs", "run"),
    ("vitest", "run"): ("vitest/vitest.mjs", "run"),
    ("react-scripts", "test", "--watchAll=false"): (
        "react-scripts/bin/react-scripts.js",
        "test",
        "--watchAll=false",
    ),
    ("vite", "build"): ("vite/bin/vite.js", "build"),
    ("uni", "build"): ("@dcloudio/vite-plugin-uni/bin/uni.js", "build"),
    ("uni", "build", "-p", "mp-weixin"): (
        "@dcloudio/vite-plugin-uni/bin/uni.js",
        "build",
        "-p",
        "mp-weixin",
    ),
}
_NODE_TASKS = (
    "lint",
    "typecheck",
    "type-check",
    "test",
    "test:unit",
    "test:api",
    "build",
    "build:h5",
    "build:mp-weixin",
)
_NODE_LOCKS = {
    "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lock": "bun",
    "bun.lockb": "bun",
}


def _javascript(plan, package):
    plan.managers.append("n")
    present = {manager for lock, manager in _NODE_LOCKS.items() if plan.file(lock)}
    if "packageManager" in package:
        manager = package["packageManager"]
        match = (
            re.fullmatch(r"(npm|pnpm|yarn|bun)@\d+\.\d+\.\d+(?:\+[\w.]+)?", manager)
            if isinstance(manager, str)
            else None
        )
        if match:
            present.add(match[1])
        else:
            plan.block("无法识别 package.json 的 packageManager 声明")
    if len(present) > 1:
        plan.block("版本声明冲突：发现多个 JavaScript 包管理器")
    plan.managers.extend(sorted(present) or ["npm"])
    pins = []
    for file in (".node-version", ".nvmrc", ".n-node-version"):
        text = plan.read(file)
        if text is not None:
            pins.append((file, text.strip().removeprefix("v")))
    tests = _pins(plan, pins)
    engines = package.get("engines", {})
    if isinstance(engines, dict) and "node" in engines:
        _range(plan, tests, "package.json engines.node", engines["node"])
    elif not isinstance(engines, dict):
        plan.block("package.json 的 engines 格式无效")
    prefix = Path(os.environ.get("N_PREFIX") or plan.home / ".n")
    # A runtime inside the repository (or containing it) is never a trusted installation.
    installed = [
        item
        for item in installed_nodes(prefer=prefix)
        if not (item[2].is_relative_to(plan.root) or plan.root.is_relative_to(item[2]))
    ]
    _select(plan, " Node.js ", installed, tests)
    plan.extra_env.update(CI="true")
    scripts = package.get("scripts", {})
    if not isinstance(scripts, dict):
        plan.block("package.json 的 scripts 格式无效")
        return
    if package.get("workspaces") or plan.file("pnpm-workspace.yaml"):
        plan.block("JavaScript 多包工作区需要明确各验证目录与离线依赖")
    node_modules = plan.root / "node_modules"
    if (package.get("dependencies") or package.get("devDependencies")) and (
        not node_modules.is_dir() or not _under(node_modules, plan.root)
    ):
        plan.block("工作树缺少可本地使用的 node_modules；不会借用原仓库或安装依赖")
    for name in _NODE_TASKS:
        if name not in scripts:
            continue
        command = scripts[name]
        if not isinstance(command, str):
            plan.block(f"package.json 的 {name} 脚本格式无效")
            continue
        tokens = tuple(command.split())
        cli = _NODE_CLI.get(tokens)
        if cli:
            relative, *args = cli
            entry = "node_modules/" + relative
            if plan.file(entry) is None:
                plan.block(f"工作树缺少本地 JavaScript 验证依赖：{entry}")
            plan.check("node", entry, *args)
        elif tokens[:2] == ("node", "--test") and all(
            re.fullmatch(r"[\w-][\w./-]*\.(?:[cm]?js)", token)
            and ".." not in Path(token).parts
            and plan.file(token)
            for token in tokens[2:]
        ):
            plan.check(*tokens)
        elif name not in {"build", "build:h5", "build:mp-weixin"}:
            plan.block(f"package.json 的 {name} 脚本不在安全验证命令清单中")
    if not plan.checks:
        plan.block("没有识别到可直接执行的 JavaScript 验证脚本")


def installed_pythons(plan, tests):
    base = plan.home / ".pyenv"
    versions = [
        (_version(folder.name), folder / "bin/python", folder)
        for folder in _dirs(base / "versions")
        if re.fullmatch(_VERSION, folder.name)
    ]
    preferred = ""
    if preferred_file := _contained(base / "version", base):
        try:
            preferred = (
                preferred_file.read_text().strip() if preferred_file.is_file() else ""
            )
        except (OSError, UnicodeError):
            pass
    versions.sort(key=lambda item: (item[2].name == preferred, item[0]), reverse=True)

    # Also discover uv, mise and asdf version-scoped Python installations.
    extra_managed = []
    for folder in _dirs(plan.home / ".local/share/uv/python"):
        match = host._UV_PYTHON_DIR_RE.fullmatch(folder.name)
        if not match:
            continue
        exe = next(
            (
                cand
                for cand in (folder / "bin/python", folder / "bin/python3")
                if _executable(cand, folder)
            ),
            None,
        )
        if exe is not None:
            extra_managed.append((_version(match[1]), exe, folder))
    for mgr_base in (
        plan.home / ".local/share/mise/installs/python",
        plan.home / ".asdf/installs/python",
    ):
        for folder in _dirs(mgr_base):
            if not re.fullmatch(_VERSION, folder.name):
                continue
            exe = next(
                (
                    cand
                    for cand in (folder / "bin/python", folder / "bin/python3")
                    if _executable(cand, folder)
                ),
                None,
            )
            if exe is not None:
                extra_managed.append((_version(folder.name), exe, folder))
    extra_managed.sort(reverse=True)
    versions.extend(extra_managed)

    if not any(
        plan.tool(exe, scope) and all(check(version) for check in tests)
        for version, exe, scope in versions
    ):
        seen_targets = set()
        candidate_names = (
            "python",
            "python3",
            *(f"python3.{minor}" for minor in range(15, 7, -1)),
        )
        for directory in _HOST_BIN:
            for candidate_name in candidate_names:
                alias = Path(directory) / candidate_name
                if found := _host_tool(alias, "python"):
                    executable, scope = found
                    if (executable, scope) in seen_targets or not plan.tool(
                        executable, scope
                    ):
                        continue
                    seen_targets.add((executable, scope))
                    chosen = next(
                        (
                            entry
                            for entry in (
                                scope / "libexec/bin/python",
                                scope / "bin/python",
                                scope / "bin/python3",
                                executable
                                if executable.parent != Path(directory)
                                else None,
                            )
                            if entry is not None
                            and _executable(entry, scope) == executable
                        ),
                        alias if alias.name == "python" else None,
                    )
                    chosen_scope = scope if chosen != alias else alias.parent
                    if chosen is None or not plan.tool(chosen, chosen_scope):
                        continue
                    raw = _version_probe(executable, scope, python=True).removeprefix(
                        "Python "
                    )
                    if re.fullmatch(_VERSION, raw):
                        versions.append((_version(raw), chosen, chosen_scope))
    return [item for item in versions if plan.tool(item[1], item[2])]


def _python(plan, config, version):
    plan.managers.append("pyenv")
    tests = [lambda installed: installed[0] == 3]
    if version is not None:
        tests.extend(_pins(plan, [(".python-version", version.strip())]))
    project = config.get("project", {})
    if not isinstance(project, dict):
        plan.block("pyproject.toml 的 project 格式无效")
        project = {}
    if "requires-python" in project:
        _range(
            plan,
            tests,
            "pyproject.toml requires-python",
            project["requires-python"],
            python=True,
        )
    versions = installed_pythons(plan, tests)
    interpreter = _select(plan, " Python 3 ", versions, tests)
    plan.extra_env["PYTHONNOUSERSITE"] = "1"
    dynamic = project.get("dynamic", [])
    tool = config.get("tool", {})
    dependency_files = []
    if (
        project.get("dependencies")
        or project.get("optional-dependencies")
        or not isinstance(dynamic, list)
        or any(field in ("dependencies", "optional-dependencies") for field in dynamic)
        or config.get("dependency-groups")
        or isinstance(tool, dict)
        and tool.get("poetry")
    ):
        dependency_files.append("pyproject.toml")
    for name in (
        "Pipfile",
        "uv.lock",
        "poetry.lock",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
    ):
        if plan.file(name):
            dependency_files.append(name)
    if any(plan.root.glob("requirements-*.txt")):
        dependency_files.append("requirements-*.txt")
    if dependency_files:
        plan.block(
            f"检测到 Python 依赖配置：{'、'.join(dependency_files)}。"
            "当前隔离验证仅支持标准库，不会加载项目的 .venv 或安装第三方包。"
        )
    test_dir = plan.root / "tests"
    found = False
    if test_dir.is_symlink():
        plan.block("Python 的 tests 目录不能使用符号链接")
    elif test_dir.is_dir():
        for dirpath, dirs, files in os.walk(test_dir):
            parent = Path(dirpath)
            if any((parent / name).is_symlink() for name in dirs):
                plan.block("Python unittest 测试目录树含有符号链接目录")
            for name in files:
                if (
                    name == "__init__.py"
                    or name.startswith("test")
                    and name.endswith(".py")
                ):
                    source = plan.file((parent / name).relative_to(plan.root))
                    if source and parent == test_dir and name.startswith("test_"):
                        found = True
    if found:
        plan.check(
            interpreter.name if interpreter else "python",
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
        )
    else:
        plan.block("没有找到标准库 unittest 所需的 tests/test_*.py")


def installed_go(plan):
    installed = []
    roots = [
        folder
        for base in (plan.home / ".gvm/gos", plan.home / "sdk")
        for folder in _dirs(base)
        if re.fullmatch(rf"go{_VERSION}", folder.name)
    ]
    for folder in _dirs(plan.home / ".local/share/mise/installs/go"):
        if re.fullmatch(_VERSION, folder.name):
            roots.append(folder)
    for folder in _dirs(plan.home / ".asdf/installs/golang"):
        if re.fullmatch(_VERSION, folder.name):
            roots.append(folder / "go")
    roots.append(Path("/usr/local/go"))
    for prefix in _BREW:
        roots.extend(
            folder / "libexec"
            for formula in _dirs(prefix / "Cellar")
            if re.fullmatch(r"go(?:@\d+\.\d+)?", formula.name)
            for folder in _dirs(formula)
            if re.fullmatch(r"\d[\w.+-]*", folder.name)
        )
    for folder in roots:
        exe = folder / "bin/go"
        metadata = _contained(folder / "VERSION", folder)
        if not plan.tool(exe, folder) or not metadata or not metadata.is_file():
            continue
        try:
            raw = metadata.read_text().splitlines()[0].removeprefix("go")
        except (OSError, ValueError, IndexError):
            continue
        if re.fullmatch(_VERSION, raw):
            installed.append((_version(raw), exe, folder))
    installed.sort(reverse=True)
    return installed


def _go(plan, mod):
    plan.managers.append("go")
    tests = []
    version = re.search(r"^go\s+(\S+)", mod, re.MULTILINE)
    if version and re.fullmatch(_VERSION, version[1]):
        minimum = _version(version[1])
        tests.append(lambda actual: actual >= minimum)
    elif version:
        plan.block("无法识别 go.mod 的 Go 版本声明")
    toolchain = re.search(r"^toolchain\s+(\S+)", mod, re.MULTILINE)
    if toolchain and toolchain[1] != "default":
        tests.extend(
            _pins(plan, [("go.mod toolchain", toolchain[1].removeprefix("go"))])
        )
    installed = installed_go(plan)
    if version and re.fullmatch(_VERSION, version[1]):
        installed.sort(key=lambda item: item[0] == _version(version[1]), reverse=True)
    _select(plan, " Go ", installed, tests)
    plan.extra_env.update(
        GOTOOLCHAIN="local",
        GOENV="off",
        GOPROXY="off",
        GOSUMDB="off",
        GOVCS="*:off",
        GOWORK="off",
    )
    if plan.file("go.work"):
        plan.block("Go 工作区需要明确各模块及离线依赖，不能退回单模块验证")
    if plan.file("vendor/modules.txt"):
        mode = "vendor"
    else:
        mode = "readonly"
        if re.search(r"^\s*(?:require|replace)\s", mod, re.MULTILINE):
            plan.block(
                "Go 模块声明外部依赖且没有 vendor/modules.txt，隔离环境未配置离线模块缓存"
            )
    plan.check("go", "test", "-mod=" + mode, "-buildvcs=false", "./...")


def _guide_pin(guide, tool):
    return re.findall(
        rf"^\s*(?:\$\s*)?sdk use {tool} ([A-Za-z0-9.\-]+)\s*$", guide, re.MULTILINE
    )


def _setting(text, key):
    return re.findall(
        r"^\s*" + re.escape(key) + r"\s*=\s*(\S.*?)\s*$", text or "", re.MULTILINE
    )


def installed_sdkman(plan, name, tags=()):
    folder = plan.home / ".sdkman/candidates" / name
    inventory = []
    for candidate in _dirs(folder):
        raw = candidate.name.split("-", 1)[0]
        exe = candidate / "bin" / ("mvn" if name == "maven" else name)
        if (
            re.fullmatch(_VERSION, raw)
            and (not tags or candidate.name in tags)
            and plan.tool(exe, candidate)
        ):
            inventory.append((_version(raw), exe, candidate))
    current = _contained(folder / "current", folder)
    inventory.sort(key=lambda item: (item[2] == current, item[0]), reverse=True)
    return inventory


def _jdk_release_version(jdk_home: Path) -> tuple[int, int, int] | None:
    """Read JAVA_VERSION statically from `<jdk_home>/release` without spawning java."""
    release = _contained(jdk_home / "release", jdk_home)
    if not release or not release.is_file():
        return None
    try:
        text = release.read_bytes()[:16384].decode("utf-8", "ignore")
    except OSError:
        return None
    match = re.search(r'^JAVA_VERSION="([^"]+)"', text, re.MULTILINE)
    if not match:
        return None
    raw = match[1].strip().split("_", 1)[0]
    if raw.startswith("1."):
        raw = raw[2:]
    raw = raw.split("+", 1)[0].split("-", 1)[0]
    if re.fullmatch(_VERSION, raw):
        return _version(raw)
    return None


def installed_java(plan, tags=()):
    """Discover trusted JDKs across SDKMAN, mise/asdf, Homebrew, macOS JVMs & Android Studio."""
    inventory = list(
        installed_sdkman(plan, "java", tags) if tags else installed_sdkman(plan, "java")
    )
    # Explicit SDKMAN vendor tags (e.g. `21.0.6-tem`) only match exact SDKMAN candidates.
    if tags:
        return inventory
    seen: set[Path] = {exe.resolve() for _, exe, _ in inventory if exe.exists()}
    extras = []

    def add_jdk(jdk_home: Path, *, fallback_ver: str = "") -> None:
        if not _contained(jdk_home, jdk_home):
            return
        exe = jdk_home / "bin/java"
        if not plan.tool(exe, jdk_home):
            return
        resolved = exe.resolve()
        if resolved in seen:
            return
        ver = _jdk_release_version(jdk_home)
        if ver is None and fallback_ver and re.fullmatch(_VERSION, fallback_ver):
            ver = _version(fallback_ver)
        if ver is not None:
            seen.add(resolved)
            extras.append((ver, exe, jdk_home))

    for mgr_base in (
        plan.home / ".local/share/mise/installs/java",
        plan.home / ".asdf/installs/java",
    ):
        for folder in _dirs(mgr_base):
            raw = folder.name.split("-", 1)[-1].split("+", 1)[0]
            add_jdk(folder, fallback_ver=raw)
            add_jdk(folder / "Contents/Home", fallback_ver=raw)

    for brew_root in _BREW:
        for formula in _dirs(brew_root / "Cellar"):
            if not re.fullmatch(r"openjdk(?:@\d+)?", formula.name):
                continue
            for folder in _dirs(formula):
                raw = folder.name.split("_", 1)[0]
                add_jdk(folder / "libexec/openjdk.jdk/Contents/Home", fallback_ver=raw)
                add_jdk(folder, fallback_ver=raw)

    for jvm_root in _JVM_ROOTS:
        for jdk_bundle in _dirs(jvm_root):
            add_jdk(jdk_bundle / "Contents/Home")

    for app in (*_STUDIO_APPS, plan.home / "Applications/Android Studio.app"):
        add_jdk(app / "Contents/jbr/Contents/Home")

    extras.sort(reverse=True)
    return inventory + extras


def installed_gradle(plan):
    """Discover trusted Gradle installations across SDKMAN, mise/asdf and Homebrew."""
    inventory = list(installed_sdkman(plan, "gradle"))
    seen: set[Path] = {exe.resolve() for _, exe, _ in inventory if exe.exists()}
    extras = []

    def add_gradle(home_dir: Path, raw_ver: str) -> None:
        raw = raw_ver.split("_", 1)[0]
        if not re.fullmatch(_VERSION, raw):
            return
        for exe in (home_dir / "libexec/bin/gradle", home_dir / "bin/gradle"):
            if plan.tool(exe, home_dir):
                resolved = exe.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    extras.append((_version(raw), exe, home_dir))
                return

    for mgr_base in (
        plan.home / ".local/share/mise/installs/gradle",
        plan.home / ".asdf/installs/gradle",
    ):
        for folder in _dirs(mgr_base):
            add_gradle(folder, folder.name)
    for brew_root in _BREW:
        for formula in _dirs(brew_root / "Cellar"):
            if re.fullmatch(r"gradle(?:@\d+(?:\.\d+)?)?", formula.name):
                for folder in _dirs(formula):
                    add_gradle(folder, folder.name)
    extras.sort(reverse=True)
    return inventory + extras


def installed_maven(plan):
    """Discover trusted Maven installations across SDKMAN, mise/asdf and Homebrew."""
    inventory = list(installed_sdkman(plan, "maven"))
    seen: set[Path] = {exe.resolve() for _, exe, _ in inventory if exe.exists()}
    extras = []

    def add_maven(home_dir: Path, raw_ver: str) -> None:
        raw = raw_ver.split("_", 1)[0]
        if not re.fullmatch(_VERSION, raw):
            return
        for exe in (home_dir / "libexec/bin/mvn", home_dir / "bin/mvn"):
            if plan.tool(exe, home_dir):
                resolved = exe.resolve()
                if resolved not in seen:
                    seen.add(resolved)
                    extras.append((_version(raw), exe, home_dir))
                return

    for mgr_base in (
        plan.home / ".local/share/mise/installs/maven",
        plan.home / ".asdf/installs/maven",
    ):
        for folder in _dirs(mgr_base):
            add_maven(folder, folder.name)
    for brew_root in _BREW:
        for formula in _dirs(brew_root / "Cellar"):
            if re.fullmatch(r"maven(?:@\d+(?:\.\d+)?)?", formula.name):
                for folder in _dirs(formula):
                    add_maven(folder, folder.name)
    extras.sort(reverse=True)
    return inventory + extras


def android_plugin_constraints(plan, build, gradle_pins, java_tests, gradle_tests):
    """Apply the same known plugin minimums to registration and inspection."""
    for agp in re.findall(
        r"(?:com\.android\.(?:application|library)['\"]\)?\s+version\s*=?\s*['\"]|com\.android\.tools\.build:gradle:)(\d+\.\d+\.\d+)",
        build,
    ):
        if not re.fullmatch(_VERSION, agp):
            plan.block("不能识别 Android Gradle Plugin 版本")
            continue
        major, minor, _ = _version(agp)
        if major >= 8:
            java_tests.append(lambda version: version[0] >= 17)
        minimum = {(9, 0): (9, 1, 0), (9, 1): (9, 3, 1), (9, 2): (9, 4, 1)}.get(
            (major, minor)
        )
        if minimum:
            gradle_tests.append(lambda version, minimum=minimum: version >= minimum)
            if any(
                re.fullmatch(_VERSION, pin)
                and len(pin.split(".")) == 3
                and _version(pin) < minimum
                for _, pin in gradle_pins
            ):
                plan.block(f"Gradle 版本低于 Android Gradle Plugin {agp} 的最低要求")


def _android(plan, guide, build):
    plan.managers.append("sdkman")
    sdk = plan.read(".sdkmanrc")
    java_pins = _setting(sdk, "java") + _guide_pin(guide, "java")
    java_file = plan.read(".java-version")
    if java_file is not None:
        java_pins.append(java_file.strip())
    java_tags = {
        pin for pin in java_pins if re.fullmatch(rf"{_VERSION}-[A-Za-z0-9-]+", pin)
    }
    if len(java_tags) > 1:
        plan.block("版本声明冲突：JDK 发行版本声明不一致")
    java_tests = _pins(
        plan,
        [
            ("JDK", pin.split("-", 1)[0] if pin in java_tags else pin)
            for pin in java_pins
        ],
    )
    gradle_pins = [
        (".sdkmanrc / AGENTS.md Gradle", value)
        for value in _setting(sdk, "gradle") + _guide_pin(guide, "gradle")
    ]
    wrapper_properties = plan.read("gradle/wrapper/gradle-wrapper.properties")
    wrapper = _setting(wrapper_properties, "distributionUrl")
    if wrapper_properties is not None and not wrapper:
        plan.block("Gradle wrapper 元数据缺少 distributionUrl")
    for url in wrapper:
        match = re.search(rf"/gradle-({_VERSION})-(?:bin|all)\.zip$", url)
        if match:
            gradle_pins.append(("Gradle wrapper", match[1]))
        else:
            plan.block("不能从 Gradle wrapper 静态识别已安装的 Gradle 版本")
    gradle_tests = _pins(plan, gradle_pins)
    android_plugin_constraints(plan, build, gradle_pins, java_tests, gradle_tests)
    for label, name, tests in (
        (" JDK ", "java", java_tests),
        (" Gradle ", "gradle", gradle_tests),
    ):
        inventory = (
            installed_java(plan, java_tags)
            if name == "java"
            else installed_gradle(plan)
        )
        exe = _select(plan, label, inventory, tests)
        if name == "java" and exe:
            plan.extra_env["JAVA_HOME"] = str(exe.parent.parent)
    if _setting(plan.read("gradle.properties"), "org.gradle.java.home"):
        plan.block("Gradle 声明了项目自定义 JDK 路径，不能由隔离执行器隐式采用")
    daemon = _setting(
        plan.read("gradle/gradle-daemon-jvm.properties"), "toolchainVersion"
    )
    if daemon and any(
        plan.extra_env.get("JAVA_HOME", "").split("/")[-1].split(".")[0] != value
        for value in daemon
    ):
        plan.block("Gradle daemon JDK 版本与已选 SDKMAN JDK 不一致")
    android = Path(
        os.environ.get("ANDROID_HOME")
        or os.environ.get("ANDROID_SDK_ROOT")
        or plan.home / "Library/Android/sdk"
    )
    if (
        android.is_absolute()
        and not _under(android, plan.root)
        and (android / "platforms").is_dir()
    ):
        plan.extra_env["ANDROID_HOME"] = str(android)
    else:
        plan.block("没有找到可用的本机 Android SDK")
    android_guide = re.findall(
        r"`gradle ((?::[A-Za-z0-9_-]+)+:lint(?: (?::[A-Za-z0-9_-]+)+:lint)*)`", guide
    )
    tasks = android_guide[0].split() if android_guide else ["lint"]
    plan.check(
        "gradle",
        "--offline",
        "--no-daemon",
        "--console=plain",
        "-Porg.gradle.java.installations.auto-download=false",
        *tasks,
    )


def installed_flutter(plan, dart_tests):
    """Discover trusted Flutter SDKs across FVM, mise/asdf, Homebrew and standard standalone installs."""
    installed = []
    seen_roots: set[Path] = set()

    def try_sdk(sdk: Path) -> None:
        if not _contained(sdk, sdk) or sdk in seen_roots:
            return
        flutter = sdk / "bin/flutter"
        if not plan.tool(flutter, sdk):
            return
        metadata_path = _contained(sdk / "bin/cache/flutter.version.json", sdk)
        snapshot = _contained(sdk / "bin/cache/flutter_tools.snapshot", sdk)
        if (
            not metadata_path
            or not metadata_path.is_file()
            or not snapshot
            or not snapshot.is_file()
        ):
            return
        try:
            metadata = json.loads(metadata_path.read_text())
            flutter_version = _version(metadata["frameworkVersion"])
            dart_version = _version(metadata["dartSdkVersion"].split()[0])
            if all(check(dart_version) for check in dart_tests) and plan.tool(
                sdk / "bin/cache/dart-sdk/bin/dart", sdk
            ):
                seen_roots.add(sdk)
                installed.append((flutter_version, flutter, sdk))
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
        ):
            return

    # 1. FVM version-scoped caches.
    for base in (plan.home / "fvm/versions", plan.home / ".fvm/versions"):
        for sdk in _dirs(base):
            if re.fullmatch(_VERSION, sdk.name):
                try_sdk(sdk)

    # 2. Additional trusted Flutter installations (mise, asdf, standalone, Homebrew, FLUTTER_ROOT).
    for sdk in host.flutter_sdk_roots(plan.home):
        if sdk not in seen_roots:
            try_sdk(sdk)

    return sorted(installed, reverse=True)


def _flutter(plan, manifest):
    plan.managers.append("fvm")
    if any(
        plan.file(file)
        for file in (
            "android/settings.gradle",
            "android/settings.gradle.kts",
            "android/build.gradle",
            "android/build.gradle.kts",
        )
    ):
        plan.managers.append(
            "sdkman"
        )  # Embedded Android; not required to run Dart tests.
    pins = []
    for file, key in (
        (".fvmrc", "flutter"),
        (".fvm/fvm_config.json", "flutterSdkVersion"),
    ):
        config = plan.parse(file, json.loads)
        if key in config:
            val = config[key]
            pins.append((file, val if isinstance(val, str) else ""))
    tests = _pins(plan, pins)
    dart_tests = []
    environment = re.search(
        r"^environment:\s*(\n(?:[ \t]+[^\n]*\n?)*)", manifest, re.MULTILINE
    )
    for label, dest in (("sdk", dart_tests), ("flutter", tests)):
        if environment:
            match = re.search(rf"^\s+{label}:\s*(.+)$", environment[1], re.MULTILINE)
            if match:
                _range(
                    plan,
                    dest,
                    f"pubspec.yaml environment.{label}",
                    match[1].split(" #", 1)[0].strip().strip("'\""),
                )
    installed = installed_flutter(plan, dart_tests)
    selected = _select(plan, " Flutter/FVM（含 Dart 离线缓存）", installed, tests)
    if selected:
        plan.extra_env["FLUTTER_ROOT"] = str(selected.parent.parent)
    plan.extra_env.update(FLUTTER_SUPPRESS_ANALYTICS="true", CI="true")
    file = ".dart_tool/package_config.json"
    package_config = plan.parse(file, json.loads)
    packages = package_config.get("packages")
    if not isinstance(packages, list) or not packages:
        plan.block("工作树缺少已生成的 Dart 包配置，不能离线执行 Flutter 验证")
    else:
        sdk_root = selected.parent.parent.resolve() if selected else None
        pub_cache = Path(os.environ.get("PUB_CACHE") or plan.home / ".pub-cache")
        allowed = [plan.root]
        if pub_cache.is_absolute() and not _under(pub_cache, plan.root):
            allowed.append(pub_cache.resolve())
        if sdk_root:
            allowed.append(sdk_root)
        for item in packages:
            try:
                uri = urlparse(item["rootUri"])
                target = (plan.root / ".dart_tool" / unquote(uri.path)).resolve()
                from_wrong_sdk = item.get("name") in {"flutter", "flutter_test"} and (
                    not sdk_root or not target.is_relative_to(sdk_root)
                )
                if (
                    uri.scheme in ("", "file")
                    and not (uri.netloc or uri.query or uri.fragment or from_wrong_sdk)
                    and target.is_dir()
                    and any(target.is_relative_to(base) for base in allowed)
                ):
                    continue
            except (
                KeyError,
                TypeError,
                ValueError,
                OSError,
                AttributeError,
                RuntimeError,
            ):
                pass
            plan.block("Dart 包配置含缺失、越界或与已选 FVM SDK 不匹配的离线依赖")
            break
    plan.check("flutter", "--suppress-analytics", "analyze", "--no-pub")
    test_dir = plan.root / "test"
    if (
        test_dir.is_dir()
        and not test_dir.is_symlink()
        and next(test_dir.rglob("*_test.dart"), None)
    ):
        plan.check("flutter", "--suppress-analytics", "test", "--no-pub")


def _workspace_dependencies(plan, package):
    """Read-only dependencies declared by npm/yarn workspace subpackages inside the repo."""
    raw = package.get("workspaces")
    patterns = (
        raw
        if isinstance(raw, list)
        else raw.get("packages")
        if isinstance(raw, dict) and isinstance(raw.get("packages"), list)
        else []
    )
    found = set()
    visited = 0
    for pattern in patterns:
        if (
            not isinstance(pattern, str)
            or not pattern.strip()
            or pattern.startswith("!")
            or pattern.startswith("/")
            or "\\" in pattern
            or ".." in Path(pattern).parts
        ):
            continue
        cleaned = pattern.strip().rstrip("/")
        if not cleaned:
            continue
        for candidate in sorted(plan.root.glob(cleaned)):
            if visited >= 64:
                return found
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            if not _under(candidate, plan.root):
                continue
            rel = candidate.relative_to(plan.root)
            if any(part in {"node_modules", ".git"} for part in rel.parts):
                continue
            manifest = candidate / "package.json"
            try:
                mode = manifest.lstat().st_mode
                if not stat.S_ISREG(mode) or not _under(manifest, plan.root):
                    continue
                with manifest.open("rb") as source:
                    data = source.read(_MAX_METADATA + 1)
                if len(data) > _MAX_METADATA:
                    continue
                subpkg = json.loads(data.decode("utf-8-sig"))
            except (OSError, ValueError, RecursionError, RuntimeError):
                continue
            if not isinstance(subpkg, dict):
                continue
            visited += 1
            for field in (
                "dependencies",
                "devDependencies",
                "peerDependencies",
                "optionalDependencies",
            ):
                if isinstance(subpkg.get(field), dict):
                    found.update(subpkg[field])
    return found


def _plan(root):
    plan = _Plan(root)
    guide = plan.read("AGENTS.override.md") or plan.read("AGENTS.md") or ""
    package_file = plan.file("package.json")
    package = plan.parse("package.json", json.loads) if package_file else {}
    dependencies = {
        key
        for field in (
            "dependencies",
            "devDependencies",
            "peerDependencies",
            "optionalDependencies",
        )
        if isinstance(package.get(field), dict)
        for key in package[field]
    }
    if package_file and package.get("workspaces"):
        dependencies |= _workspace_dependencies(plan, package)
    mod = plan.read("go.mod")
    pubspec = plan.read("pubspec.yaml")
    build = "\n".join(
        plan.read(path) or ""
        for path in (
            "build.gradle",
            "build.gradle.kts",
            "settings.gradle",
            "settings.gradle.kts",
            "app/build.gradle",
            "app/build.gradle.kts",
        )
    )
    python_manifest = plan.file("pyproject.toml")
    python_version = plan.read(".python-version")
    if any(
        dep.startswith("@dcloudio/uni-") or dep == "@dcloudio/vite-plugin-uni"
        for dep in dependencies
    ):
        js = "uni-app"
    elif dependencies & {"vue", "nuxt", "@vitejs/plugin-vue"} and dependencies & {
        "react",
        "next",
        "@vitejs/plugin-react",
    }:
        plan.block("JavaScript 同时声明 Vue 和 React，未确定主验证方向")
        js = "javascript"
    elif dependencies & {"vue", "nuxt", "@vitejs/plugin-vue"}:
        js = "vue"
    elif dependencies & {"react", "next", "@vitejs/plugin-react"}:
        js = "react"
    else:
        js = ""
    android = any(
        plan.file(file) for file in ("settings.gradle", "settings.gradle.kts")
    ) and bool(build)
    signals = [
        name
        for name, matched in (
            (
                "flutter",
                pubspec is not None
                and re.search(r"^\s+sdk:\s*flutter\s*(?:#.*)?$", pubspec, re.MULTILINE),
            ),
            ("go", mod is not None),
            ("android", android),
            ("python", python_manifest or python_version is not None),
            (js, js),
        )
        if matched
    ]
    if len(signals) > 1:
        plan.stack = "+".join(signals)
        plan.block("同一 Git 根声明多种顶层技术栈，自动验证范围不明确")
        return plan
    if not signals:
        if plan.file("index.html") is not None:
            plan.stack = "static-html"
            return plan
        plan.block("未识别到受支持的项目技术栈")
        return plan
    plan.stack = signals[0]
    if plan.stack == "flutter":
        _flutter(plan, pubspec)
    elif plan.stack == "go":
        _go(plan, mod)
    elif plan.stack == "android":
        _android(plan, guide, build)
    elif plan.stack == "python":
        _python(plan, plan.parse("pyproject.toml", tomllib.loads), python_version)
    else:
        _javascript(plan, package)
    return plan


def independent_git_root(root: Path) -> bool:
    gitdir = root / ".git"
    return (
        gitdir.is_dir()
        and not gitdir.is_symlink()
        and not os.path.lexists(gitdir / "commondir")
    )


def detect(path: Path) -> dict:
    """Return a JSON-compatible inventory. Blockers prohibit running all checks."""
    root, location = _git_root(path)
    plan = _plan(root)
    all_names = _all_branches(root)
    conflict = reserved_branch_conflict(all_names)
    branch = default_branch(all_names)
    if conflict:
        plan.block(reserved_branch_message(conflict))
    if not branch:
        plan.block("没有带提交的本地基线分支；请先创建或检出基线")
    guides = []
    for directory in reversed((location, *location.parents)):
        if directory.is_relative_to(root):
            for name in _GUIDES:
                relative = (directory / name).relative_to(root)
                if plan.file(relative):
                    guides.append(relative.as_posix())
    return {
        "path": str(root),
        "name": root.name,
        "stack": plan.stack,
        "branch": branch,
        "checks": plan.checks,
        "blockers": plan.blockers,
        "managers": plan.managers,
        "guides": guides,
    }


def tool_env(path: Path) -> dict[str, str]:
    """Resolve installed toolchains without inheriting the caller's environment."""
    root, _ = _git_root(path)
    return _plan(root).env()
