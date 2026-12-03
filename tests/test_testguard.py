"""Unit and end to end integration tests for testguard."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from testguard.diff_parser import is_test_file, parse_unified_diff
from testguard.engine import AuditConfig, run_audit
from testguard.slop_linter import scan_test_slop
from testguard.worktree import git_output, snapshot_diff


def _init_repo(root: Path) -> None:
    git_output(root, ["init", "-q"])
    git_output(root, ["config", "user.email", "test@testguard.dev"])
    git_output(root, ["config", "user.name", "testguard-test"])


class TestDiffParser(unittest.TestCase):
    def test_classifies_test_and_impl_files(self):
        self.assertTrue(is_test_file("tests/test_auth.py"))
        self.assertTrue(is_test_file("src/utils/foo.test.ts"))
        self.assertTrue(is_test_file("pkg/server_test.go"))
        self.assertFalse(is_test_file("src/auth.py"))
        self.assertFalse(is_test_file("README.md"))


class TestEndToEndAudit(unittest.TestCase):
    def test_catches_vacuous_pass_and_static_slop(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_repo(root)

            (root / "calc.py").write_text(
                "def clamp(x, hi):\n    return x\n", encoding="utf-8"
            )
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import clamp\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_base(self):\n"
                "        self.assertEqual(clamp(1, 5), 1)\n",
                encoding="utf-8",
            )
            git_output(root, ["add", "."])
            git_output(root, ["commit", "-q", "-m", "init"])

            # Agent edits clamp() AND adds fake tests that pass even without the edit!
            (root / "calc.py").write_text(
                "def clamp(x, hi):\n    if x > hi:\n        return hi\n    return x\n",
                encoding="utf-8",
            )
            (root / "test_calc.py").write_text(
                "import unittest\nfrom unittest.mock import patch\nfrom calc import clamp\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_base(self):\n"
                "        self.assertEqual(clamp(1, 5), 1)\n\n"
                "    def test_fake_mock(self):\n"
                "        with patch('calc.clamp', return_value=5):\n"
                "            self.assertTrue(True)\n\n"
                "    def test_empty(self):\n"
                "        clamp(2, 5)\n\n"
                "    def test_weak(self):\n"
                "        self.assertIsNotNone(clamp(2, 5))\n\n"
                "    def test_swallow(self):\n"
                "        try:\n"
                "            clamp(10, 5)\n"
                "        except Exception:\n"
                "            pass\n"
                "        self.assertEqual(1, 1)\n",
                encoding="utf-8",
            )

            snap = snapshot_diff(root, include_untracked=True, disable_auto_symlinks=True)
            cfg = AuditConfig(
                test_cmd=f"{sys.executable} -m unittest test_calc.py -q",
                jobs=2,
                max_mutants=10,
                min_score=70,
            )
            report = run_audit(snap, cfg)

            self.assertTrue(report.baseline_passed)
            self.assertEqual(report.f2p_status, "vacuous_pass")
            self.assertEqual(report.verdict, "fail")
            self.assertGreater(report.survived_count, 0)

            rules = {f.rule for f in report.slop_findings}
            self.assertIn("MOCKED_SUT", rules)
            self.assertIn("TAUTOLOGY", rules)
            self.assertIn("EMPTY_TEST", rules)
            self.assertIn("WEAK_ASSERT_ONLY", rules)
            self.assertIn("SWALLOWED_EXCEPTION", rules)

            # Zero leaked git worktrees
            wt_list = git_output(root, ["worktree", "list"]).strip().splitlines()
            self.assertEqual(len(wt_list), 1)

    def test_passes_strong_tests_that_kill_all_mutants(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_repo(root)

            (root / "calc.py").write_text(
                "def discount(price, threshold):\n    return price\n", encoding="utf-8"
            )
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import discount\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_base(self):\n"
                "        self.assertEqual(discount(20, 100), 20)\n",
                encoding="utf-8",
            )
            git_output(root, ["add", "."])
            git_output(root, ["commit", "-q", "-m", "init"])

            (root / "calc.py").write_text(
                "def discount(price, threshold):\n    if price >= threshold:\n        return price - 10\n    return price\n",
                encoding="utf-8",
            )
            (root / "test_calc.py").write_text(
                "import unittest\nfrom calc import discount\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_base(self):\n"
                "        self.assertEqual(discount(20, 100), 20)\n\n"
                "    def test_discount_above_and_boundary(self):\n"
                "        self.assertEqual(discount(150, 100), 140)\n"
                "        self.assertEqual(discount(100, 100), 90)\n"
                "        self.assertEqual(discount(99, 100), 99)\n",
                encoding="utf-8",
            )

            snap = snapshot_diff(root, include_untracked=True, disable_auto_symlinks=True)
            cfg = AuditConfig(
                test_cmd=f"{sys.executable} -m unittest test_calc.py -q",
                jobs=2,
                max_mutants=10,
                min_score=70,
            )
            report = run_audit(snap, cfg)

            self.assertTrue(report.baseline_passed)
            self.assertEqual(report.f2p_status, "verified")
            self.assertEqual(len(report.slop_findings), 0)
            self.assertEqual(report.survived_count, 0)
            self.assertEqual(report.score, 100)
            self.assertEqual(report.verdict, "pass")

    def test_mcp_stdio_server_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _init_repo(root)
            (root / "app.py").write_text("def double(x):\n    return x\n", encoding="utf-8")
            (root / "test_app.py").write_text(
                "import unittest\nfrom app import double\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_zero(self):\n"
                "        self.assertEqual(double(0), 0)\n",
                encoding="utf-8",
            )
            git_output(root, ["add", "."])
            git_output(root, ["commit", "-q", "-m", "init"])

            (root / "app.py").write_text("def double(x):\n    return x * 2\n", encoding="utf-8")
            (root / "test_app.py").write_text(
                "import unittest\nfrom app import double\n\n"
                "class T(unittest.TestCase):\n"
                "    def test_zero(self):\n"
                "        self.assertEqual(double(0), 0)\n\n"
                "    def test_slop(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )

            reqs = "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "scan_test_slop", "arguments": {"repo": str(root)}},
                        }
                    ),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 4,
                            "method": "tools/call",
                            "params": {
                                "name": "audit_tests",
                                "arguments": {
                                    "repo": str(root),
                                    "test_cmd": f"{sys.executable} -m unittest test_app.py -q",
                                    "jobs": 2,
                                },
                            },
                        }
                    ),
                ]
            ) + "\n"

            env = __import__("os").environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
            proc = subprocess.run(
                [sys.executable, "-m", "testguard.cli", "mcp"],
                input=reqs,
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            resps = [json.loads(ln) for ln in proc.stdout.strip().splitlines()]
            self.assertEqual(len(resps), 4)
            self.assertEqual(resps[0]["result"]["serverInfo"]["name"], "testguard")
            self.assertEqual(len(resps[1]["result"]["tools"]), 2)
            slop_data = json.loads(resps[2]["result"]["content"][0]["text"])
            self.assertEqual(slop_data["finding_count"], 1)
            audit_data = json.loads(resps[3]["result"]["content"][0]["text"])
            self.assertEqual(audit_data["f2p"]["status"], "vacuous_pass")
            self.assertEqual(audit_data["verdict"], "fail")


if __name__ == "__main__":
    unittest.main()
