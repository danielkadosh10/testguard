"""Diff scoped targeted code mutator (Python AST validated + multi language line mutators)."""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .diff_parser import ChangedLine, ParsedDiff


@dataclass
class Mutant:
    id: int
    file_path: str
    line_no: int
    operator: str
    original_line: str
    mutated_line: str


# Ordered pairs of (operator_name, regex_pattern, replacement)
# Applied strictly on non-comment, non-import executable lines.
LINE_MUTATION_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("flip_gte_gt", re.compile(r">="), ">"),
    ("flip_lte_lt", re.compile(r"<="), "<"),
    ("flip_gt_gte", re.compile(r"(?<![=>-])>(?![=>])"), ">="),
    ("flip_lt_lte", re.compile(r"(?<![<=])<(?![<=])"), "<="),
    ("flip_eq_ne", re.compile(r"(?<![=!<>])==(?!=)"), "!="),
    ("flip_ne_eq", re.compile(r"!=(?!=)"), "=="),
    ("flip_strict_eq", re.compile(r"==="), "!=="),
    ("flip_strict_ne", re.compile(r"!=="), "==="),
    ("flip_and_or", re.compile(r"\band\b"), "or"),
    ("flip_or_and", re.compile(r"\bor\b"), "and"),
    ("flip_amp_pipe", re.compile(r"&&"), "||"),
    ("flip_pipe_amp", re.compile(r"\|\|"), "&&"),
    ("flip_true_false_py", re.compile(r"\bTrue\b"), "False"),
    ("flip_false_true_py", re.compile(r"\bFalse\b"), "True"),
    ("flip_true_false", re.compile(r"\btrue\b"), "false"),
    ("flip_false_true", re.compile(r"\bfalse\b"), "true"),
    ("flip_plus_minus", re.compile(r"(?<=\s)\+(?=\s)"), "-"),
    ("flip_minus_plus", re.compile(r"(?<=\s)-(?=\s)"), "+"),
    ("flip_mul_div", re.compile(r"(?<=\s)\*(?=\s)"), "/"),
]

SKIP_LINE_RE = re.compile(
    r"^\s*(?:$|#|//|/\*|\*|\"\"\"|'''|import\b|from\b|def\b|async\s+def\b|class\b|@|pub\s+fn\b|fn\b|func\b|package\b|use\b)"
)

PY_RETURN_RE = re.compile(r"^(\s*)return\s+(.+)$")
PY_IF_RE = re.compile(r"^(\s*)if\s+(.+):(\s*(?:#.*)?)$")


def generate_diff_mutants(
    repo_root: Path,
    parsed: ParsedDiff,
    max_mutants: int = 24,
) -> list[Mutant]:
    """Generate targeted, syntax valid mutants strictly on added/modified impl lines."""
    candidates_by_file: list[list[Mutant]] = []

    for fc in parsed.impl_code_files:
        if fc.is_deleted or not fc.added_lines:
            continue
        full_path = repo_root / fc.path
        if not full_path.is_file():
            continue

        file_lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        is_python = PurePosixPath(fc.path).suffix.lower() == ".py"

        # Precompute docstring line ranges in Python so we never mutate inside docstrings
        docstring_lines = _python_docstring_lines(file_lines) if is_python else set()

        file_mutants: list[Mutant] = []
        seen_line_mutations: set[tuple[int, str]] = set()

        for cl in fc.added_lines:
            if cl.line_no < 1 or cl.line_no > len(file_lines):
                continue
            if cl.line_no in docstring_lines:
                continue
            orig_raw = file_lines[cl.line_no - 1]
            orig = orig_raw.rstrip("\r\n")
            if SKIP_LINE_RE.match(orig):
                continue

            proposals = _propose_line_mutations(orig, is_python)
            for op_name, mutated in proposals:
                if mutated == orig or (cl.line_no, mutated) in seen_line_mutations:
                    continue
                if is_python and not _python_syntax_ok(file_lines, cl.line_no - 1, mutated):
                    continue
                seen_line_mutations.add((cl.line_no, mutated))
                file_mutants.append(
                    Mutant(
                        id=0,
                        file_path=fc.path,
                        line_no=cl.line_no,
                        operator=op_name,
                        original_line=orig,
                        mutated_line=mutated,
                    )
                )

        if file_mutants:
            candidates_by_file.append(file_mutants)

    # Round-robin across files so every modified file gets represented within max_mutants
    selected: list[Mutant] = []
    idx = 0
    while len(selected) < max_mutants and candidates_by_file:
        progressed = False
        for bucket in candidates_by_file:
            if idx < len(bucket) and len(selected) < max_mutants:
                m = bucket[idx]
                m.id = len(selected) + 1
                selected.append(m)
                progressed = True
        if not progressed:
            break
        idx += 1

    return selected


def _propose_line_mutations(orig: str, is_python: bool) -> list[tuple[str, str]]:
    """Generate clean, surgical mutations for a single executable line."""
    # Split off trailing comment so we don't mutate comments
    code_part, comment_part = _split_trailing_comment(orig, is_python)
    if not code_part.strip():
        return []

    proposals: list[tuple[str, str]] = []

    # 1. Operator & boolean flips
    for op_name, pat, repl in LINE_MUTATION_RULES:
        if is_python and op_name in {"flip_strict_eq", "flip_strict_ne", "flip_amp_pipe", "flip_pipe_amp", "flip_true_false", "flip_false_true"}:
            continue
        if not is_python and op_name in {"flip_and_or", "flip_or_and", "flip_true_false_py", "flip_false_true_py"}:
            continue
        m = pat.search(code_part)
        if m:
            mutated_code = code_part[:m.start()] + repl + code_part[m.end():]
            proposals.append((op_name, mutated_code + comment_part))

    # 2. Python return sabotage (`return expr` -> `return None`)
    if is_python:
        rm = PY_RETURN_RE.match(code_part)
        if rm:
            indent, expr = rm.group(1), rm.group(2).strip()
            if expr not in {"None", "False", "True", "0"}:
                proposals.append(("sabotage_return_none", f"{indent}return None{comment_part}"))

        # 3. Python guard/if inversion (`if cond:` -> `if not (cond):`)
        im = PY_IF_RE.match(code_part)
        if im and not proposals:
            indent, cond = im.group(1), im.group(2).strip()
            proposals.append(("negate_if_guard", f"{indent}if not ({cond}):{comment_part}"))

    # 4. Numeric boundary perturbation (only if no relational/boolean mutation already found on this line)
    if not proposals:
        num_m = re.search(r"(?<![A-Za-z0-9_.])(\d+)(?![A-Za-z0-9_.])", code_part)
        if num_m:
            val = int(num_m.group(1))
            new_val = 1 if val == 0 else val + 1
            mutated_code = code_part[:num_m.start()] + str(new_val) + code_part[num_m.end():]
            proposals.append(("perturb_constant", mutated_code + comment_part))

    # Keep at most 2 distinct mutations per line to avoid redundancy
    return proposals[:2]


def _split_trailing_comment(line: str, is_python: bool) -> tuple[str, str]:
    marker = "#" if is_python else "//"
    in_single = False
    in_double = False
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line):
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and line.startswith(marker, i):
            return line[:i], line[i:]
        i += 1
    return line, ""


def _python_syntax_ok(file_lines: list[str], idx: int, mutated_line: str) -> bool:
    eol = "\n" if file_lines[idx].endswith("\n") else ""
    candidate = "".join(file_lines[:idx] + [mutated_line + eol] + file_lines[idx + 1:])
    try:
        ast.parse(candidate)
        return True
    except SyntaxError:
        return False


def _python_docstring_lines(file_lines: list[str]) -> set[int]:
    lines_set: set[int] = set()
    try:
        tree = ast.parse("".join(file_lines))
    except SyntaxError:
        return lines_set
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                val = node.body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    end_ln = getattr(node.body[0], "end_lineno", node.body[0].lineno) or node.body[0].lineno
                    lines_set.update(range(node.body[0].lineno, end_ln + 1))
    return lines_set
