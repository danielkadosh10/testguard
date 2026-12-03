"""Unified git diff parser and test vs. implementation file classifier."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath


HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$"
)

CODE_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".rs", ".go", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".hpp",
    ".rb", ".php", ".cs", ".swift", ".scala",
}

TEST_DIR_NAMES = {"test", "tests", "__tests__", "spec", "specs"}


@dataclass
class ChangedLine:
    file_path: str
    line_no: int  # 1-based line number in the modified (new) file
    text: str     # line content without leading '+'


@dataclass
class FileChange:
    old_path: str
    new_path: str
    raw_patch: str
    is_new: bool = False
    is_deleted: bool = False
    is_binary: bool = False
    added_lines: list[ChangedLine] = field(default_factory=list)

    @property
    def path(self) -> str:
        return self.old_path if self.is_deleted else self.new_path

    @property
    def is_test(self) -> bool:
        return is_test_file(self.path)

    @property
    def is_code(self) -> bool:
        ext = PurePosixPath(self.path).suffix.lower()
        return ext in CODE_EXTENSIONS


@dataclass
class ParsedDiff:
    files: list[FileChange] = field(default_factory=list)

    @property
    def impl_files(self) -> list[FileChange]:
        return [f for f in self.files if not f.is_test and not f.is_binary]

    @property
    def impl_code_files(self) -> list[FileChange]:
        return [f for f in self.files if not f.is_test and f.is_code and not f.is_binary]

    @property
    def test_files(self) -> list[FileChange]:
        return [f for f in self.files if f.is_test and not f.is_binary]

    def patch_for_files(self, predicate) -> str:
        chunks = [f.raw_patch for f in self.files if predicate(f)]
        if not chunks:
            return ""
        joined = "\n".join(c.rstrip("\n") for c in chunks if c.strip())
        return joined + "\n" if joined else ""

    def full_patch(self) -> str:
        return self.patch_for_files(lambda _: True)

    def test_only_patch(self) -> str:
        return self.patch_for_files(lambda f: f.is_test)


def is_test_file(path: str) -> bool:
    """Classify whether a repo relative path is a test file across common languages."""
    p = PurePosixPath(path)
    parts_lower = [part.lower() for part in p.parts[:-1]]
    name = p.name.lower()
    stem = p.stem.lower()

    if any(part in TEST_DIR_NAMES for part in parts_lower):
        # Ignore helper fixtures only if clearly non-code (e.g., .json/.txt)
        if p.suffix.lower() in CODE_EXTENSIONS:
            return True

    if (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("_test.go")
        or name.endswith("_test.rs")
        or name.endswith("_spec.rb")
        or ".test." in name
        or ".spec." in name
        or stem.endswith("test")
        or stem.endswith("tests")
    ):
        return p.suffix.lower() in CODE_EXTENSIONS

    return False


def _strip_prefix(raw: str, prefix: str) -> str:
    cleaned = raw.split("\t", 1)[0].strip()
    if cleaned.startswith('"') and cleaned.endswith('"'):
        cleaned = cleaned[1:-1]
    if cleaned.startswith(prefix):
        return cleaned[len(prefix):]
    return cleaned


def parse_unified_diff(raw_diff: str) -> ParsedDiff:
    """Parse unified git diff text into per file records and added line indices."""
    lines = raw_diff.splitlines()
    files: list[FileChange] = []

    i = 0
    while i < len(lines):
        if not lines[i].startswith("diff --git "):
            i += 1
            continue

        start_idx = i
        header = lines[i]
        rest = header[len("diff --git "):]
        if " b/" in rest:
            left, right = rest.split(" b/", 1)
            old_path = _strip_prefix(left, "a/")
            new_path = _strip_prefix(right, "b/")
        else:
            toks = rest.split()
            old_path = _strip_prefix(toks[0], "a/") if toks else ""
            new_path = _strip_prefix(toks[1], "b/") if len(toks) > 1 else old_path

        is_new = False
        is_deleted = False
        is_binary = False
        added: list[ChangedLine] = []

        i += 1
        cur_new_line = 0
        in_hunk = False

        while i < len(lines) and not lines[i].startswith("diff --git "):
            ln = lines[i]
            if not in_hunk:
                if ln.startswith("new file mode "):
                    is_new = True
                elif ln.startswith("deleted file mode "):
                    is_deleted = True
                elif ln.startswith("Binary files ") or ln.startswith("GIT binary patch"):
                    is_binary = True
                elif ln.startswith("--- "):
                    p = _strip_prefix(ln[4:], "a/")
                    if p == "/dev/null":
                        is_new = True
                    else:
                        old_path = p
                elif ln.startswith("+++ "):
                    p = _strip_prefix(ln[4:], "b/")
                    if p == "/dev/null":
                        is_deleted = True
                    else:
                        new_path = p
                elif ln.startswith("@@ "):
                    m = HUNK_HEADER_RE.match(ln)
                    if m:
                        cur_new_line = int(m.group(3))
                        in_hunk = True
            else:
                if ln.startswith("@@ "):
                    m = HUNK_HEADER_RE.match(ln)
                    if m:
                        cur_new_line = int(m.group(3))
                elif ln.startswith("+") and not ln.startswith("+++"):
                    target_path = old_path if is_deleted else new_path
                    added.append(
                        ChangedLine(
                            file_path=target_path,
                            line_no=cur_new_line,
                            text=ln[1:],
                        )
                    )
                    cur_new_line += 1
                elif ln.startswith("-") and not ln.startswith("---"):
                    pass
                elif ln.startswith("\\"):
                    pass
                else:
                    cur_new_line += 1
            i += 1

        raw_patch = "\n".join(lines[start_idx:i]) + "\n"
        files.append(
            FileChange(
                old_path=old_path,
                new_path=new_path,
                raw_patch=raw_patch,
                is_new=is_new,
                is_deleted=is_deleted,
                is_binary=is_binary,
                added_lines=added,
            )
        )

    return ParsedDiff(files=files)
