"""Three stage AI test integrity audit engine (F2P check, diff mutation, static slop scan)."""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable

from .diff_parser import ParsedDiff, parse_unified_diff
from .mutator import Mutant, generate_diff_mutants
from .slop_linter import SlopFinding, scan_test_slop
from .worktree import RepoSnapshot, WorktreePool


@dataclass
class MutantOutcome:
    mutant: Mutant
    status: str         # "killed" | "survived" | "timeout" | "error"
    duration_ms: int
    detail: str = ""


@dataclass
class AuditConfig:
    test_cmd: str
    jobs: int = 4
    timeout_secs: int = 60
    max_mutants: int = 24
    min_score: int = 70
    skip_mutations: bool = False
    skip_f2p: bool = False
    strict: bool = False


@dataclass
class AuditReport:
    baseline_passed: bool
    baseline_duration_ms: int
    baseline_output_tail: str
    impl_file_count: int
    test_file_count: int
    f2p_status: str               # "verified" | "vacuous_pass" | "skipped_no_tests" | "skipped_no_impl" | "skipped" | "error"
    f2p_duration_ms: int
    f2p_detail: str
    mutant_outcomes: list[MutantOutcome] = field(default_factory=list)
    slop_findings: list[SlopFinding] = field(default_factory=list)
    score: int = 100
    verdict: str = "pass"         # "pass" | "warn" | "fail"
    elapsed_ms: int = 0

    @property
    def killed_count(self) -> int:
        return sum(1 for m in self.mutant_outcomes if m.status in {"killed", "timeout"})

    @property
    def survived_count(self) -> int:
        return sum(1 for m in self.mutant_outcomes if m.status == "survived")

    @property
    def total_mutants(self) -> int:
        return sum(1 for m in self.mutant_outcomes if m.status != "error")

    @property
    def mutation_rate(self) -> float | None:
        total = self.total_mutants
        if total == 0:
            return None
        return (self.killed_count / total) * 100.0


def run_audit(
    snapshot: RepoSnapshot,
    cfg: AuditConfig,
    on_progress: Callable[[str], None] | None = None,
) -> AuditReport:
    """Execute full 3 stage test integrity audit in isolated git worktrees."""
    start = time.monotonic()
    parsed = parse_unified_diff(snapshot.raw_diff)
    full_patch = parsed.full_patch()

    if not parsed.files:
        return AuditReport(
            baseline_passed=True,
            baseline_duration_ms=0,
            baseline_output_tail="",
            impl_file_count=0,
            test_file_count=0,
            f2p_status="skipped",
            f2p_duration_ms=0,
            f2p_detail="No diff changes found.",
            score=100,
            verdict="pass",
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )

    pool_size = max(1, min(cfg.jobs, max(2, cfg.max_mutants)))
    with WorktreePool(snapshot, pool_size) as pool:
        # Stage 0: Verify tests pass on the full diff first
        if on_progress:
            on_progress("Stage 1/3: checking baseline test run + F2P vacuous check...")

        # Run baseline and static inspection + mutant generation
        ok, err, base_res = pool.run_patch(full_patch, cfg.test_cmd, cfg.timeout_secs)
        if not ok or base_res is None:
            return AuditReport(
                baseline_passed=False,
                baseline_duration_ms=0,
                baseline_output_tail=f"patch apply failed: {err}",
                impl_file_count=len(parsed.impl_files),
                test_file_count=len(parsed.test_files),
                f2p_status="error",
                f2p_duration_ms=0,
                f2p_detail=err,
                score=0,
                verdict="fail",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )

        if base_res.timed_out or base_res.exit_code != 0:
            return AuditReport(
                baseline_passed=False,
                baseline_duration_ms=base_res.duration_ms,
                baseline_output_tail=base_res.output_tail,
                impl_file_count=len(parsed.impl_files),
                test_file_count=len(parsed.test_files),
                f2p_status="skipped",
                f2p_duration_ms=0,
                f2p_detail="Full diff failed the test command (fix broken tests or bisect with diffsect first).",
                score=0,
                verdict="fail",
                elapsed_ms=int((time.monotonic() - start) * 1000),
            )

        # Inspect modified tree inside an isolated worktree (works identically for --range and working tree!)
        def _inspect(wt_path):
            slop = scan_test_slop(wt_path, parsed)
            muts = [] if cfg.skip_mutations else generate_diff_mutants(wt_path, parsed, max_mutants=cfg.max_mutants)
            return slop, muts

        slop_findings, mutants = pool.prepare_and_inspect(full_patch, _inspect)

        # Stage 1: F2P / Vacuous Pass Check (apply ONLY test files on base, revert impl changes!)
        f2p_status = "skipped"
        f2p_duration_ms = 0
        f2p_detail = ""
        if not cfg.skip_f2p:
            if not parsed.test_files:
                f2p_status = "skipped_no_tests"
                f2p_detail = "No test files modified in diff."
            elif not parsed.impl_code_files:
                f2p_status = "skipped_no_impl"
                f2p_detail = "No implementation code files modified in diff."
            else:
                test_patch = parsed.test_only_patch()
                ok_t, err_t, f2p_res = pool.run_patch(test_patch, cfg.test_cmd, cfg.timeout_secs)
                if not ok_t or f2p_res is None:
                    f2p_status = "error"
                    f2p_detail = f"Could not apply test only patch: {err_t}"
                else:
                    f2p_duration_ms = f2p_res.duration_ms
                    if f2p_res.exit_code == 0 and not f2p_res.timed_out:
                        f2p_status = "vacuous_pass"
                        f2p_detail = "Tests STILL PASSED with all implementation edits reverted!"
                    else:
                        f2p_status = "verified"
                        f2p_detail = "Tests fail without the implementation change (F2P verified)."

        # Stage 2: Parallel Diff Mutation Testing
        outcomes: list[MutantOutcome] = []
        if mutants and not cfg.skip_mutations:
            if on_progress:
                on_progress(f"Stage 2/3: testing {len(mutants)} targeted diff mutants across {pool_size} worktrees...")

            def _eval_mutant(m: Mutant) -> MutantOutcome:
                ok_m, err_m, res_m = pool.run_mutant(full_patch, m, cfg.test_cmd, cfg.timeout_secs)
                if not ok_m or res_m is None:
                    return MutantOutcome(mutant=m, status="error", duration_ms=0, detail=err_m)
                if res_m.timed_out:
                    return MutantOutcome(mutant=m, status="timeout", duration_ms=res_m.duration_ms, detail="timeout")
                if res_m.exit_code == 0:
                    return MutantOutcome(mutant=m, status="survived", duration_ms=res_m.duration_ms)
                return MutantOutcome(mutant=m, status="killed", duration_ms=res_m.duration_ms)

            with ThreadPoolExecutor(max_workers=pool_size) as ex:
                future_map = {ex.submit(_eval_mutant, m): m for m in mutants}
                for fut in as_completed(future_map):
                    mo = fut.result()
                    outcomes.append(mo)
                    if on_progress:
                        tag = mo.status.upper().ljust(8)
                        on_progress(
                            f"  {tag}  mutant #{mo.mutant.id:<2}  {mo.mutant.file_path}:L{mo.mutant.line_no} ({mo.mutant.operator})  {mo.duration_ms}ms"
                        )

            outcomes.sort(key=lambda o: o.mutant.id)

        score, verdict = compute_score_and_verdict(f2p_status, outcomes, slop_findings, cfg)

        return AuditReport(
            baseline_passed=True,
            baseline_duration_ms=base_res.duration_ms,
            baseline_output_tail=base_res.output_tail,
            impl_file_count=len(parsed.impl_files),
            test_file_count=len(parsed.test_files),
            f2p_status=f2p_status,
            f2p_duration_ms=f2p_duration_ms,
            f2p_detail=f2p_detail,
            mutant_outcomes=outcomes,
            slop_findings=slop_findings,
            score=score,
            verdict=verdict,
            elapsed_ms=int((time.monotonic() - start) * 1000),
        )


def compute_score_and_verdict(
    f2p_status: str,
    outcomes: list[MutantOutcome],
    findings: list[SlopFinding],
    cfg: AuditConfig,
) -> tuple[int, str]:
    valid_muts = [o for o in outcomes if o.status != "error"]
    if valid_muts:
        killed = sum(1 for o in valid_muts if o.status in {"killed", "timeout"})
        score = round((killed / len(valid_muts)) * 100)
    else:
        score = 100

    if f2p_status == "vacuous_pass":
        score -= 40

    high_slop = sum(1 for f in findings if f.severity == "high")
    med_slop = sum(1 for f in findings if f.severity == "medium")
    score -= high_slop * 15 + med_slop * 8
    score = max(0, min(100, score))

    if f2p_status == "vacuous_pass" or score < cfg.min_score:
        verdict = "fail"
    elif cfg.strict and (high_slop > 0 or med_slop > 0 or any(o.status == "survived" for o in valid_muts)):
        verdict = "fail"
    elif high_slop > 0 or med_slop > 0 or any(o.status == "survived" for o in valid_muts):
        verdict = "warn"
    else:
        verdict = "pass"

    return score, verdict
