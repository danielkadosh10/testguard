"""Self contained realistic demo simulating an AI coding agent PR with green test slop."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from .engine import AuditConfig, run_audit
from .output import Style, print_terminal_report
from .worktree import git_output, snapshot_diff


def run_demo(jobs: int = 4, style: Style | None = None) -> int:
    style = style or Style.detect()
    with tempfile.TemporaryDirectory(prefix="testguard-demo-") as td:
        root = Path(td)
        _init_base_repo(root)
        _apply_ai_pr_with_test_slop(root)

        snap = snapshot_diff(root, include_untracked=True, disable_auto_symlinks=True)

        print(
            f"{style.cyan_bold('testguard demo')} "
            + style.dim("(simulating an AI coding agent PR whose 5 unit tests all pass green)"),
            file=sys.stderr,
        )
        print(
            f"  {style.bold('Command:')} {style.cyan('python3 -m unittest discover -s tests -q')}  |  workers: {jobs}",
            file=sys.stderr,
        )
        print(file=sys.stderr)

        cfg = AuditConfig(
            test_cmd=f"{sys.executable} -m unittest discover -s tests -q",
            jobs=jobs,
            max_mutants=10,
            min_score=70,
        )

        def _prog(msg: str) -> None:
            if msg.startswith("  SURVIVED"):
                print(style.red(msg), file=sys.stderr)
            elif msg.startswith("  KILLED"):
                print(style.green(msg), file=sys.stderr)
            else:
                print(style.dim(msg), file=sys.stderr)

        report = run_audit(snap, cfg, on_progress=_prog)
        print_terminal_report(report, style)
        return 0


def _init_base_repo(root: Path) -> None:
    git_output(root, ["init", "-q"])
    git_output(root, ["config", "user.email", "demo@testguard.dev"])
    git_output(root, ["config", "user.name", "testguard-demo"])

    (root / "app").mkdir()
    (root / "tests").mkdir()
    (root / "app" / "__init__.py").write_text("", encoding="utf-8")
    (root / "app" / "limiter.py").write_text(
        '''"""Simple token bucket rate limiter."""


class RateLimiter:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.counts: dict[str, int] = {}

    def reset(self, key: str) -> None:
        self.counts.pop(key, None)
''',
        encoding="utf-8",
    )
    (root / "tests" / "test_limiter.py").write_text(
        '''import unittest
from app.limiter import RateLimiter


class TestLimiterBase(unittest.TestCase):
    def test_reset_clears_key(self):
        rl = RateLimiter(limit=5)
        rl.counts["u1"] = 3
        rl.reset("u1")
        self.assertNotIn("u1", rl.counts)
''',
        encoding="utf-8",
    )
    git_output(root, ["add", "."])
    git_output(root, ["commit", "-q", "-m", "initial limiter"])


def _apply_ai_pr_with_test_slop(root: Path) -> None:
    # Coding agent adds allow_request() and remaining() to app/limiter.py
    (root / "app" / "limiter.py").write_text(
        '''"""Simple token bucket rate limiter."""


class RateLimiter:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.counts: dict[str, int] = {}

    def allow_request(self, key: str, cost: int = 1) -> bool:
        used = self.counts.get(key, 0)
        if used + cost > self.limit:
            return False
        self.counts[key] = used + cost
        return True

    def remaining(self, key: str) -> int:
        left = self.limit - self.counts.get(key, 0)
        if left < 0:
            return 0
        return left

    def reset(self, key: str) -> None:
        self.counts.pop(key, None)
''',
        encoding="utf-8",
    )

    # Coding agent writes 4 shiny new tests that ALL pass green...
    # but 3 of them are classic AI test slop!
    (root / "tests" / "test_limiter.py").write_text(
        '''import unittest
from unittest.mock import patch
from app.limiter import RateLimiter


class TestLimiterBase(unittest.TestCase):
    def test_reset_clears_key(self):
        rl = RateLimiter(limit=5)
        rl.counts["u1"] = 3
        rl.reset("u1")
        self.assertNotIn("u1", rl.counts)

    def test_allow_request_basic(self):
        # Slop 1: mocks the very method under test!
        rl = RateLimiter(limit=2)
        with patch.object(rl, "allow_request", return_value=True):
            self.assertTrue(rl.allow_request("u1"))

    def test_remaining_returns_value(self):
        # Slop 2: weak existence check only, never checks actual value!
        rl = RateLimiter(limit=5)
        res = rl.remaining("u1")
        self.assertIsNotNone(res)

    def test_allow_request_handles_burst(self):
        # Slop 3: tautology + swallowed exception!
        rl = RateLimiter(limit=1)
        try:
            rl.allow_request("u2", cost=2)
        except Exception:
            pass
        self.assertTrue(True)

    def test_allow_first_request_succeeds(self):
        # Real test, but only checks happy path (misses boundary `>` vs `>=` and `remaining`)
        rl = RateLimiter(limit=3)
        self.assertTrue(rl.allow_request("u3"))
''',
        encoding="utf-8",
    )
