"""Command line interface for testguard."""

from __future__ import annotations

import argparse
import os
import sys
from importlib import resources
from pathlib import Path

from . import __version__
from .demo import run_demo
from .diff_parser import parse_unified_diff
from .engine import AuditConfig, run_audit
from .mcp_server import serve_stdio
from .output import (
    Style,
    format_json_report,
    format_markdown_report,
    print_terminal_report,
)
from .slop_linter import scan_test_slop
from .worktree import GitError, find_repo_root, snapshot_diff


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="testguard",
        description="Catch AI test slop and reward hacking in PRs and coding agent diffs (F2P check + diff mutation + AST linting).",
    )
    parser.add_argument("--version", action="version", version=f"testguard {__version__}")

    sub = parser.add_subparsers(dest="subcommand")

    # `testguard demo`
    p_demo = sub.add_parser("demo", help="Run a self contained demo on a simulated AI coding agent PR")
    p_demo.add_argument("-j", "--jobs", type=int, default=4, help="Parallel git worktrees (default 4)")
    p_demo.add_argument("--no-color", action="store_true", help="Disable ANSI colors")

    # `testguard lint`
    p_lint = sub.add_parser("lint", help="Run fast static AI test slop scan without executing tests")
    _add_diff_flags(p_lint)
    p_lint.add_argument("--json", action="store_true", help="Emit JSON findings to stdout")
    p_lint.add_argument("--no-color", action="store_true", help="Disable ANSI colors")

    # `testguard mcp`
    sub.add_parser("mcp", help="Start stdio MCP server for Claude Code, OpenCode, and Codex")

    # `testguard install-skill`
    p_skill = sub.add_parser("install-skill", help="Install or print drop in SKILL.md for coding agents")
    p_skill.add_argument("--stdout", action="store_true", help="Print SKILL.md to stdout")
    p_skill.add_argument("--dir", type=Path, default=None, help="Target skill directory (defaults to ~/.claude/skills/testguard)")

    # `testguard audit` (also usable as default positional command: `testguard "pytest"`)
    p_audit = sub.add_parser("audit", help="Run full 3 stage test integrity audit")
    _add_audit_flags(p_audit)

    return parser


def _add_diff_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("-C", "--repo", type=Path, default=None, help="Path to git repository (defaults to cwd)")
    p.add_argument("--staged", action="store_true", help="Audit staged changes only")
    p.add_argument("--range", dest="rev_range", default=None, help="Commit range, e.g. main..HEAD or origin/main...HEAD")
    p.add_argument("--no-untracked", action="store_true", help="Ignore untracked files in working tree mode")


def _add_audit_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("test_cmd", help="Shell command to run your test suite (e.g. 'pytest tests/')")
    _add_diff_flags(p)
    p.add_argument("-j", "--jobs", type=int, default=min(os.cpu_count() or 2, 4), help="Parallel git worktrees")
    p.add_argument("-t", "--timeout", type=int, default=60, help="Per probe timeout in seconds (default 60)")
    p.add_argument("--max-mutants", type=int, default=24, help="Maximum targeted diff mutants (default 24)")
    p.add_argument("--min-score", type=int, default=70, help="Minimum passing integrity score 0..100 (default 70)")
    p.add_argument("--skip-mutations", action="store_true", help="Skip Stage 2 diff mutation testing")
    p.add_argument("--skip-f2p", action="store_true", help="Skip Stage 1 F2P vacuous pass check")
    p.add_argument("--strict", action="store_true", help="Fail on any surviving mutant or static slop flag")
    p.add_argument("--symlink", action="append", default=[], help="Additional gitignored directory to symlink into worktrees")
    p.add_argument("--no-auto-symlink", action="store_true", help="Disable auto symlinking of node_modules/.venv")
    p.add_argument("--json", action="store_true", help="Emit JSON report to stdout")
    p.add_argument("--markdown", action="store_true", help="Emit GitHub PR Markdown report to stdout")
    p.add_argument("-q", "--quiet", action="store_true", help="Suppress progress output on stderr")
    p.add_argument("--no-color", action="store_true", help="Disable ANSI colors")


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Allow ergonomic shorthand: `testguard "pytest"` -> `testguard audit "pytest"`
    known_subs = {"demo", "lint", "mcp", "install-skill", "audit", "-h", "--help", "--version"}
    if raw_argv and raw_argv[0] not in known_subs:
        raw_argv = ["audit", *raw_argv]

    parser = _build_parser()
    if not raw_argv:
        parser.print_help()
        return 2

    args = parser.parse_args(raw_argv)

    if args.subcommand == "mcp":
        serve_stdio()
        return 0

    if args.subcommand == "demo":
        return run_demo(jobs=args.jobs, style=Style.detect(args.no_color))

    if args.subcommand == "install-skill":
        return _cmd_install_skill(args.stdout, args.dir)

    if args.subcommand == "lint":
        return _cmd_lint(args)

    if args.subcommand == "audit":
        return _cmd_audit(args)

    parser.print_help()
    return 2


def _cmd_install_skill(to_stdout: bool, target_dir: Path | None) -> int:
    skill_text = resources.files("testguard").joinpath("skill_template.md").read_text(encoding="utf-8")
    if to_stdout:
        sys.stdout.write(skill_text)
        return 0
    dest_dir = target_dir or (Path.home() / ".claude" / "skills" / "testguard")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "SKILL.md"
    dest.write_text(skill_text, encoding="utf-8")
    print(f"Installed testguard skill to {dest}")
    return 0


def _cmd_lint(args) -> int:
    style = Style.detect(args.no_color or args.json)
    try:
        root = find_repo_root(args.repo or Path.cwd())
        snap = snapshot_diff(
            root,
            staged=args.staged,
            rev_range=args.rev_range,
            include_untracked=not args.no_untracked,
            disable_auto_symlinks=True,
        )
    except GitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    parsed = parse_unified_diff(snap.raw_diff)
    findings = scan_test_slop(root, parsed)

    if args.json:
        import json
        from dataclasses import asdict
        print(json.dumps({"findings": [asdict(f) for f in findings]}, indent=2))
    elif not findings:
        print(f"{style.green_bold('PASS')}  No static test slop flags across {len(parsed.test_files)} modified test file(s).")
    else:
        print(style.yellow_bold(f"Found {len(findings)} test slop flag(s):"))
        for f in findings:
            sev = style.red_bold("HIGH") if f.severity == "high" else style.yellow_bold("MED ")
            print(f"  {sev}  {style.cyan(f'{f.file_path}:L{f.line_no}')}  {style.bold(f.rule)}: {f.message}")

    return 1 if any(f.severity == "high" for f in findings) else 0


def _cmd_audit(args) -> int:
    style = Style.detect(args.no_color or args.json or args.markdown)
    try:
        root = find_repo_root(args.repo or Path.cwd())
        snap = snapshot_diff(
            root,
            staged=args.staged,
            rev_range=args.rev_range,
            include_untracked=not args.no_untracked,
            extra_symlinks=args.symlink,
            disable_auto_symlinks=args.no_auto_symlink,
        )
    except GitError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    cfg = AuditConfig(
        test_cmd=args.test_cmd,
        jobs=max(1, args.jobs),
        timeout_secs=max(1, args.timeout),
        max_mutants=max(0, args.max_mutants),
        min_score=max(0, min(100, args.min_score)),
        skip_mutations=args.skip_mutations,
        skip_f2p=args.skip_f2p,
        strict=args.strict,
    )

    show_prog = not args.quiet and not args.json and not args.markdown

    def _prog(msg: str) -> None:
        if not show_prog:
            return
        if msg.startswith("  SURVIVED"):
            print(style.red(msg), file=sys.stderr)
        elif msg.startswith("  KILLED"):
            print(style.green(msg), file=sys.stderr)
        else:
            print(style.dim(msg), file=sys.stderr)

    report = run_audit(snap, cfg, on_progress=_prog if show_prog else None)

    if args.json:
        print(format_json_report(report))
    elif args.markdown:
        print(format_markdown_report(report))
    else:
        print_terminal_report(report, style)

    return 0 if report.verdict in {"pass", "warn"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
