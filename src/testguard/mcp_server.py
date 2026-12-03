"""Zero dependency stdio JSON-RPC 2.0 MCP server for testguard."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from . import __version__
from .diff_parser import parse_unified_diff
from .engine import AuditConfig, run_audit
from .output import report_to_dict
from .slop_linter import scan_test_slop
from .worktree import find_repo_root, snapshot_diff

PROTOCOL_VERSION = "2024-11-05"


def serve_stdio() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue

        if "id" not in req:
            continue

        req_id = req["id"]
        method = req.get("method", "")

        if method == "initialize":
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "testguard", "version": __version__},
                    },
                }
            )
        elif method == "ping":
            _write({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif method == "tools/list":
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [
                            {
                                "name": "scan_test_slop",
                                "description": "Static AST and pattern scan of modified tests in a git diff to flag empty tests, tautologies, swallowed exceptions, weak only assertions, and mocked SUTs.",
                                "inputSchema": {
                                    "type": "object",
                                    "properties": {
                                        "repo": {"type": "string", "description": "Path to git repository."},
                                        "staged": {"type": "boolean", "description": "Scan staged changes only."},
                                        "range": {"type": "string", "description": "Commit range like main..HEAD."},
                                    },
                                },
                            },
                            {
                                "name": "audit_tests",
                                "description": "Run full 3 stage test integrity audit (F2P vacuous pass check, parallel diff mutation testing in isolated git worktrees, and static test slop scan).",
                                "inputSchema": {
                                    "type": "object",
                                    "required": ["test_cmd"],
                                    "properties": {
                                        "test_cmd": {"type": "string", "description": "Test command to execute (e.g. pytest tests/)."},
                                        "repo": {"type": "string", "description": "Path to git repository."},
                                        "staged": {"type": "boolean", "description": "Audit staged changes only."},
                                        "range": {"type": "string", "description": "Commit range like main..HEAD."},
                                        "jobs": {"type": "integer", "description": "Parallel git worktrees (default 4)."},
                                        "max_mutants": {"type": "integer", "description": "Maximum diff mutants to test (default 20)."},
                                        "min_score": {"type": "integer", "description": "Minimum passing integrity score 0..100 (default 70)."},
                                    },
                                },
                            },
                        ]
                    },
                }
            )
        elif method == "tools/call":
            _handle_tool_call(req_id, req.get("params") or {})
        else:
            _write(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
            )


def _write(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _handle_tool_call(req_id, params: dict) -> None:
    name = params.get("name", "")
    args = params.get("arguments") or {}
    try:
        if name == "scan_test_slop":
            text = _call_scan_slop(args)
        elif name == "audit_tests":
            text = _call_audit_tests(args)
        else:
            raise ValueError(f"Unknown tool: {name}")
        _write(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": text}],
                    "isError": False,
                },
            }
        )
    except Exception as exc:
        _write(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            }
        )


def _call_scan_slop(args: dict) -> str:
    start = Path(args.get("repo") or ".")
    root = find_repo_root(start)
    snap = snapshot_diff(
        root,
        staged=bool(args.get("staged", False)),
        rev_range=args.get("range"),
        include_untracked=True,
    )
    parsed = parse_unified_diff(snap.raw_diff)
    findings = scan_test_slop(root, parsed)
    payload = {
        "repo_root": str(root),
        "test_files_scanned": len(parsed.test_files),
        "finding_count": len(findings),
        "findings": [
            {
                "rule": f.rule,
                "severity": f.severity,
                "file": f.file_path,
                "line": f.line_no,
                "symbol": f.symbol,
                "message": f.message,
            }
            for f in findings
        ],
    }
    return json.dumps(payload, indent=2)


def _call_audit_tests(args: dict) -> str:
    test_cmd = args.get("test_cmd")
    if not test_cmd:
        raise ValueError("missing required argument: test_cmd")

    start = Path(args.get("repo") or ".")
    root = find_repo_root(start)
    snap = snapshot_diff(
        root,
        staged=bool(args.get("staged", False)),
        rev_range=args.get("range"),
        include_untracked=True,
    )
    cfg = AuditConfig(
        test_cmd=str(test_cmd),
        jobs=int(args.get("jobs", 4)),
        max_mutants=int(args.get("max_mutants", 20)),
        min_score=int(args.get("min_score", 70)),
    )
    report = run_audit(snap, cfg)
    return json.dumps(report_to_dict(report), indent=2)
