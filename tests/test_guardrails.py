"""AST static guardrails against process-cleanup regressions and observability black holes."""

from __future__ import annotations

import ast
from pathlib import Path
import unittest

from scripts import check


ROOT = Path(__file__).resolve().parents[1]

# Only approved low-level wrappers may invoke raw os.kill / os.killpg directly.
_ALLOWED_RAW_SIGNALS: dict[str, set[str]] = {
    "src/bugpilot/previews/shared.py": {"signal_pid", "signal_process_group"},
    "scripts/check.py": {"_kill_group"},
}


def _iter_source_files() -> list[Path]:
    files = sorted((ROOT / "src" / "bugpilot").rglob("*.py"))
    files.extend(sorted((ROOT / "scripts").glob("*.py")))
    return files


class _SignalCallVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.os_aliases: set[str] = set()
        self.direct_aliases: dict[str, str] = {}
        self.func_stack: list[str] = []
        self.calls: list[tuple[int, str, str]] = []

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "os":
                self.os_aliases.add(alias.asname or "os")

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "os":
            for alias in node.names:
                if alias.name in ("kill", "killpg"):
                    self.direct_aliases[alias.asname or alias.name] = f"os.{alias.name}"

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.func_stack.append(node.name)
        self.generic_visit(node)
        self.func_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.func_stack.append(node.name)
        self.generic_visit(node)
        self.func_stack.pop()

    def visit_Call(self, node: ast.Call) -> None:
        enclosing = self.func_stack[-1] if self.func_stack else "<module>"
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in ("kill", "killpg")
            and isinstance(func.value, ast.Name)
            and func.value.id in self.os_aliases
        ):
            self.calls.append((node.lineno, f"os.{func.attr}", enclosing))
        elif isinstance(func, ast.Name) and func.id in self.direct_aliases:
            self.calls.append((node.lineno, self.direct_aliases[func.id], enclosing))
        self.generic_visit(node)


class GuardrailTests(unittest.TestCase):
    def test_no_raw_os_kill_or_killpg_outside_approved_wrappers(self):
        violations: list[str] = []
        seen_approved: dict[str, set[str]] = {}
        for path in _iter_source_files():
            rel = path.relative_to(ROOT).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
            visitor = _SignalCallVisitor()
            visitor.visit(tree)
            allowed = _ALLOWED_RAW_SIGNALS.get(rel, set())
            for lineno, symbol, enclosing in visitor.calls:
                if enclosing in allowed:
                    seen_approved.setdefault(rel, set()).add(enclosing)
                else:
                    violations.append(
                        f"{rel}:{lineno} in {enclosing} calls {symbol}; "
                        "use bugpilot.previews.shared signal/sweep helpers instead"
                    )
        self.assertEqual(violations, [], "\n".join(violations))
        # Ensure the allowlist stays aligned with real wrapper functions.
        self.assertEqual(seen_approved, _ALLOWED_RAW_SIGNALS)

    def test_bugpilot_log_error_hints_must_log_exception_diagnostics(self):
        hint = "请查看 bugpilot log"
        missing: list[str] = []
        matched_modules = 0
        for path in sorted((ROOT / "src" / "bugpilot").rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            if hint not in source:
                continue
            matched_modules += 1
            tree = ast.parse(source, filename=rel)
            has_log_exception = False
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    func = node.func
                    if (
                        isinstance(func, ast.Attribute) and func.attr == "log_exception"
                    ) or (isinstance(func, ast.Name) and func.id == "log_exception"):
                        has_log_exception = True
                        break
            if not has_log_exception:
                missing.append(rel)
        self.assertGreaterEqual(matched_modules, 3)
        self.assertEqual(
            missing,
            [],
            f"Modules pointing users to `bugpilot log` must call log_exception: {missing}",
        )

    def test_l2_foundation_files_include_process_and_log_core(self):
        self.assertIn("src/bugpilot/previews/shared.py", check._L2_FOUNDATION_FILES)
        self.assertIn("src/bugpilot/runlog.py", check._L2_FOUNDATION_FILES)


if __name__ == "__main__":
    unittest.main()
