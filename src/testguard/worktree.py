"""Git diff snapshotting and parallel ephemeral git worktree pool."""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .mutator import Mutant


DEFAULT_SYMLINK_CANDIDATES = ("node_modules", ".venv", "venv", ".tox")


class GitError(RuntimeError):
    pass


@dataclass
class RepoSnapshot:
    repo_root: Path
    base_sha: str
    raw_diff: str
    symlink_dirs: list[str]


@dataclass
class CmdResult:
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    output_tail: str


def git_output(cwd: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def find_repo_root(start: Path) -> Path:
    return Path(git_output(start, ["rev-parse", "--show-toplevel"]).strip())


def resolve_rev(repo_root: Path, rev: str) -> str:
    return git_output(repo_root, ["rev-parse", "--verify", rev]).strip()


def _is_git_ignored(repo_root: Path, rel: str) -> bool:
    proc = subprocess.run(
        ["git", "check-ignore", "-q", rel],
        cwd=str(repo_root),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc.returncode == 0


def _collect_symlink_dirs(
    repo_root: Path,
    extra_symlinks: list[str],
    disable_auto: bool,
) -> list[str]:
    dirs: list[str] = []
    seen: set[str] = set()
    if not disable_auto:
        for cand in DEFAULT_SYMLINK_CANDIDATES:
            if (repo_root / cand).exists() and _is_git_ignored(repo_root, cand):
                dirs.append(cand)
                seen.add(cand)
    for extra in extra_symlinks:
        cleaned = extra.strip().rstrip("/")
        if cleaned and (repo_root / cleaned).exists() and cleaned not in seen:
            dirs.append(cleaned)
            seen.add(cleaned)
    return dirs


def _untracked_file_diff(repo_root: Path, rel: str) -> str:
    proc = subprocess.run(
        ["git", "diff", "--no-index", "--no-color", "--unified=3", "--", "/dev/null", rel],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    lines = proc.stdout.splitlines()
    out: list[str] = []
    for ln in lines:
        if ln.startswith("diff --git "):
            out.append(f"diff --git a/{rel} b/{rel}")
        else:
            out.append(ln)
    return "\n".join(out) + ("\n" if out else "")


def snapshot_diff(
    repo_root: Path,
    staged: bool = False,
    rev_range: str | None = None,
    include_untracked: bool = True,
    extra_symlinks: list[str] | None = None,
    disable_auto_symlinks: bool = False,
) -> RepoSnapshot:
    if rev_range:
        if "..." in rev_range:
            base_ref, head_ref = rev_range.split("...", 1)
            # Compute merge-base for triple-dot PR syntax
            base_ref = git_output(repo_root, ["merge-base", base_ref, head_ref]).strip()
        elif ".." in rev_range:
            base_ref, head_ref = rev_range.split("..", 1)
        else:
            raise GitError(f"invalid --range '{rev_range}': expected BASE..HEAD or BASE...HEAD")
        raw_diff = git_output(repo_root, ["diff", base_ref, head_ref, "--no-color", "--unified=3"])
    elif staged:
        base_ref = "HEAD"
        raw_diff = git_output(repo_root, ["diff", "--cached", "--no-color", "--unified=3"])
    else:
        base_ref = "HEAD"
        raw_diff = git_output(repo_root, ["diff", "HEAD", "--no-color", "--unified=3"])
        if include_untracked:
            untracked = git_output(repo_root, ["ls-files", "--others", "--exclude-standard"])
            for rel in untracked.splitlines():
                rel = rel.strip()
                if not rel:
                    continue
                extra = _untracked_file_diff(repo_root, rel)
                if raw_diff and not raw_diff.endswith("\n"):
                    raw_diff += "\n"
                raw_diff += extra

    base_sha = resolve_rev(repo_root, base_ref)
    symlinks = _collect_symlink_dirs(repo_root, extra_symlinks or [], disable_auto_symlinks)
    return RepoSnapshot(
        repo_root=repo_root,
        base_sha=base_sha,
        raw_diff=raw_diff,
        symlink_dirs=symlinks,
    )


def apply_patch(cwd: Path, patch: str) -> tuple[bool, str]:
    if not patch.strip():
        return True, ""
    proc = subprocess.run(
        ["git", "apply", "--whitespace=nowarn"],
        cwd=str(cwd),
        input=patch,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return False, proc.stderr.strip()
    return True, ""


def run_shell_command(cwd: Path, cmd: str, slot_idx: int, timeout_secs: int) -> CmdResult:
    start = time.monotonic()
    env = os.environ.copy()
    env["TESTGUARD_SLOT"] = str(slot_idx)

    is_windows = os.name == "nt"
    popen_args = ["cmd", "/C", cmd] if is_windows else ["sh", "-c", cmd]
    kwargs: dict = {
        "cwd": str(cwd),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
    }
    if not is_windows:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(popen_args, **kwargs)
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=max(1, timeout_secs))
    except subprocess.TimeoutExpired:
        timed_out = True
        if not is_windows:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
        else:
            proc.kill()
        out, _ = proc.communicate()

    elapsed_ms = int((time.monotonic() - start) * 1000)
    lines = (out or "").splitlines()
    tail = "\n".join(lines[-30:]).strip()
    return CmdResult(
        exit_code=None if timed_out else proc.returncode,
        timed_out=timed_out,
        duration_ms=elapsed_ms,
        output_tail=tail,
    )


class WorktreePool:
    """Thread safe pool of isolated git worktrees with guaranteed cleanup."""

    def __init__(self, snapshot: RepoSnapshot, size: int) -> None:
        self.snapshot = snapshot
        self.size = max(1, size)
        self._tmp = tempfile.TemporaryDirectory(prefix="testguard-wt-")
        self._slots: list[Path] = []
        self._queue: queue.Queue[tuple[int, Path]] = queue.Queue()

        try:
            for idx in range(self.size):
                wt = Path(self._tmp.name) / f"slot-{idx}"
                git_output(
                    snapshot.repo_root,
                    ["worktree", "add", "--detach", "--quiet", str(wt), snapshot.base_sha],
                )
                for rel in snapshot.symlink_dirs:
                    src = snapshot.repo_root / rel
                    dst = wt / rel
                    if not dst.exists() and not dst.is_symlink():
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        os.symlink(src, dst)
                self._slots.append(wt)
                self._queue.put((idx, wt))
        except Exception:
            self.close()
            raise

    def __enter__(self) -> "WorktreePool":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        for wt in self._slots:
            for rel in self.snapshot.symlink_dirs:
                link = wt / rel
                if link.is_symlink():
                    try:
                        link.unlink()
                    except OSError:
                        pass
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(wt)],
                cwd=str(self.snapshot.repo_root),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=str(self.snapshot.repo_root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._slots.clear()
        self._tmp.cleanup()

    def _reset(self, wt: Path) -> None:
        git_output(wt, ["reset", "--hard", "--quiet", self.snapshot.base_sha])
        clean_args = ["clean", "-fd", "-q"]
        for rel in self.snapshot.symlink_dirs:
            clean_args.append(f"-e/{rel}")
        git_output(wt, clean_args)

    def run_patch(self, patch: str, cmd: str, timeout_secs: int) -> tuple[bool, str, CmdResult | None]:
        idx, wt = self._queue.get()
        try:
            self._reset(wt)
            ok, err = apply_patch(wt, patch)
            if not ok:
                return False, err, None
            res = run_shell_command(wt, cmd, idx, timeout_secs)
            return True, "", res
        finally:
            self._queue.put((idx, wt))

    def prepare_and_inspect(self, patch: str, fn):
        """Apply patch in an isolated worktree and run an inspection callback on its Path."""
        idx, wt = self._queue.get()
        try:
            self._reset(wt)
            ok, err = apply_patch(wt, patch)
            if not ok:
                raise GitError(f"failed to apply patch for inspection: {err}")
            return fn(wt)
        finally:
            self._queue.put((idx, wt))

    def run_mutant(
        self,
        full_patch: str,
        mutant: Mutant,
        cmd: str,
        timeout_secs: int,
    ) -> tuple[bool, str, CmdResult | None]:
        idx, wt = self._queue.get()
        try:
            self._reset(wt)
            ok, err = apply_patch(wt, full_patch)
            if not ok:
                return False, err, None

            target = wt / mutant.file_path
            if not target.is_file():
                return False, f"file missing: {mutant.file_path}", None

            lines = target.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            line_idx = mutant.line_no - 1
            if line_idx < 0 or line_idx >= len(lines):
                return False, f"line {mutant.line_no} out of range", None

            eol = "\n" if lines[line_idx].endswith("\n") else ""
            lines[line_idx] = mutant.mutated_line + eol
            target.write_text("".join(lines), encoding="utf-8")

            res = run_shell_command(wt, cmd, idx, timeout_secs)
            return True, "", res
        finally:
            self._queue.put((idx, wt))
