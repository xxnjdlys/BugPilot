"""Read-only multi-stack project environment & version-manager readiness inspector.

Used by `bugpilot inspect [path] [--json]` and external AI onboarding agents
(`get-started.md`) to inspect single-stack, multi-stack or monorepo projects
without modifying any files or executing untrusted repository scripts.
"""

from __future__ import annotations

from contextlib import closing
from functools import cache
import fnmatch
import json
import shlex
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tomllib

from . import db, detect, host, projects

_MAX_READ_BYTES = 2 * 1024 * 1024
_MAX_SCAN_DIRS = 48
_MAX_VERSION_BYTES = 256
_PIN_FILES = {
    ".python-version",
    ".node-version",
    ".nvmrc",
    ".n-node-version",
    ".java-version",
    ".ruby-version",
}
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "dist",
        "build",
        "out",
        "target",
        "vendor",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".ruff_cache",
        ".pytest_cache",
        ".mypy_cache",
        ".vite",
        ".nuxt",
        ".next",
        ".output",
        ".cache",
        ".dart_tool",
        ".fvm",
        ".gradle",
        ".idea",
        ".vscode",
        "Pods",
        "DerivedData",
        "coverage",
        "evidence",
        "prototype",
        "unpackage",
    }
)
_MONOREPO_CONTAINERS = frozenset(
    {"packages", "apps", "services", "modules", "clients", "projects", "crates"}
)
_MANAGER_INSTALL_CMDS: dict[str, str] = {
    "n": "brew install n",
    "fnm": "brew install fnm",
    "nvm": "",
    "volta": "brew install volta",
    "mise": "brew install mise",
    "asdf": "brew install asdf",
    "pyenv": "brew install pyenv",
    "uv": "brew install uv",
    "sdkman": "",
    "fvm": "brew tap leoafarias/fvm && brew install fvm",
    "gvm": "",
    "rustup": "",
    "rbenv": "brew install rbenv ruby-build",
    "xcode": "xcode-select --install",
}
_ALT_MANAGERS: dict[str, tuple[str, ...]] = {
    "n": ("fnm", "nvm", "volta", "mise", "asdf"),
    "pyenv": ("uv", "mise", "asdf"),
    "sdkman": ("mise", "asdf"),
    "fvm": ("mise", "asdf"),
    "gvm": ("mise", "asdf"),
}


def _safe_file(path: Path, root: Path) -> Path | None:
    try:
        mode = path.lstat().st_mode
        if not stat.S_ISREG(mode):
            return None
        resolved = path.resolve(strict=True)
        return resolved if resolved.is_relative_to(root) else None
    except (OSError, RuntimeError):
        return None


def _read_text(path: Path, root: Path) -> str | None:
    safe = _safe_file(path, root)
    if safe is None:
        return None
    pin = path.name in _PIN_FILES
    limit = _MAX_VERSION_BYTES if pin else _MAX_READ_BYTES
    try:
        with safe.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) <= limit:
            text = raw.decode("utf-8-sig")
            if not pin:
                return text
            text = text.removesuffix("\n").removesuffix("\r")
            if text.isprintable() and text.strip():
                return text
    except (OSError, UnicodeDecodeError):
        pass
    # A malformed pin must not silently inherit an ancestor or match any installed SDK.
    return "<invalid>" if pin else None


def _read_json(path: Path, root: Path) -> dict:
    text = _read_text(path, root)
    if text is None:
        return {}
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _read_toml(path: Path, root: Path) -> dict:
    text = _read_text(path, root)
    if text is None:
        return {}
    try:
        parsed = tomllib.loads(text)
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _ancestor_file_text(
    directory: Path, root: Path, filename: str
) -> tuple[str, str] | None:
    """Find `filename` in `directory` or its ancestors up to `root`; return (rel_path, text)."""
    current = directory
    while True:
        candidate = current / filename
        text = _read_text(candidate, root)
        if text is not None:
            rel = candidate.relative_to(root).as_posix()
            return rel, text
        if current == root or not current.is_relative_to(root):
            break
        current = current.parent
    return None


def _ancestor_tool_versions_pin(
    directory: Path, root: Path, tool_aliases: tuple[str, ...]
) -> tuple[str, str] | None:
    """Read a static version pin from `.tool-versions` or `(.)mise.toml` up to `root`."""
    alias_set = {name.lower() for name in tool_aliases}
    current = directory
    while True:
        tv_file = current / ".tool-versions"
        tv_text = _read_text(tv_file, root)
        if tv_text is not None and len(tv_text) <= 16384:
            rel = tv_file.relative_to(root).as_posix()
            for raw_line in tv_text.splitlines():
                line = raw_line.split("#", 1)[0].strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) >= 2 and parts[0].lower() in alias_set:
                    ver_tok = parts[1].strip()
                    if ver_tok.lower() not in {"system", "latest"}:
                        return f"{rel}#{parts[0]}", ver_tok
        for toml_name in ("mise.toml", ".mise.toml"):
            toml_file = current / toml_name
            if _safe_file(toml_file, root) is None:
                continue
            parsed = _read_toml(toml_file, root)
            tools_sec = parsed.get("tools") if isinstance(parsed, dict) else None
            if not isinstance(tools_sec, dict):
                continue
            rel = toml_file.relative_to(root).as_posix()
            for key, raw_val in tools_sec.items():
                if str(key).lower() not in alias_set:
                    continue
                ver_val = ""
                if isinstance(raw_val, str):
                    ver_val = raw_val.strip()
                elif (
                    isinstance(raw_val, list)
                    and len(raw_val) == 1
                    and isinstance(raw_val[0], str)
                ):
                    ver_val = raw_val[0].strip()
                if ver_val and ver_val.lower() not in {"system", "latest"}:
                    return f"{rel}#tools.{key}", ver_val
        if current == root or not current.is_relative_to(root):
            break
        current = current.parent
    return None


def _format_ver(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def _which_trusted(binary: str, home: Path, *, canonical: bool = False) -> str | None:
    """Preview needs the bin alias on PATH. Install runs the verified file directly."""
    for folder in (*host.version_manager_bins(home), *detect._SYSTEM):
        path = Path(folder) / binary
        if target := detect._executable(path, path.parent):
            return str(target if canonical else path)
        # Homebrew's bin links must stay inside the named formula.
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        formula = "cocoapods" if binary == "pod" else re.escape(binary)
        scope = detect._brew_scope(target, formula)
        if scope and (entry := detect._executable(target, scope)):
            return str(entry if canonical else path)
    return None


def _manager_entry(manager: str, home: Path) -> Path | None:
    """Resolve the same trusted executable or startup script for inspection and setup."""
    if manager == "n":
        if (home / ".n").is_symlink():
            return None
        for prefix in (home / ".n", *detect._BREW):
            target = detect._executable(prefix / "bin/n", prefix / "lib/node_modules/n")
            if target and target == prefix / "lib/node_modules/n/bin/n":
                return target
    if manager in ("nvm", "sdkman", "gvm"):
        base = home / ("." + manager)
        script = {"nvm": "nvm.sh", "sdkman": "bin/sdkman-init.sh", "gvm": "scripts/gvm"}
        target = detect._contained(base / script[manager], base)
        return target if target and target.is_file() else None
    if manager == "xcode":
        swift = Path("/usr/bin/swift")
        return swift if swift.is_file() else None
    if manager == "fvm":
        target = detect._executable(home / ".pub-cache/bin/fvm", home / ".pub-cache")
        if target:
            return target
    if manager == "fnm":
        has_home = (
            detect._contained(home / ".local/share/fnm", home) is not None
            or detect._contained(home / "Library/Application Support/fnm", home)
            is not None
        )
        if not has_home:
            return None
    if manager in ("n", "volta", "mise", "asdf", "pyenv"):
        folder = ".local/share/mise" if manager == "mise" else "." + manager
        if host._safe_canonical_dir(home / folder) is None:
            return None
    if manager == "uv":
        has_uv = (
            detect._contained(home / ".local/share/uv", home) is not None
            or detect._executable(home / ".local/bin/uv", home / ".local/bin")
            is not None
        )
        if not has_uv:
            return None
    path = _which_trusted(manager, home, canonical=True)
    return Path(path) if path else None


def _manager_installed(manager: str, home: Path) -> bool:
    return _manager_entry(manager, home) is not None


def _preferred_manager(
    default_manager: str, home: Path, *, has_vendor_tag: bool = False
) -> str:
    """Keep the default manager when installed or when no alternative is present;
    otherwise adapt to the version manager already configured on this machine."""
    if _manager_installed(default_manager, home):
        return default_manager
    if default_manager == "sdkman" and has_vendor_tag:
        return default_manager
    for alt in _ALT_MANAGERS.get(default_manager, ()):
        if _manager_installed(alt, home):
            return alt
    return default_manager


def _actions(manager, targets):
    """Only validated literal versions enter the fixed argument templates."""
    actions = []
    asdf_plugins = {"node": "nodejs", "go": "golang"}
    for tool, version in targets:
        if not version:
            continue
        pattern = detect._VERSION
        if tool == "java":
            pattern += r"-[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*"
        if not re.fullmatch(pattern, version):
            continue
        if manager in ("mise", "asdf") and "-" in version:
            continue
        args = {
            "n": ["n", "download", version],
            "fnm": ["fnm", "install", version],
            "nvm": ["nvm", "install", version],
            "volta": ["volta", "fetch", f"node@{version}"],
            "pyenv": ["pyenv", "install", version],
            "uv": ["uv", "python", "install", version],
            "fvm": ["fvm", "install", version],
            "gvm": ["gvm", "install", f"go{version}", "-B"],
            "sdkman": ["sdk", "install", tool, version],
            "mise": ["mise", "install", f"{tool}@{version}"],
            "asdf": ["asdf", "install", asdf_plugins.get(tool, tool), version],
            "rustup": ["rustup", "toolchain", "install", version],
            "rbenv": ["rbenv", "install", version],
        }[manager]
        actions.append({"tool": tool, "version": version, "argv": args})
    prefix = {
        "n": 'N_PREFIX="$HOME/.n" ',
        "nvm": 'source "$HOME/.nvm/nvm.sh" && ',
        "gvm": 'source "$HOME/.gvm/scripts/gvm" && ',
        "sdkman": 'source "$HOME/.sdkman/bin/sdkman-init.sh" && ',
    }.get(manager, "")
    return actions, prefix + " && ".join(
        shlex.join(a["argv"]) for a in actions
    ) if actions else ""


def _report(
    directory,
    root,
    home,
    stack,
    ecosystem,
    manager,
    sources,
    installed,
    matched,
    targets=(),
    notes=None,
    *,
    ready=None,
    spec=None,
):
    notes = list(notes or ())
    has_java_vendor_tag = any(
        tool == "java" and isinstance(ver, str) and "-" in ver for tool, ver in targets
    )
    manager = _preferred_manager(manager, home, has_vendor_tag=has_java_vendor_tag)
    actions, cmd = _actions(manager, targets)
    if ready is None:
        ready = bool(matched)
    if not ready and not actions and not notes:
        notes.append("无法确定可安装的精确版本，请核对项目声明和管理器版本列表")
    return {
        "stack": stack,
        "ecosystem": ecosystem,
        "subdir": directory.relative_to(root).as_posix(),
        "version_sources": sources,
        "required_spec": spec or " & ".join(sources.values()) or "未指定版本",
        "recommended_manager": manager,
        "manager_installed": _manager_installed(manager, home),
        "sdk_installed": bool(installed),
        "sdk_ready": ready,
        "matched_version": ", ".join(
            (name + " " if ecosystem == "jvm" else "") + value[0]
            for name, value in matched.items()
        )
        or None,
        "matched_executable": next((str(value[1]) for value in matched.values()), None),
        "executables": {name: str(value[1]) for name, value in matched.items()},
        "install_manager_cmd": _MANAGER_INSTALL_CMDS[manager],
        "install_sdk_cmd": cmd,
        "install_actions": actions,
        "notes": notes,
    }


def _match(installed, tests):
    for version, exe, _ in installed:
        if all(check(version) for check in tests):
            return _format_ver(version), exe
    return None


def _language(
    directory,
    root,
    home,
    stack,
    tool,
    manager,
    sources,
    installed,
    tests,
    errors,
    target,
    notes=(),
):
    if errors:
        sources = {}
    matched = None if errors else _match(installed, tests)
    if (
        target
        and not errors
        and not all(check(detect._version(target)) for check in tests)
    ):
        errors.append("版本声明相互冲突，需先确认")
        matched = None
    targets = [(tool, target)] if not errors and not matched else []
    report = _report(
        directory,
        root,
        home,
        stack,
        "flutter" if tool == "flutter" else tool,
        manager,
        sources,
        installed,
        {tool: matched} if matched else {},
        targets,
        [*errors, *notes],
    )
    # Invalid declarations are redacted above, but they still rule out a fallback.
    if errors:
        report["_invalid_spec"] = True
    return report


def _exact(spec):
    """A range or partial pin is not an installable patch version."""
    match = re.fullmatch(r"={0,2}v?([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})", spec.strip())
    return match[1] if match else None


def _workspace_globs(root: Path) -> list[str]:
    patterns: list[str] = []
    pkg = _read_json(root / "package.json", root)
    raw_ws = pkg.get("workspaces")
    if isinstance(raw_ws, list):
        patterns.extend(item for item in raw_ws if isinstance(item, str))
    elif isinstance(raw_ws, dict) and isinstance(raw_ws.get("packages"), list):
        patterns.extend(item for item in raw_ws["packages"] if isinstance(item, str))
    pnpm_ws = _read_text(root / "pnpm-workspace.yaml", root)
    if pnpm_ws:
        for match in re.finditer(
            r"^\s*-\s*['\"]?([^'\"\n#]+)['\"]?", pnpm_ws, re.MULTILINE
        ):
            patterns.append(match[1].strip())
    go_work = _read_text(root / "go.work", root)
    if go_work:
        for match in re.finditer(
            r"^\s*(?:use\s+)?(\./[^\s)]+|[A-Za-z0-9_.-][^\s)]*)", go_work, re.MULTILINE
        ):
            token = match[1].strip().removeprefix("./")
            if token not in {"go", "toolchain", "use", "("}:
                patterns.append(token)
    return patterns


def _candidate_dirs(root: Path, target: Path):
    # Always inspect the requested project even if outside the usual monorepo layout.
    found = {root: None}
    truncated = False

    def add(candidate):
        nonlocal truncated
        if candidate in found or not candidate.is_relative_to(root):
            return
        if any(
            p in _SKIP_DIRS or p.startswith(".")
            for p in candidate.relative_to(root).parts
        ):
            return
        try:
            if not candidate.is_dir() or candidate.resolve(strict=True) != candidate:
                return
        except (OSError, RuntimeError):
            return
        if len(found) >= _MAX_SCAN_DIRS:
            truncated = True
            return
        found[candidate] = None

    add(target)
    for parent in target.parents:
        if parent == root:
            break
        add(parent)

    # Walk only workspace globs under the root, without following symlinks.
    def children(parent):
        try:
            return sorted(
                p
                for p in parent.iterdir()
                if not p.name.startswith(".")
                and p.name not in _SKIP_DIRS
                and not p.is_symlink()
                and p.is_dir()
            )
        except OSError:
            return []

    def expand(parent, parts):
        nonlocal truncated
        if truncated:
            return
        if not parts:
            add(parent)
            return
        head, *tail = parts
        if head == "**":
            expand(parent, tail)
        for p in children(parent):
            if truncated:
                break
            if head == "**":
                if len(p.relative_to(root).parts) > 12:
                    truncated = True
                    return
                expand(p, parts)
            elif fnmatch.fnmatchcase(p.name, head):
                expand(p, tail)

    for index, pattern in enumerate(_workspace_globs(root)):
        if index >= _MAX_SCAN_DIRS:
            truncated = True
            break
        parts = Path(pattern).parts
        if (
            not parts
            or pattern.startswith(("!", "/"))
            or ".." in parts
            or "\\" in pattern
        ):
            continue
        if len(parts) > 12 or parts.count("**") > 1:
            truncated = True
            break
        expand(root, parts)
        if truncated:
            break

    for child in children(root):
        if truncated:
            break
        if child.name in _MONOREPO_CONTAINERS:
            if any(
                (child / name).is_file()
                for name in (
                    "package.json",
                    "pom.xml",
                    "pubspec.yaml",
                    "go.mod",
                    "pyproject.toml",
                    "settings.gradle",
                    "settings.gradle.kts",
                )
            ):
                add(child)
            for sub in children(child):
                add(sub)
                if truncated:
                    break
        else:
            add(child)
    return sorted(found, key=lambda p: len(p.parts)), truncated


def _classify_js_flavor(pkg: dict) -> str:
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
    if any(
        dep.startswith("@dcloudio/uni-") or dep == "@dcloudio/vite-plugin-uni"
        for dep in deps
    ):
        return "uni-app"
    if "nuxt" in deps:
        return "nuxt"
    if deps & {"vue", "@vitejs/plugin-vue"}:
        return "vue"
    if "next" in deps:
        return "nextjs"
    if deps & {"react", "@vitejs/plugin-react"}:
        return "react"
    if "@nestjs/core" in deps:
        return "nestjs"
    if deps & {"svelte", "@sveltejs/kit"}:
        return "svelte"
    if "astro" in deps:
        return "astro"
    return "node"


def _inspect_node_in_dir(
    directory: Path, root: Path, home: Path, has_child_package: bool, nodes
) -> dict | None:
    has_pkg = _safe_file(directory / "package.json", root) is not None
    own_pins = [
        name
        for name in (".node-version", ".nvmrc", ".n-node-version")
        if _safe_file(directory / name, root) is not None
    ]
    if not has_pkg and not (directory == root and own_pins):
        return None
    # If root only holds .node-version for a child subproject (like web/package.json),
    # let the child subproject report it rather than emitting a duplicate bare entry.
    if directory == root and not has_pkg and has_child_package:
        return None
    pkg = _read_json(directory / "package.json", root) if has_pkg else {}
    flavor = _classify_js_flavor(pkg) if has_pkg else "node"
    sources: dict[str, str] = {}
    tests = []
    parse_errors: list[str] = []

    for pin_name in (".node-version", ".nvmrc", ".n-node-version"):
        inherited = _ancestor_file_text(directory, root, pin_name)
        if inherited is not None:
            rel_name, raw_text = inherited
            cleaned = raw_text.strip().removeprefix("v")
            if cleaned:
                sources[rel_name] = cleaned
                try:
                    tests.append(detect._prefix(cleaned))
                except ValueError:
                    parse_errors.append(f"无法解析 {rel_name} 的版本声明")

    if not sources and not parse_errors:
        tv_pin = _ancestor_tool_versions_pin(directory, root, ("nodejs", "node"))
        if tv_pin is not None:
            rel_name, raw_text = tv_pin
            cleaned = raw_text.strip().removeprefix("v")
            if cleaned:
                sources[rel_name] = cleaned
                try:
                    tests.append(detect._prefix(cleaned))
                except ValueError:
                    parse_errors.append(f"无法解析 {rel_name} 的版本声明")

    engines = pkg.get("engines")
    if isinstance(engines, dict) and isinstance(engines.get("node"), str):
        eng_raw = engines["node"].strip()
        if eng_raw:
            rel_pkg = (directory / "package.json").relative_to(root).as_posix()
            sources[f"{rel_pkg}#engines.node"] = eng_raw
            try:
                tests.append(detect._constraints(eng_raw))
            except ValueError:
                parse_errors.append(f"无法解析 {rel_pkg} engines.node 的版本声明")

    installed = nodes()
    if (
        has_pkg
        and not pkg
        and (_read_text(directory / "package.json", root) or "").strip() != "{}"
    ):
        parse_errors.append("无法读取 package.json")
    target = next((v for s in sources.values() if (v := _exact(s))), None)
    return _language(
        directory,
        root,
        home,
        flavor,
        "node",
        "n",
        sources,
        installed,
        tests,
        parse_errors,
        target,
    )


def _inspect_static_html_in_dir(
    directory: Path, root: Path, has_other_stack: bool
) -> dict | None:
    """Detect zero-framework static HTML sites (index.html without package.json).

    Skips directories already covered by a framework stack and skips Flutter's
    embedded `web/` shell when the parent directory is a Flutter project."""
    if has_other_stack:
        return None
    if _safe_file(directory / "index.html", root) is None:
        return None
    if _safe_file(directory / "package.json", root) is not None:
        return None
    if directory != root and directory.name == "web":
        parent_pubspec = _read_text(directory.parent / "pubspec.yaml", root)
        if parent_pubspec is not None and re.search(
            r"^\s+sdk:\s*flutter\s*(?:#.*)?$", parent_pubspec, re.MULTILINE
        ):
            return None
    has_build_sh = _safe_file(directory / "build.sh", root) is not None
    return {
        "stack": "static-html",
        "ecosystem": "static",
        "subdir": directory.relative_to(root).as_posix(),
        "version_sources": {},
        "required_spec": "纯静态 HTML（含 build.sh）"
        if has_build_sh
        else "纯静态 HTML",
        "recommended_manager": "",
        "manager_installed": True,
        "sdk_installed": True,
        "sdk_ready": True,
        "matched_version": None,
        "matched_executable": None,
        "executables": {},
        "install_manager_cmd": "",
        "install_sdk_cmd": "",
        "install_actions": [],
        "notes": [],
    }


def _inspect_python_in_dir(directory: Path, root: Path, home: Path) -> dict | None:
    markers = (
        "pyproject.toml",
        ".python-version",
        "requirements.txt",
        "Pipfile",
        "uv.lock",
        "poetry.lock",
        "setup.py",
        "setup.cfg",
    )
    has_marker = any(_safe_file(directory / name, root) is not None for name in markers)
    if not has_marker and not any(directory.glob("requirements-*.txt")):
        return None

    sources: dict[str, str] = {}
    tests = [lambda v: v[0] == 3]
    parse_errors: list[str] = []

    inherited_pin = _ancestor_file_text(directory, root, ".python-version")
    if inherited_pin is None:
        inherited_pin = _ancestor_tool_versions_pin(directory, root, ("python",))
    if inherited_pin is not None:
        rel_pin, raw_pin = inherited_pin
        pin_val = raw_pin.strip()
        if pin_val:
            sources[rel_pin] = pin_val
            try:
                tests.append(detect._prefix(pin_val))
            except ValueError:
                parse_errors.append(f"无法解析 {rel_pin} 的版本声明")

    pyproject_path = directory / "pyproject.toml"
    pyproject = _read_toml(pyproject_path, root)
    if _safe_file(pyproject_path, root) and not pyproject:
        parse_errors.append("pyproject.toml 为空或无法解析，请人工核对版本声明")
    project_sec = pyproject.get("project")
    if isinstance(project_sec, dict) and isinstance(
        project_sec.get("requires-python"), str
    ):
        req = project_sec["requires-python"].strip()
        if req:
            rel_py = (directory / "pyproject.toml").relative_to(root).as_posix()
            sources[f"{rel_py}#requires-python"] = req
            try:
                tests.append(detect._constraints(req, python=True))
            except ValueError:
                parse_errors.append(f"无法解析 {rel_py} requires-python 的版本声明")

    installed = detect.installed_pythons(detect._Plan(root), tests)
    target = next((v for s in sources.values() if (v := _exact(s))), None)
    return _language(
        directory,
        root,
        home,
        "python",
        "python",
        "pyenv",
        sources,
        installed,
        tests,
        parse_errors,
        target,
    )


def _inspect_go_in_dir(directory: Path, root: Path, home: Path) -> dict | None:
    mod = _read_text(directory / "go.mod", root)
    workspace = _ancestor_file_text(directory, root, "go.work")
    if mod is None and not (workspace and (directory / "go.work").is_file()):
        return None
    files = []
    if mod is not None:
        files.append(((directory / "go.mod").relative_to(root).as_posix(), mod))
    if workspace:
        files.append(workspace)
    sources = {}
    tests = []
    errors = []
    minimum = None
    minimum_raw = ""
    pins = []
    for name, text in files:
        for kind, value in re.findall(
            r"^[ \t]*(go|toolchain)[ \t]+(\S+)", text, re.MULTILINE
        ):
            if kind == "toolchain" and value == "default":
                continue
            raw = value.removeprefix("go") if kind == "toolchain" else value
            sources[f"{name}#{kind}"] = (">=" if kind == "go" else "") + raw
            if not re.fullmatch(detect._VERSION, raw) or (
                kind == "toolchain" and not value.startswith("go")
            ):
                errors.append(f"无法解析 {name} 的 {kind} 声明")
                continue
            if kind == "go":
                ver = detect._version(raw)
                if (
                    minimum is None
                    or ver > minimum
                    or (
                        ver == minimum
                        and len(raw.split(".")) > len(minimum_raw.split("."))
                    )
                ):
                    minimum = ver
                    minimum_raw = raw
            else:
                pins.append(raw)
    if not pins:
        tv_go = _ancestor_tool_versions_pin(directory, root, ("golang", "go"))
        if tv_go is not None:
            rel_go, raw_go = tv_go
            cleaned_go = raw_go.strip().removeprefix("go")
            sources[rel_go] = cleaned_go
            if re.fullmatch(detect._VERSION, cleaned_go):
                pins.append(cleaned_go)
            else:
                errors.append(f"无法解析 {rel_go} 的版本声明")
    if minimum:
        tests.append(lambda version, minimum=minimum: version >= minimum)
    for pin in pins:
        tests.append(detect._prefix(pin))
    pinned = pins[0] if pins else None
    if minimum:
        min_target = (
            f"{minimum[0]}.{minimum[1]}"
            if minimum[:2] < (1, 21)
            and minimum[2] == 0
            and len(minimum_raw.split(".")) < 3
            else _format_ver(minimum)
        )
    else:
        min_target = None
    target = _exact(pinned) if pinned else min_target
    return _language(
        directory,
        root,
        home,
        "go",
        "go",
        "gvm",
        sources,
        detect.installed_go(detect._Plan(root)),
        tests,
        errors,
        target,
    )


def _inspect_flutter_in_dir(directory: Path, root: Path, home: Path) -> dict | None:
    pubspec = _read_text(directory / "pubspec.yaml", root)
    if pubspec is None:
        return None
    is_flutter = bool(
        re.search(r"^\s+sdk:\s*flutter\s*(?:#.*)?$", pubspec, re.MULTILINE)
    )
    sources: dict[str, str] = {}
    flutter_tests = []
    dart_tests = []
    parse_errors: list[str] = []

    for rel_file, key in (
        (".fvmrc", "flutter"),
        (".fvm/fvm_config.json", "flutterSdkVersion"),
    ):
        inherited = _ancestor_file_text(directory, root, rel_file)
        if inherited:
            name, _ = inherited
            val = _read_json(root / name, root).get(key)
            if not isinstance(val, str) or not _exact(val):
                parse_errors.append(f"无法确认 {name} 指定的 Flutter 版本")
                continue
            sources[name] = val.strip()
            flutter_tests.append(detect._prefix(_exact(val)))
    if not sources and not parse_errors:
        tv_fl = _ancestor_tool_versions_pin(directory, root, ("flutter",))
        if tv_fl is not None:
            rel_fl, raw_fl = tv_fl
            cleaned_fl = raw_fl.strip().removeprefix("v")
            if not _exact(cleaned_fl):
                parse_errors.append(f"无法确认 {rel_fl} 指定的 Flutter 版本")
            else:
                sources[rel_fl] = cleaned_fl
                flutter_tests.append(detect._prefix(_exact(cleaned_fl)))
    pinned = next(iter(sources.values()), None)

    env_block = re.search(
        r"^environment:\s*(\n(?:[ \t]+[^\n]*\n?)*)", pubspec, re.MULTILINE
    )
    rel_pub = (directory / "pubspec.yaml").relative_to(root).as_posix()
    if env_block:
        for key_name, bucket in (("flutter", flutter_tests), ("sdk", dart_tests)):
            match = re.search(rf"^\s+{key_name}:\s*(.+)$", env_block[1], re.MULTILINE)
            if match:
                spec = match[1].split(" #", 1)[0].strip().strip("'\"")
                if spec:
                    sources[f"{rel_pub}#environment.{key_name}"] = spec
                    try:
                        bucket.append(detect._constraints(spec))
                    except ValueError:
                        parse_errors.append(
                            f"无法解析 {rel_pub} environment.{key_name} 的版本声明"
                        )

    installed = detect.installed_flutter(detect._Plan(root), dart_tests)
    notes = []
    embedded_execs: dict[str, str] = {}
    embedded_android_home: str | None = None
    android_dir = directory / "android"
    if is_flutter and any(
        _safe_file(android_dir / f, root) is not None
        for f in (
            "build.gradle",
            "build.gradle.kts",
            "settings.gradle",
            "settings.gradle.kts",
            "app/build.gradle",
            "app/build.gradle.kts",
        )
    ):
        plan = detect._Plan(root)
        android_texts = [
            _read_text(android_dir / f, root) or ""
            for f in (
                "build.gradle",
                "build.gradle.kts",
                "settings.gradle",
                "settings.gradle.kts",
                "app/build.gradle",
                "app/build.gradle.kts",
            )
        ]
        combined = "\n".join(t for t in android_texts if t)
        java_majors = [
            int(m[0] or m[1] or m[2])
            for m in re.findall(
                r"VERSION_(\d+)|JavaLanguageVersion\.of\(\s*(\d+)\s*\)|jvmToolchain\(\s*(\d+)\s*\)",
                combined,
            )
            if (m[0] or m[1] or m[2]).isdigit()
        ]
        target_major = max(java_majors) if java_majors else 17
        java_inv = detect.installed_java(plan)
        exact_java = next(
            (item for item in java_inv if item[0][0] == target_major), None
        )
        compat_java = exact_java or next(
            (item for item in java_inv if item[0][0] >= target_major), None
        )
        if compat_java is not None:
            embedded_execs["java"] = str(compat_java[1])
        gradle_inv = detect.installed_gradle(plan)
        if gradle_inv:
            embedded_execs["gradle"] = str(gradle_inv[0][1])

        from .previews import android as android_preview

        sdk_candidate = android_preview.sdk()
        missing_android: list[str] = []
        if compat_java is None:
            missing_android.append(f"JDK {target_major}")
        if (
            sdk_candidate.is_absolute()
            and not sdk_candidate.resolve().is_relative_to(root)
            and sdk_candidate.resolve() == sdk_candidate
            and sdk_candidate.is_dir()
        ):
            compile_sdks = re.findall(
                r"\bcompileSdk(?:Version)?\s*(?:=|\()?\s*['\"]?(?:android-)?(\d+)",
                combined,
            )
            ndk_vers = re.findall(
                r"""\bndkVersion\s*(?:=|\()?\s*['"]([0-9.]+)['"]""",
                combined,
            )
            for ver in compile_sdks:
                jar = detect._contained(
                    sdk_candidate / f"platforms/android-{ver}/android.jar",
                    sdk_candidate,
                )
                if not (jar and jar.is_file()):
                    missing_android.append(f"Android SDK platform android-{ver}")
            if not compile_sdks and not detect._dirs(sdk_candidate / "platforms"):
                missing_android.append("Android SDK platforms")
            for ndk in ndk_vers:
                ndk_dir = detect._contained(sdk_candidate / "ndk" / ndk, sdk_candidate)
                if not (ndk_dir and ndk_dir.is_dir()):
                    missing_android.append(f"Android NDK {ndk}")
            if not missing_android:
                embedded_android_home = str(sdk_candidate)
        else:
            missing_android.append("Android SDK")
        if missing_android:
            notes.append(
                "检测到内嵌 Android 工程；如需构建 Android 安装包预览，请补齐："
                + "、".join(dict.fromkeys(missing_android))
            )

    ios_dir = directory / "ios"
    if is_flutter and (
        _safe_file(ios_dir / "Podfile", root) is not None
        or (
            not ios_dir.is_symlink()
            and ios_dir.is_dir()
            and any(
                not p.is_symlink() and p.is_dir() for p in ios_dir.glob("*.xcodeproj")
            )
        )
    ):
        missing_ios: list[str] = []
        if not Path("/usr/bin/xcodebuild").is_file():
            missing_ios.append("Xcode")
        if not _which_trusted("pod", home):
            missing_ios.append("CocoaPods (pod)")
        if missing_ios:
            notes.append(
                "检测到内嵌 iOS 工程；如需构建 iOS 安装包预览，请补齐："
                + "、".join(missing_ios)
            )

    report = _language(
        directory,
        root,
        home,
        "flutter" if is_flutter else "dart",
        "flutter",
        "fvm",
        sources,
        installed,
        flutter_tests,
        parse_errors,
        _exact(pinned) if pinned else None,
        notes,
    )
    if embedded_execs:
        report["_embedded_executables"] = embedded_execs
    if embedded_android_home:
        report["android_home"] = embedded_android_home
    return report


def _inspect_jvm_in_dir(
    directory: Path, root: Path, home: Path, *, covered_gradle_roots: set[Path]
) -> dict | None:
    # Skip subprojects that belong to an ancestor settings.gradle(.kts) or Flutter's embedded android/.
    if any(
        directory != gr and directory.is_relative_to(gr) for gr in covered_gradle_roots
    ):
        return None
    if directory.name == "android" and _safe_file(
        directory.parent / "pubspec.yaml", root
    ):
        return None

    has_settings = any(
        _safe_file(directory / f, root) is not None
        for f in ("settings.gradle", "settings.gradle.kts")
    )
    build_texts = [
        _read_text(directory / f, root) or ""
        for f in (
            "build.gradle",
            "build.gradle.kts",
            "app/build.gradle",
            "app/build.gradle.kts",
        )
    ]
    combined_build = "\n".join(t for t in build_texts if t)
    pom_text = _read_text(directory / "pom.xml", root)
    has_gradle = has_settings or bool(combined_build)
    if not has_gradle and pom_text is None:
        return None

    if has_settings:
        combined_build += "\n" + "\n".join(
            _read_text(directory / f, root) or ""
            for f in ("settings.gradle", "settings.gradle.kts")
        )
        covered_gradle_roots.add(directory)

    is_android = has_gradle and (
        bool(
            re.search(
                r"com\.android\.(?:application|library)|android\s*\{",
                combined_build,
            )
        )
        or _safe_file(directory / "app/src/main/AndroidManifest.xml", root) is not None
        or _safe_file(directory / "src/main/AndroidManifest.xml", root) is not None
    )
    stack_name = (
        "android" if is_android else ("java-gradle" if has_gradle else "java-maven")
    )

    sources: dict[str, str] = {}
    notes = []
    plan = detect._Plan(root)
    sdkman = _ancestor_file_text(directory, root, ".sdkmanrc")
    pins = {"java": [], "gradle": [], "maven": []}
    if sdkman:
        name, text = sdkman
        for tool in pins:
            for pin in detect._setting(text, tool):
                pins[tool].append(pin)
                sources[f"{name}#{tool}"] = pin
    java_file = _ancestor_file_text(directory, root, ".java-version")
    if java_file:
        name, text = java_file
        pins["java"].append(text.strip())
        sources[name] = text.strip()
    if pom_text:
        pom_ver = re.search(
            r"<(?:java\.version|maven\.compiler\.release|maven\.compiler\.source)>\s*(\d+(?:\.\d+)*)\s*</",
            pom_text,
        )
        if pom_ver:
            sources[(directory / "pom.xml").relative_to(root).as_posix()] = pom_ver[1]
            pins["java"].append("8" if pom_ver[1] == "1.8" else pom_ver[1])
    for value in re.findall(
        r"JavaLanguageVersion\.of\(\s*(\d+)\s*\)|jvmToolchain\(\s*(\d+)\s*\)",
        combined_build,
    ):
        version = value[0] or value[1]
        sources["Gradle toolchain"] = version
        pins["java"].append(version)

    wrapper = directory / "gradle/wrapper/gradle-wrapper.properties"
    wrapper_text = _read_text(wrapper, root)
    if wrapper_text is not None:
        urls = detect._setting(wrapper_text, "distributionUrl")
        match = (
            re.search(rf"/gradle-({detect._VERSION})-(?:bin|all)\.zip$", urls[0])
            if len(urls) == 1
            else None
        )
        if match:
            sources[wrapper.relative_to(root).as_posix()] = match[1]
            pins["gradle"].append(match[1])
        else:
            plan.block("不能识别 Gradle wrapper 版本")
    for jvm_tool in ("java", "gradle", "maven"):
        if not pins[jvm_tool]:
            tv_jvm = _ancestor_tool_versions_pin(directory, root, (jvm_tool,))
            if tv_jvm is not None:
                sources[tv_jvm[0]] = tv_jvm[1].strip()
                pins[jvm_tool].append(tv_jvm[1].strip())
    matched = {}
    targets = []
    installed = True
    tools = ["java"]
    if has_gradle:
        tools.append("gradle")
    if pom_text is not None:
        tools.append("maven")
    plugin_tests = {"java": [], "gradle": [], "maven": []}
    if is_android:
        detect.android_plugin_constraints(
            plan,
            combined_build,
            [("Gradle", v) for v in pins["gradle"]],
            plugin_tests["java"],
            plugin_tests["gradle"],
        )
        if not pins["java"]:
            plugin_tests["java"].append(lambda v: v[0] >= 17)
    for tool in tools:
        tags = set()
        numeric = []
        for pin in pins[tool]:
            if len(pin) > _MAX_VERSION_BYTES or not pin.isprintable():
                plan.block(f"无法识别 {tool} 的版本声明")
                continue
            if tool == "java" and re.fullmatch(
                rf"{detect._VERSION}-[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*", pin
            ):
                tags.add(pin)
                numeric.append(pin.split("-", 1)[0])
            else:
                numeric.append(pin)
        if len(tags) > 1:
            plan.block("JDK 发行版声明冲突")
        tests = detect._pins(plan, [(tool, v) for v in numeric])
        for v in numeric:
            if (
                re.fullmatch(detect._VERSION, v)
                and (tool == "java" or _exact(v))
                and not all(check(detect._version(v)) for check in plugin_tests[tool])
            ):
                plan.block(f"{tool} 声明与 Android Gradle Plugin 的要求不符")
        tests.extend(plugin_tests[tool])
        if tool == "java":
            inventory = detect.installed_java(plan, tags)
        elif tool == "gradle":
            inventory = detect.installed_gradle(plan)
        elif tool == "maven":
            inventory = detect.installed_maven(plan)
        else:
            inventory = detect.installed_sdkman(plan, tool)
        installed = installed and bool(inventory)
        found = _match([i for i in inventory if not tags or i[2].name in tags], tests)
        if found:
            matched["mvn" if tool == "maven" else tool] = found
        elif tool == "java" and len(tags) == 1:
            targets.append((tool, next(iter(tags))))
        elif tool != "java" and numeric:
            targets.append((tool, max(numeric, key=lambda v: len(v.split(".")))))
        else:
            notes.append(f"缺少匹配的 {tool}，请从 SDKMAN 可用版本中确认完整标识")
    if has_gradle:
        properties = _read_text(directory / "gradle.properties", root)
        if detect._setting(properties, "org.gradle.java.home"):
            plan.block("Gradle 声明了项目自定义 JDK 路径，请人工核对")
        daemon = _read_text(directory / "gradle/gradle-daemon-jvm.properties", root)
        if "java" in matched and any(
            v != matched["java"][0].split(".")[0]
            for v in detect._setting(daemon, "toolchainVersion")
        ):
            plan.block("Gradle daemon JDK 与已选 SDKMAN JDK 不一致")
    notes.extend(plan.blockers)
    if plan.blockers:
        sources = {}
    android_home = None
    if is_android:
        from .previews import android

        android_home = android.sdk()
        if (
            not android_home.is_absolute()
            or android_home.resolve().is_relative_to(root)
            or android_home.resolve() != android_home
        ):
            notes.append("Android SDK 路径不可信")
            android_home = home / "Library/Android/sdk"
        platforms = re.findall(
            r"\bcompileSdk(?:Version)?\s*(?:=|\()?\s*['\"]?(?:android-)?(\d+)",
            combined_build,
        )
        builds = re.findall(
            r"""\bbuildToolsVersion\s*(?:=|\()?\s*['"]([0-9.]+)['"]""", combined_build
        )
        platform_dirs = detect._dirs(android_home / "platforms")
        build_dirs = detect._dirs(android_home / "build-tools")

        def available(dirs, name, files):
            return any(
                (not name or d.name == name)
                and all(
                    (p := detect._contained(d / file, android_home))
                    and p.is_file()
                    and (file != "aapt2" or os.access(p, os.X_OK))
                    for file in files
                )
                for d in dirs
            )

        if not all(
            available(platform_dirs, "android-" + v if v else "", ["android.jar"])
            for v in platforms or [""]
        ):
            notes.append("缺少 Android SDK platform 或 android.jar，请检查 compileSdk")
        if not all(
            available(build_dirs, v, ["aapt2", "lib/apksigner.jar"])
            for v in builds or [""]
        ):
            notes.append("缺少 Android SDK build-tools、aapt2 或 apksigner.jar")
        if not platform_dirs or not build_dirs:
            installed = False
    item = _report(
        directory,
        root,
        home,
        stack_name,
        "jvm",
        "sdkman",
        sources,
        installed,
        matched,
        [] if plan.blockers else targets,
        notes,
        ready=len(matched) == len(tools) and not notes,
        spec=" & ".join(f"{k}={v}" for k, v in sources.items()) or " + ".join(tools),
    )
    if android_home and item["sdk_ready"]:
        item["android_home"] = str(android_home)
    return item


def _inspect_other_stacks_in_dir(directory: Path, root: Path, home: Path):
    for file, stack, manager, tool in [
        ("Cargo.toml", "rust", "rustup", "cargo"),
        ("Gemfile", "ruby", "rbenv", "ruby"),
        ("Package.swift", "swift", "xcode", "swift"),
    ]:
        if (
            stack == "swift"
            and directory.name in ("ios", "macos")
            and _safe_file(directory.parent / "pubspec.yaml", root)
        ):
            continue
        if not _safe_file(directory / file, root) and not (
            stack == "swift" and any(directory.glob("*.xcodeproj"))
        ):
            continue
        sources = {}
        if stack == "rust":
            cfg = _read_toml(directory / "rust-toolchain.toml", root).get("toolchain")
            if isinstance(cfg, dict) and isinstance(cfg.get("channel"), str):
                sources["rust-toolchain.toml"] = cfg["channel"]
        if stack == "ruby" and (
            pin := _ancestor_file_text(directory, root, ".ruby-version")
        ):
            sources[pin[0]] = pin[1].strip()
        version = next(iter(sources.values()), "")
        if not _exact(version):
            sources = {}
        yield _report(
            directory,
            root,
            home,
            stack,
            stack,
            manager,
            sources,
            _which_trusted(tool, home),
            {},
            [(tool, _exact(version))],
            ["仅识别清单，需手动核对工具链和版本"],
            ready=False,
        )


def _registrations(git_root: Path, location: Path) -> tuple[list[dict], str]:
    """Read existing settings only. A locked/old DB must not look like a new project."""
    file = db.home() / "bugpilot.sqlite3"
    if not file.is_file():
        return [], projects.registration_snapshot(git_root, location, [])
    results = []
    with closing(
        sqlite3.connect(file.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as conn:
        conn.row_factory = sqlite3.Row
        matches = projects.repo_matches(conn, git_root)
        for row in matches:
            repos = json.loads(row["repos"])
            repo = next(r for r in repos if r["path"] == str(git_root))
            results.append(
                {
                    "id": row["id"],
                    "role": "primary" if row["root"] == str(git_root) else "linked",
                    "root": row["root"],
                    "access": row["access"],
                    "enabled": bool(
                        row["enabled"]
                        and not row["fault"]
                        and not any(r["blockers"] for r in repos)
                    ),
                    "paused": not bool(row["enabled"]),
                    "auto_merge": bool(row["auto_merge"]),
                    "main_branch": repo["branch"],
                    "guide_dir": repo.get("guide_dir") or ".",
                    "guides": repo.get("guides") or [],
                    "repo_count": len(repos),
                }
            )
    return results, projects.registration_snapshot(git_root, location, matches)


def _scan(root, target):
    home = Path.home().resolve()
    dirs, truncated = _candidate_dirs(root, target)
    # Pi starts at repository roots. An explicitly inspected deep subdirectory
    # can reveal a toolchain that the automatic root scan would never see.
    auto_dirs = set(dirs if target == root else _candidate_dirs(root, root)[0])

    @cache
    def nodes():
        prefix = Path(os.environ.get("N_PREFIX") or home / ".n")
        return [
            item
            for item in detect.installed_nodes(prefer=prefix)
            if not (item[2].is_relative_to(root) or root.is_relative_to(item[2]))
        ]

    covered = set()
    stacks = []
    has_child_package = any(
        _safe_file(d / "package.json", root) for d in dirs if d != root
    )
    for directory in dirs:
        items = [
            _inspect_flutter_in_dir(directory, root, home),
            _inspect_jvm_in_dir(directory, root, home, covered_gradle_roots=covered),
            _inspect_python_in_dir(directory, root, home),
            _inspect_go_in_dir(directory, root, home),
            _inspect_node_in_dir(directory, root, home, has_child_package, nodes),
            *_inspect_other_stacks_in_dir(directory, root, home),
        ]
        static_item = _inspect_static_html_in_dir(
            directory, root, any(item is not None for item in items)
        )
        if static_item is not None:
            items.append(static_item)
        for item in items:
            if item:
                if directory not in auto_dirs:
                    item["notes"].append(
                        "仅指定子目录时识别，修复工作树不能自动选择此模块版本"
                    )
                    item["agent_path_ready"] = False
                stacks.append(item)
    return stacks, truncated


def _tool_env(stacks, truncated):
    # A single Pi shell has one PATH. Never arbitrarily choose between conflicting modules.
    choices = {}
    for item in stacks:
        for tool, path in item["executables"].items():
            choices.setdefault(tool, set()).add(path)
    embedded_choices: dict[str, set[str]] = {}
    for item in stacks:
        for tool, path in item.get("_embedded_executables", {}).items():
            if tool not in choices:
                embedded_choices.setdefault(tool, set()).add(path)
    for tool, paths_set in embedded_choices.items():
        choices[tool] = paths_set
    selected = {
        k: Path(next(iter(v)))
        for k, v in choices.items()
        if len(v) == 1 and not truncated
    }
    raw_paths = list(dict.fromkeys(str(exe.parent) for exe in selected.values()))
    paths = [
        *(p for p in raw_paths if p not in detect._HOST_BIN),
        *(p for p in raw_paths if p in detect._HOST_BIN),
    ]
    search = os.pathsep.join(paths)
    env = {"PATH": search}
    for tool, key in (("java", "JAVA_HOME"), ("flutter", "FLUTTER_ROOT")):
        if tool in selected:
            env[key] = str(selected[tool].parent.parent)
    if any(item["ecosystem"] in ("flutter", "dart") for item in stacks):
        env["FLUTTER_SUPPRESS_ANALYTICS"] = "true"
    if any(item["ecosystem"] == "go" for item in stacks):
        env["GOTOOLCHAIN"] = "local"
    for item in stacks:
        item["agent_path_ready"] = (
            item.get("agent_path_ready", True)
            and item["sdk_ready"]
            and all(
                tool in selected
                and shutil.which(
                    selected[tool].name if tool == "python" else tool, path=search
                )
                == path
                for tool, path in item["executables"].items()
            )
        )
        if item["sdk_ready"] and not item["agent_path_ready"]:
            if truncated or any(len(choices[t]) > 1 for t in item["executables"]):
                item["notes"].append("扫描未完成或模块工具链不同，请按模块指定版本")
            elif not any("子目录" in note for note in item["notes"]):
                item["notes"].append(
                    "工具目录存在同名可执行文件遮蔽，请使用版本管理器独立目录"
                )
        if item["agent_path_ready"] and "android_home" in item:
            env["ANDROID_HOME"] = env["ANDROID_SDK_ROOT"] = item["android_home"]
    return env


def _readonly_repo_guide(git_root: Path, pid: str | None) -> dict[str, object]:
    """Read managed guide and fallback toolchains without opening a write transaction."""
    if not pid:
        return {}
    file = db.home() / "bugpilot.sqlite3"
    if not file.is_file():
        return {}
    from . import guides

    try:
        with closing(
            sqlite3.connect(file.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as conn:
            conn.row_factory = sqlite3.Row
            return guides.load_for_project(conn, pid).get(str(git_root), {})
    except sqlite3.Error:
        return {}


def _jvm_tool_declared(sources: dict[str, str], tool: str) -> bool:
    for key in sources:
        low = key.lower()
        if key == tool or key.endswith(f"#{tool}"):
            return True
        if tool == "java" and (
            "java" in low or key == "Gradle toolchain" or key.endswith("pom.xml")
        ):
            return True
        if tool == "gradle" and "gradle-wrapper" in low:
            return True
    return False


def _apply_toolchain_fallbacks(
    stacks: list[dict], repo_root: Path, overrides: dict[str, str]
) -> None:
    """Apply registered fallback SDK versions only where the repository lacks version pins."""
    if not overrides:
        return
    from . import guides

    handled: set[str] = set()
    for item in stacks:
        eco = item["ecosystem"]
        if eco in ("node", "python", "go", "flutter"):
            # A declared tool must not reappear as a conflicting synthetic fallback.
            handled.add(eco)
            if (
                not item["version_sources"]
                and not item.get("_invalid_spec")
                and eco in overrides
            ):
                resolved = guides.resolve_toolchain_executable(
                    eco, overrides[eco], repo_root
                )
                if resolved:
                    ver, exe = resolved
                    item["matched_version"] = ver
                    item["matched_executable"] = str(exe)
                    item["executables"] = {eco: str(exe)}
                    item["sdk_ready"] = True
                    item["required_spec"] = f"兜底 {overrides[eco]}"
        elif eco == "jvm":
            updated = False
            for tool in ("java", "gradle", "maven"):
                if _jvm_tool_declared(item["version_sources"], tool):
                    handled.add(tool)
                    continue
                if tool not in overrides:
                    continue
                resolved = guides.resolve_toolchain_executable(
                    tool, overrides[tool], repo_root
                )
                if resolved:
                    _, exe = resolved
                    exe_key = "mvn" if tool == "maven" else tool
                    item["executables"][exe_key] = str(exe)
                    handled.add(tool)
                    updated = True
            if updated:
                needed = {"java"}
                if item["stack"] in ("android", "java-gradle"):
                    needed.add("gradle")
                if item["stack"] == "java-maven":
                    needed.add("mvn")
                blocking = [n for n in item["notes"] if not n.startswith("缺少匹配的 ")]
                if needed <= set(item["executables"]) and not blocking:
                    item["notes"] = blocking
                    item["sdk_ready"] = True
                    item["matched_executable"] = next(
                        iter(item["executables"].values()), None
                    )

    for tool, spec in overrides.items():
        if tool in handled:
            continue
        resolved = guides.resolve_toolchain_executable(tool, spec, repo_root)
        if not resolved:
            continue
        ver, exe = resolved
        exe_key = "mvn" if tool == "maven" else tool
        stacks.append(
            {
                "stack": tool,
                "ecosystem": "jvm" if tool in ("java", "gradle", "maven") else tool,
                "subdir": ".",
                "version_sources": {},
                "required_spec": f"兜底 {spec}",
                "recommended_manager": {
                    "node": "n",
                    "python": "pyenv",
                    "java": "sdkman",
                    "gradle": "sdkman",
                    "maven": "sdkman",
                    "flutter": "fvm",
                    "go": "gvm",
                }[tool],
                "manager_installed": True,
                "sdk_installed": True,
                "sdk_ready": True,
                "matched_version": ver,
                "matched_executable": str(exe),
                "executables": {exe_key: str(exe)},
                "install_manager_cmd": "",
                "install_sdk_cmd": "",
                "install_actions": [],
                "notes": [],
                "_synthetic_fallback": True,
            }
        )


def agent_tool_env(repositories, *, toolchains=None):
    stacks = []
    truncated = False
    lookup: dict[str, dict[str, str]] = {}
    if isinstance(toolchains, dict):
        for key, val in toolchains.items():
            if isinstance(val, dict):
                lookup[str(key)] = val
                try:
                    lookup[str(Path(key).resolve())] = val
                except OSError:
                    pass
    for repo in repositories:
        repo_path = Path(repo)
        items, partial = _scan(repo_path, repo_path)
        overrides = (
            lookup.get(str(repo_path)) or lookup.get(str(repo_path.resolve())) or {}
        )
        if overrides:
            _apply_toolchain_fallbacks(items, repo_path, overrides)
        stacks.extend(items)
        truncated |= partial
    return _tool_env(stacks, truncated)


def baseline_matches_head(root: Path, branch: str) -> bool:
    if not branch:
        return False
    head = detect._git(root, "rev-parse", "--verify", "HEAD")
    return bool(
        head
        and head
        == detect._git(
            root, "rev-parse", "--verify", "--end-of-options", f"refs/heads/{branch}"
        )
    )


def registration_sdks(repos, pid: str | None = None) -> list[dict]:
    """Use Pi's single PATH across repositories. Never switch a user's checkout."""
    scans = []
    incomplete = False
    for repo in repos:
        root = Path(repo.path)
        try:
            if detect._git_root(root)[0] != root:
                raise ValueError("仓库根已变化")
            matches = baseline_matches_head(root, repo.branch)
            stacks, partial = _scan(root, root)
            stored = _readonly_repo_guide(root, pid)
            overrides = dict(stored.get("toolchains") or {})  # type: ignore[arg-type]
            if overrides:
                _apply_toolchain_fallbacks(stacks, root, overrides)
        except (OSError, ValueError, RuntimeError):
            matches, stacks, partial = False, [], True
        scans.append((repo, matches, stacks))
        incomplete |= partial
    _tool_env([item for _, _, items in scans for item in items], incomplete)
    results = []
    for repo, matches, stacks in scans:
        pending = sorted({s["stack"] for s in stacks if not s["agent_path_ready"]})
        results.append(
            {
                "name": repo.name,
                "baseline_matches_head": matches,
                "sdks_ready": matches
                and bool(stacks)
                and not incomplete
                and not pending,
                "pending_stacks": pending,
            }
        )
    return results


def inspect_project(path: Path | None = None, *, branch: str | None = None) -> dict:
    """Inspect a project directory read-only for Git baseline, tech stacks and SDK readiness."""
    raw_target = (path or Path.cwd()).expanduser()
    try:
        resolved_target = raw_target.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法解析目标路径：{raw_target}") from exc
    if resolved_target.is_file():
        resolved_target = resolved_target.parent

    try:
        git_root, _ = detect._git_root(resolved_target)
        is_repo = True
    except ValueError:
        git_root = resolved_target
        is_repo = False

    git_blockers: list[str] = []
    branches: list[str] = []
    main_branch = ""
    conflict: str | None = None
    registration = None
    registrations = []
    snapshot = None

    if is_repo:
        if not detect.independent_git_root(git_root):
            git_blockers.append("请选择独立的 Git 工作目录，不能登记链接工作树")
        all_names = detect._all_branches(git_root)
        conflict = detect.reserved_branch_conflict(all_names)
        if conflict:
            git_blockers.append(detect.reserved_branch_message(conflict))
        branches = detect._branches(git_root)
        main_branch = detect.default_branch(all_names)
        if not main_branch:
            git_blockers.append(
                "仓库尚无带提交的本地基线分支，请先创建首次提交（git commit）"
            )
        registrations, snapshot = _registrations(git_root, resolved_target)
        if len(registrations) == 1 or (
            registrations and registrations[0]["role"] == "primary"
        ):
            registration = registrations[0]
        if branch is not None:
            if branch not in branches:
                git_blockers.append(f"仓库没有可用作主分支的本地分支 {branch}")
        elif registration and registration["main_branch"] not in branches:
            git_blockers.append("已登记的主分支已不存在，请先核对基线")
    else:
        git_blockers.append(
            "目标路径还不是 Git 工作树，登记前需先执行 git init 并创建初始提交"
        )

    from . import guides

    effective_branch = registration["main_branch"] if registration else main_branch
    if branch in branches:
        effective_branch = branch
    stored_guide = _readonly_repo_guide(
        git_root, registration["id"] if registration else None
    )
    stored_toolchains = dict(stored_guide.get("toolchains") or {})  # type: ignore[arg-type]

    stacks, truncated = _scan(git_root, resolved_target)
    if stored_toolchains:
        _apply_toolchain_fallbacks(stacks, git_root, stored_toolchains)
    _tool_env(stacks, truncated)
    stacks = [
        {k: v for k, v in item.items() if not k.startswith("_")}
        for item in stacks
        if not item.get("_synthetic_fallback")
    ]

    rel_guide_dir = "."
    if is_repo and resolved_target.is_relative_to(git_root):
        rel_guide_dir = resolved_target.relative_to(git_root).as_posix()
    # Like a repeat init at the root, keep the registered subdirectory and legacy files.
    registered_paths = ()
    if registration and rel_guide_dir == ".":
        rel_guide_dir = registration["guide_dir"]
        registered_paths = tuple(registration["guides"])
    guides_info = (
        guides.inspect_repo_guides(
            git_root,
            effective_branch,
            guide_dir=rel_guide_dir,
            registered_paths=registered_paths,
            managed_content=str(stored_guide.get("content") or ""),
            managed_updated_at=str(stored_guide.get("updated_at") or ""),
            toolchains=stored_toolchains,
        )
        if is_repo
        else {
            "effective_source": "none",
            "ready": False,
            "baseline_branch": "",
            "baseline_files": [],
            "working_tree_files": [],
            "uncommitted_files": [],
            "managed_configured": False,
            "managed_active": False,
            "managed_length": 0,
            "managed_updated_at": "",
            "toolchains": {},
            "notes": [],
        }
    )

    single = not registrations or bool(registration and registration["repo_count"] == 1)
    eligible = is_repo and bool(main_branch) and not git_blockers
    stack_names = {item["stack"] for item in stacks}
    web_stacks = {
        "vue",
        "react",
        "nuxt",
        "nextjs",
        "svelte",
        "astro",
        "uni-app",
        "static-html",
    }
    playwright_info = guides.probe_playwright() if (stack_names & web_stacks) else None
    preview_candidates: list[str] = []
    if "uni-app" in stack_names or _safe_file(
        git_root / "project.config.json", git_root
    ):
        preview_candidates.append("wechat")
    if stack_names & {"android", "flutter", "uni-app"}:
        preview_candidates.append("android")
    has_embedded_ios = any(
        item["stack"] == "flutter"
        and (
            _safe_file(
                git_root
                / ("" if item["subdir"] == "." else item["subdir"])
                / "ios/Podfile",
                git_root,
            )
            is not None
            or any(
                not p.is_symlink() and p.is_dir()
                for p in (
                    git_root / ("" if item["subdir"] == "." else item["subdir"]) / "ios"
                ).glob("*.xcodeproj")
            )
        )
        for item in stacks
    )
    if "swift" in stack_names or has_embedded_ios:
        preview_candidates.append("ios")
    from .previews import static as static_preview

    if static_preview.detect_recipe(git_root) is not None:
        preview_candidates.append("static")

    missing_items = [item for item in stacks if not item["sdk_ready"]]
    return {
        "target_path": str(resolved_target),
        "scan_root": str(git_root),
        "name": git_root.name,
        "git": {
            "is_repo": is_repo,
            "root": str(git_root) if is_repo else None,
            "has_commits": bool(main_branch),
            "branches": branches,
            "default_main_branch": main_branch,
            "baseline_matches_head": is_repo
            and baseline_matches_head(git_root, effective_branch),
            "reserved_branch_conflict": conflict,
            "registered_project_id": registration["id"] if registration else None,
            "blockers": git_blockers,
        },
        "stacks": stacks,
        "guides": guides_info,
        "playwright": playwright_info,
        "ok": True,
        "registration": registration,
        "registrations": registrations,
        "registration_snapshot": snapshot,
        "scan_truncated": truncated,
        "all_sdks_ready": bool(stacks)
        and not truncated
        and all(item["agent_path_ready"] for item in stacks),
        "missing_count": len(missing_items),
        "recommendations": {
            "auto_merge_eligible": single and eligible,
            "preview_candidates": preview_candidates if single else [],
            "agent_repair_eligible": eligible
            and (not registrations or bool(registration and registration["enabled"])),
            "guide_needed": eligible and not guides_info["ready"],
        },
    }
