---
name: testguard
description: Audit newly written or modified unit tests for AI test slop and reward hacking (F2P vacuous pass checks, diff mutation testing, and AST linting) before finishing a task or opening a PR.
---

# testguard: Verify That Your Tests Actually Test the Change

Use `testguard` after implementing a feature or bug fix with new tests to make sure the tests are genuine and catch real regressions instead of passing vacuously.

## When to invoke

- You added or edited tests alongside implementation code and all tests pass green.
- Before finalizing a PR, verify that new tests fail without the implementation change (F2P check) and kill targeted mutants on the new code.

## Usage

### Via MCP (when `testguard mcp` is configured)
1. Call `scan_test_slop` for an instant static AST scan (flags empty tests, tautologies, swallowed exceptions, weak only assertions, and mocked SUTs).
2. Call `audit_tests` with `test_cmd` (e.g. `pytest tests/`) to run the full F2P vacuous check + parallel diff mutation audit in isolated git worktrees.

### Via CLI
```bash
# Full 3 stage audit on uncommitted changes
testguard --json "pytest tests/"

# Fast static slop scan only
testguard lint

# Audit a PR branch against main
testguard --range main..HEAD "pytest"
```

## Fixing findings

- **`VACUOUS_PASS`**: The new tests still pass even when your implementation changes are reverted. Add an assertion that exercises the actual bug fix or new behavior.
- **Surviving mutants**: Each surviving mutant shows a concrete boundary, operator, or return change in your diff that your tests failed to detect. Add a focused test case for that edge condition.
- **`MOCKED_SUT` / `TAUTOLOGY` / `EMPTY_TEST` / `WEAK_ASSERT_ONLY`**: Replace fake mocks or `is not None` checks with assertions on concrete behavior and output values.
