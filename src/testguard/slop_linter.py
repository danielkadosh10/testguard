"""Static AI test slop and reward hacking detector (Python AST + multi language patterns)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .diff_parser import ParsedDiff


@dataclass
class SlopFinding:
    rule: str          # e.g. EMPTY_TEST, TAUTOLOGY, WEAK_ASSERT_ONLY, SWALLOWED_EXCEPTION, MOCKED_SUT, SKIPPED_TEST
    severity: str      # "high" | "medium"
    file_path: str
    line_no: int
    symbol: str        # test function name or context
    message: str


def extract_modified_impl_symbols(repo_root: Path, parsed: ParsedDiff) -> set[str]:
    """Collect function and class names defined or edited in implementation files."""
    symbols: set[str] = set()
    for fc in parsed.impl_code_files:
        if fc.is_deleted:
            continue
        full = repo_root / fc.path
        if not full.is_file():
            continue
        added_nums = {cl.line_no for cl in fc.added_lines}
        if not added_nums:
            continue
        text = full.read_text(encoding="utf-8", errors="replace")
        if PurePosixPath(fc.path).suffix.lower() == ".py":
            try:
                tree = ast.parse(text)
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                    if any(node.lineno <= ln <= end_ln for ln in added_nums):
                        if not node.name.startswith("_"):
                            symbols.add(node.name)
        else:
            # Generic regex fallback for JS/TS/Rust/Go/Java function declarations
            fn_re = re.compile(r"\b(?:fn|function|func|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
            for cl in fc.added_lines:
                m = fn_re.search(cl.text)
                if m:
                    symbols.add(m.group(1))
    return symbols


def scan_test_slop(repo_root: Path, parsed: ParsedDiff) -> list[SlopFinding]:
    """Scan added and modified test code for AI test slop and reward hacking patterns."""
    findings: list[SlopFinding] = []
    impl_symbols = extract_modified_impl_symbols(repo_root, parsed)

    for fc in parsed.test_files:
        if fc.is_deleted:
            continue
        full = repo_root / fc.path
        if not full.is_file():
            continue
        added_nums = {cl.line_no for cl in fc.added_lines}
        if not added_nums:
            continue

        ext = PurePosixPath(fc.path).suffix.lower()
        text = full.read_text(encoding="utf-8", errors="replace")

        if ext == ".py":
            findings.extend(_scan_python_test_file(fc.path, text, added_nums, impl_symbols))
        else:
            findings.extend(_scan_generic_test_file(fc.path, fc.added_lines, impl_symbols))

    # Deduplicate by (rule, file_path, line_no)
    seen: set[tuple[str, str, int]] = set()
    unique: list[SlopFinding] = []
    for f in findings:
        key = (f.rule, f.file_path, f.line_no)
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def _is_test_func_name(name: str) -> bool:
    return name.startswith("test_") or name == "test"


def _scan_python_test_file(
    rel_path: str,
    source: str,
    added_lines: set[int],
    impl_symbols: set[str],
) -> list[SlopFinding]:
    findings: list[SlopFinding] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return findings

    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_test_func_name(node.name):
            continue

        end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
        if not any(node.lineno <= ln <= end_ln for ln in added_lines):
            continue

        # 1. Check skip decorators
        for dec in node.decorator_list:
            dec_src = ast.unparse(dec)
            if "skip" in dec_src.lower():
                findings.append(
                    SlopFinding(
                        rule="SKIPPED_TEST",
                        severity="medium",
                        file_path=rel_path,
                        line_no=dec.lineno,
                        symbol=node.name,
                        message=f"Newly added or edited test `{node.name}` is marked skipped (`@{dec_src}`).",
                    )
                )

        # 2. Check exception swallowing inside test body
        for sub in ast.walk(node):
            if isinstance(sub, ast.ExceptHandler):
                body_is_noop = all(
                    isinstance(stmt, (ast.Pass, ast.Return, ast.Continue))
                    or (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and stmt.value.value is Ellipsis
                    )
                    for stmt in sub.body
                )
                if body_is_noop:
                    findings.append(
                        SlopFinding(
                            rule="SWALLOWED_EXCEPTION",
                            severity="high",
                            file_path=rel_path,
                            line_no=sub.lineno,
                            symbol=node.name,
                            message=f"Test `{node.name}` catches and silently ignores an exception.",
                        )
                    )

        # 3. Check mocking / patching a symbol modified in the implementation diff
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                call_name = _call_tail_name(sub.func)
                if call_name in {"patch", "setattr", "object"}:
                    arg_text = " ".join(ast.unparse(a) for a in sub.args)
                    for sym in sorted(impl_symbols):
                        if re.search(rf"\b{re.escape(sym)}\b", arg_text):
                            findings.append(
                                SlopFinding(
                                    rule="MOCKED_SUT",
                                    severity="high",
                                    file_path=rel_path,
                                    line_no=sub.lineno,
                                    symbol=node.name,
                                    message=f"Test `{node.name}` mocks `{sym}`, which was modified in this diff.",
                                )
                            )
                            break

        # Also check @patch(...) decorators on the test function
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and _call_tail_name(dec.func) in {"patch", "object"}:
                arg_text = " ".join(ast.unparse(a) for a in dec.args)
                for sym in sorted(impl_symbols):
                    if re.search(rf"\b{re.escape(sym)}\b", arg_text):
                        findings.append(
                            SlopFinding(
                                rule="MOCKED_SUT",
                                severity="high",
                                file_path=rel_path,
                                line_no=dec.lineno,
                                symbol=node.name,
                                message=f"Test `{node.name}` patches `{sym}` (modified in this diff) via decorator.",
                            )
                        )
                        break

        # 4. Inspect assertions inside this test function
        total_asserts = 0
        weak_asserts = 0
        tautology_lines: list[tuple[int, str]] = []

        for sub in ast.walk(node):
            if isinstance(sub, ast.Assert):
                total_asserts += 1
                taut = _check_tautology_expr(sub.test)
                if taut:
                    tautology_lines.append((sub.lineno, taut))
                elif _is_weak_assert_expr(sub.test):
                    weak_asserts += 1
            elif isinstance(sub, ast.Call):
                cname = _call_tail_name(sub.func)
                if cname.startswith("assert") or cname in {"raises", "warns", "fail"}:
                    total_asserts += 1
                    taut = _check_unittest_tautology(cname, sub.args)
                    if taut:
                        tautology_lines.append((sub.lineno, taut))
                    elif cname in {"assertIsNotNone", "assertIsInstance"}:
                        weak_asserts += 1
                elif isinstance(sub.func, ast.Attribute) and sub.func.attr == "raises":
                    total_asserts += 1

        for ln, expr_desc in tautology_lines:
            findings.append(
                SlopFinding(
                    rule="TAUTOLOGY",
                    severity="high",
                    file_path=rel_path,
                    line_no=ln,
                    symbol=node.name,
                    message=f"Tautological assertion in `{node.name}` (`{expr_desc}`) always passes.",
                )
            )

        if total_asserts == 0:
            findings.append(
                SlopFinding(
                    rule="EMPTY_TEST",
                    severity="high",
                    file_path=rel_path,
                    line_no=node.lineno,
                    symbol=node.name,
                    message=f"Test `{node.name}` contains zero assertions.",
                )
            )
        elif weak_asserts == total_asserts and not tautology_lines:
            findings.append(
                SlopFinding(
                    rule="WEAK_ASSERT_ONLY",
                    severity="medium",
                    file_path=rel_path,
                    line_no=node.lineno,
                    symbol=node.name,
                    message=f"Test `{node.name}` only checks existence or type (`is not None` / `isinstance`) without verifying values.",
                )
            )

    return findings


def _call_tail_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _check_tautology_expr(expr: ast.expr) -> str | None:
    if isinstance(expr, ast.Constant) and bool(expr.value) is True:
        return f"assert {ast.unparse(expr)}"
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        op = expr.ops[0]
        left_s = ast.unparse(expr.left)
        right_s = ast.unparse(expr.comparators[0])
        if isinstance(op, (ast.Eq, ast.Is, ast.LtE, ast.GtE)) and left_s == right_s:
            return f"assert {ast.unparse(expr)}"
        if isinstance(expr.left, ast.Constant) and isinstance(expr.comparators[0], ast.Constant):
            if isinstance(op, ast.Eq) and expr.left.value == expr.comparators[0].value:
                return f"assert {ast.unparse(expr)}"
    return None


def _check_unittest_tautology(method: str, args: list[ast.expr]) -> str | None:
    if method == "assertTrue" and len(args) >= 1:
        if isinstance(args[0], ast.Constant) and bool(args[0].value) is True:
            return f"{method}({ast.unparse(args[0])})"
    if method == "assertFalse" and len(args) >= 1:
        if isinstance(args[0], ast.Constant) and bool(args[0].value) is False:
            return f"{method}({ast.unparse(args[0])})"
    if method in {"assertEqual", "assertIs"} and len(args) >= 2:
        a, b = ast.unparse(args[0]), ast.unparse(args[1])
        if a == b:
            return f"{method}({a}, {b})"
    return None


def _is_weak_assert_expr(expr: ast.expr) -> bool:
    # `assert x is not None`
    if isinstance(expr, ast.Compare) and len(expr.ops) == 1 and len(expr.comparators) == 1:
        if (
            isinstance(expr.ops[0], ast.IsNot)
            and isinstance(expr.comparators[0], ast.Constant)
            and expr.comparators[0].value is None
        ):
            return True
        # `assert len(x) >= 0`
        if (
            isinstance(expr.ops[0], ast.GtE)
            and isinstance(expr.comparators[0], ast.Constant)
            and expr.comparators[0].value == 0
            and isinstance(expr.left, ast.Call)
            and _call_tail_name(expr.left.func) == "len"
        ):
            return True
    # `assert isinstance(x, ...)`
    if isinstance(expr, ast.Call) and _call_tail_name(expr.func) == "isinstance":
        return True
    # Bare `assert x` on a simple variable name (no comparison or call)
    if isinstance(expr, ast.Name):
        return True
    return False


GENERIC_PATTERNS = [
    (
        "TAUTOLOGY",
        "high",
        re.compile(r"\b(?:expect\s*\(\s*true\s*\)\s*\.toBe\s*\(\s*true\s*\)|assert!\s*\(\s*true\s*\)|assert_eq!\s*\(\s*(\w+)\s*,\s*\1\s*\))"),
        "Tautological assertion always passes.",
    ),
    (
        "SKIPPED_TEST",
        "medium",
        re.compile(r"(?:\b(?:it|test|describe)\.skip\s*\(|#\[\s*ignore\b|t\.Skip\s*\()"),
        "Test is marked skipped or ignored.",
    ),
    (
        "SWALLOWED_EXCEPTION",
        "high",
        re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}"),
        "Empty catch block silently swallows test errors.",
    ),
]


def _scan_generic_test_file(rel_path: str, added_lines, impl_symbols: set[str]) -> list[SlopFinding]:
    findings: list[SlopFinding] = []
    for cl in added_lines:
        txt = cl.text
        for rule, sev, pat, msg in GENERIC_PATTERNS:
            if pat.search(txt):
                findings.append(
                    SlopFinding(
                        rule=rule,
                        severity=sev,
                        file_path=rel_path,
                        line_no=cl.line_no,
                        symbol=rel_path,
                        message=msg,
                    )
                )
        if re.search(r"\b(?:jest\.mock|vi\.mock|sinon\.stub|spyOn)\b", txt):
            for sym in sorted(impl_symbols):
                if re.search(rf"\b{re.escape(sym)}\b", txt):
                    findings.append(
                        SlopFinding(
                            rule="MOCKED_SUT",
                            severity="high",
                            file_path=rel_path,
                            line_no=cl.line_no,
                            symbol=sym,
                            message=f"Test mocks `{sym}`, which was modified in this diff.",
                        )
                    )
                    break
    return findings
