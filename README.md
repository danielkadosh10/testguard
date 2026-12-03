# testguard

Catch AI test slop and reward hacking in PRs and coding agent diffs. Runs F2P vacuous pass checks, diff scoped mutation testing in parallel git worktrees, and static AST linting with zero runtime dependencies.

[![CI](https://github.com/danielkadosh10/testguard/actions/workflows/ci.yml/badge.svg)](https://github.com/danielkadosh10/testguard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

![testguard demo](assets/demo.gif)

Green tests on an AI generated PR do not prove the code works. Coding agents routinely ship tests that mock the function under test, assert `result is not None`, swallow exceptions, or pass even if you delete the implementation change completely.

`testguard` audits only what changed in your diff inside temporary `git worktree` sandboxes (never touching your working tree):

1. **F2P vacuous pass check:** Reverts only the implementation edits while keeping the new tests. If the tests still pass, they do not test the change.
2. **Diff scoped mutation testing:** Generates small syntax valid mutants strictly on the added or modified implementation lines (flipping `>` to `>=`, `True` to `False`, `+` to `-`, sabotaging returns) and runs them in parallel worktrees to show exactly which behavior changes went untested.
3. **Static test slop linting:** Inspects added or modified tests via Python AST (plus JS/TS/Rust/Go patterns) for empty tests, tautologies (`assert True`, `x == x`), weak assertions (`is not None` only), swallowed exceptions, skipped tests, and mocking symbols modified in the same diff.

## Quick start

Zero external dependencies (Python 3.10+ standard library only):

```bash
pip install git+https://github.com/danielkadosh10/testguard.git
```

Or run straight away with `uvx`:

```bash
uvx --from git+https://github.com/danielkadosh10/testguard.git testguard demo
```

Try the included demo (simulates a coding agent PR with 5 passing tests and exposes 4 slop flags plus 8 surviving mutants in under a second):

```bash
testguard demo
```

## Common commands

```bash
# Audit uncommitted changes (including newly created untracked test files)
testguard "pytest tests/"

# Audit a pull request branch against main
testguard --range main..HEAD "pytest"

# Emit a Markdown summary table for PR comments
testguard --range origin/main...HEAD --markdown "pytest"

# Fast static AST scan without executing tests
testguard lint

# Strict CI gate (fails on any surviving mutant or slop flag)
testguard --strict "pytest tests/"

# Machine readable JSON report
testguard --json "pytest tests/"
```

### Gitignored dependencies and worker slots

Fresh git worktrees do not copy gitignored folders. By default, `testguard` symlinks top level gitignored runtime directories (`node_modules`, `.venv`, `venv`, `.tox`) into each temporary worktree and preserves them across resets. Each worker receives `TESTGUARD_SLOT` (`0`, `1`, ...) in its environment for isolating ports or scratch databases.

## GitHub Action (PR Gate)

Drop `testguard` into any repository workflow to audit pull requests automatically and write the report into the job summary:

```yaml
name: Test Integrity
on: [pull_request]

jobs:
  testguard:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: danielkadosh10/testguard@v0.1.0
        with:
          test-cmd: pytest tests/
          min-score: "70"
```

## Coding agent integration (MCP + Skill)

### MCP server

Add `testguard mcp` to your Claude Code (`~/.claude.json` or `.mcp.json`), OpenCode, or Codex MCP config:

```json
{
  "mcpServers": {
    "testguard": {
      "command": "testguard",
      "args": ["mcp"]
    }
  }
}
```

Exposes two tools over stdio JSON RPC 2.0:
- `scan_test_slop`: instant static AST scan on modified tests in the current diff.
- `audit_tests`: full 3 stage audit (F2P vacuous check, parallel diff mutations, and static slop flags).

### Drop in agent skill

```bash
testguard install-skill
```

## Pairs well with

- **[diffsect](https://github.com/danielkadosh10/diffsect)**: when an agent diff *breaks* tests, bisect the diff down to the exact culprit hunk.
- **`testguard`**: when an agent diff *passes* tests, verify the tests actually catch bugs instead of passing vacuously.

## License

MIT. See [LICENSE](LICENSE).
