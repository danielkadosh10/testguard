"""Terminal, JSON, and GitHub PR Markdown output formatters for testguard."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict

from .engine import AuditReport


class Style:
    def __init__(self, color: bool) -> None:
        self.color = color

    @classmethod
    def detect(cls, no_color: bool = False) -> "Style":
        env_off = "NO_COLOR" in os.environ
        tty = sys.stdout.isatty() or sys.stderr.isatty()
        return cls(color=(not no_color and not env_off and tty))

    def _w(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def bold(self, s: str) -> str: return self._w("1", s)
    def dim(self, s: str) -> str: return self._w("2", s)
    def red(self, s: str) -> str: return self._w("31", s)
    def green(self, s: str) -> str: return self._w("32", s)
    def yellow(self, s: str) -> str: return self._w("33", s)
    def cyan(self, s: str) -> str: return self._w("36", s)
    def red_bold(self, s: str) -> str: return self._w("1;31", s)
    def green_bold(self, s: str) -> str: return self._w("1;32", s)
    def yellow_bold(self, s: str) -> str: return self._w("1;33", s)
    def cyan_bold(self, s: str) -> str: return self._w("1;36", s)


def report_to_dict(report: AuditReport) -> dict:
    return {
        "verdict": report.verdict,
        "score": report.score,
        "baseline_passed": report.baseline_passed,
        "baseline_duration_ms": report.baseline_duration_ms,
        "impl_file_count": report.impl_file_count,
        "test_file_count": report.test_file_count,
        "f2p": {
            "status": report.f2p_status,
            "duration_ms": report.f2p_duration_ms,
            "detail": report.f2p_detail,
        },
        "mutations": {
            "total": report.total_mutants,
            "killed": report.killed_count,
            "survived": report.survived_count,
            "kill_rate_pct": round(report.mutation_rate, 1) if report.mutation_rate is not None else None,
            "surviving": [
                {
                    "id": o.mutant.id,
                    "file": o.mutant.file_path,
                    "line": o.mutant.line_no,
                    "operator": o.mutant.operator,
                    "original": o.mutant.original_line.strip(),
                    "mutated": o.mutant.mutated_line.strip(),
                }
                for o in report.mutant_outcomes
                if o.status == "survived"
            ],
        },
        "slop_findings": [asdict(f) for f in report.slop_findings],
        "elapsed_ms": report.elapsed_ms,
    }


def format_json_report(report: AuditReport) -> str:
    return json.dumps(report_to_dict(report), indent=2)


def print_terminal_report(report: AuditReport, style: Style) -> None:
    print()
    bar = "=" * 62
    print(style.bold(bar))

    if not report.baseline_passed:
        print("  " + style.red_bold("BASELINE FAILED: tests did not pass on the full diff"))
        print(style.bold(bar))
        if report.baseline_output_tail:
            print()
            print(report.baseline_output_tail)
        return

    verdict_badge = {
        "pass": style.green_bold("PASS"),
        "warn": style.yellow_bold("WARN"),
        "fail": style.red_bold("FAIL"),
    }[report.verdict]

    score_str = (
        style.green_bold(f"{report.score}/100")
        if report.score >= 80
        else style.yellow_bold(f"{report.score}/100")
        if report.score >= 60
        else style.red_bold(f"{report.score}/100")
    )

    print(f"  TEST INTEGRITY: {verdict_badge}   score: {score_str}   ({report.elapsed_ms / 1000:.2f}s)")
    print(
        "  "
        + style.dim(
            f"impl files: {report.impl_file_count}  |  test files: {report.test_file_count}  |  "
            f"mutants killed: {report.killed_count}/{report.total_mutants}  |  slop flags: {len(report.slop_findings)}"
        )
    )
    print(style.bold(bar))

    # 1. F2P Check
    print()
    if report.f2p_status == "verified":
        print(f"  {style.green_bold('PASS')}  F2P check: {report.f2p_detail}")
    elif report.f2p_status == "vacuous_pass":
        print(f"  {style.red_bold('FAIL')}  F2P check: {report.f2p_detail}")
    else:
        print(f"  {style.dim('SKIP')}  F2P check: {report.f2p_detail}")

    # 2. Surviving Mutants
    survivors = [o for o in report.mutant_outcomes if o.status == "survived"]
    if report.total_mutants > 0:
        rate = report.mutation_rate or 0.0
        mut_label = (
            style.green_bold("PASS")
            if not survivors
            else style.red_bold("FAIL")
            if rate < 70.0
            else style.yellow_bold("WARN")
        )
        print(
            f"  {mut_label}  Diff mutations: {report.killed_count}/{report.total_mutants} killed ({rate:.0f}%)"
        )
        if survivors:
            shown = survivors[:4]
            print()
            print("  " + style.red_bold(f"Surviving mutants ({len(survivors)} untested behavior changes):"))
            for o in shown:
                m = o.mutant
                print(
                    f"    {style.cyan(f'{m.file_path}:L{m.line_no}')}  {style.dim(f'[{m.operator}]')}"
                )
                print(f"      {style.red('- ' + m.original_line.strip())}")
                print(f"      {style.green('+ ' + m.mutated_line.strip())}")
            if len(survivors) > len(shown):
                print(
                    "    "
                    + style.dim(f"... and {len(survivors) - len(shown)} more (use --json or --markdown for full list)")
                )

    # 3. Static AI Test Slop Findings
    if report.slop_findings:
        print()
        print("  " + style.yellow_bold(f"Static test slop flags ({len(report.slop_findings)}):"))
        for f in report.slop_findings:
            sev = style.red_bold("HIGH") if f.severity == "high" else style.yellow_bold("MED ")
            print(
                f"    {sev}  {style.cyan(f'{f.file_path}:L{f.line_no}')}  {style.bold(f.rule)}: {f.message}"
            )
    else:
        print(f"  {style.green_bold('PASS')}  Static slop scan: 0 flags")

    print()


def format_markdown_report(report: AuditReport) -> str:
    """Format a compact GitHub PR comment summary table."""
    icon = {"pass": "PASS", "warn": "WARN", "fail": "FAIL"}[report.verdict]
    lines = [
        f"## testguard: {icon} (score {report.score}/100)",
        "",
        "| Check | Result |",
        "|---|---|",
        f"| Baseline tests | {'PASS' if report.baseline_passed else 'FAIL'} ({report.baseline_duration_ms}ms) |",
        f"| F2P check (tests fail without impl diff) | `{report.f2p_status}` ({report.f2p_detail}) |",
    ]
    if report.total_mutants > 0:
        rate = report.mutation_rate or 0.0
        lines.append(
            f"| Diff mutation score | **{report.killed_count}/{report.total_mutants} killed ({rate:.0f}%)** |"
        )
    else:
        lines.append("| Diff mutation score | N/A (no mutable impl lines) |")
    lines.append(f"| Static test slop flags | **{len(report.slop_findings)}** |")

    survivors = [o for o in report.mutant_outcomes if o.status == "survived"]
    if survivors:
        lines.extend(["", "### Surviving Mutants (Untested Diff Behavior)", ""])
        for o in survivors:
            m = o.mutant
            lines.append(f"- `{m.file_path}:L{m.line_no}` (`{m.operator}`)")
            lines.append("  ```diff")
            lines.append(f"  - {m.original_line.strip()}")
            lines.append(f"  + {m.mutated_line.strip()}")
            lines.append("  ```")

    if report.slop_findings:
        lines.extend(["", "### Static Test Slop Flags", ""])
        for f in report.slop_findings:
            lines.append(
                f"- **[{f.severity.upper()}] `{f.rule}`** at `{f.file_path}:L{f.line_no}`: {f.message}"
            )

    return "\n".join(lines) + "\n"
