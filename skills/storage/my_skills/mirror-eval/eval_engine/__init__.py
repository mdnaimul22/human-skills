from __future__ import annotations
from pathlib import Path
import time
from .ast_gate import run_ast_gate
from .mutator import run_symbol_mutations
from .reporter import format_terminal_report, save_batch_json_report, save_file_json_report
from .runner import execute_symbol_items, extract_spec_items, load_source_module, load_spec_module
from .schema import (
    UNSET,
    Case,
    CaseOutcome,
    CaseStatus,
    FileReport,
    GateCode,
    GateIssue,
    MutantOutcome,
    Scenario,
    Step,
    StepContext,
    SymbolReport,
    cases_from_json,
)


def evaluate_pair(
    source_path: Path,
    spec_path: Path,
    project_root: Path,
    *,
    mutate: bool = True,
) -> FileReport:
    t0 = time.perf_counter()
    rel_src = str(source_path.resolve().relative_to(project_root.resolve())) if source_path.resolve().is_relative_to(project_root.resolve()) else str(source_path)
    rel_spec = str(spec_path.resolve().relative_to(project_root.resolve())) if spec_path.resolve().is_relative_to(project_root.resolve()) else str(spec_path)

    if not source_path.is_file():
        issue = GateIssue(GateCode.LOAD_ERROR, "<source>", f"Source file not found: {source_path}")
        return FileReport(rel_src, rel_spec, (issue,), (), False, (time.perf_counter() - t0) * 1000.0, mutate)
    if not spec_path.is_file():
        issue = GateIssue(GateCode.LOAD_ERROR, "<spec>", f"Spec file not found: {spec_path}")
        return FileReport(rel_src, rel_spec, (issue,), (), False, (time.perf_counter() - t0) * 1000.0, mutate)

    gate_issues, source_symbols, source_tree = run_ast_gate(source_path, spec_path, project_root)
    blocking_codes = {GateCode.PATH_MISMATCH, GateCode.MISSING_SPEC, GateCode.ORPHAN_SPEC}
    if any(issue.code in blocking_codes for issue in gate_issues):
        return FileReport(
            rel_src, rel_spec, tuple(gate_issues), (), False, (time.perf_counter() - t0) * 1000.0, mutate,
        )

    try:
        source_mod = load_source_module(source_path, project_root)
        spec_mod = load_spec_module(spec_path, project_root)
    except Exception as exc:
        gate_issues.append(GateIssue(GateCode.LOAD_ERROR, "<import>", f"{type(exc).__name__}: {exc}"))
        return FileReport(
            rel_src, rel_spec, tuple(gate_issues), (), False, (time.perf_counter() - t0) * 1000.0, mutate,
        )

    symbol_reports: list[SymbolReport] = []
    for qualname, meta in source_symbols.items():
        sym_start = time.perf_counter()
        try:
            items, class_factory = extract_spec_items(spec_mod, meta)
        except Exception as exc:
            err_outcome = CaseOutcome(qualname, "<spec_load>", CaseStatus.ERROR, 0.0, f"{type(exc).__name__}: {exc}")
            symbol_reports.append(
                SymbolReport(qualname, meta.kind, (err_outcome,), (), False, (time.perf_counter() - sym_start) * 1000.0)
            )
            continue

        if not items:
            gate_issues.append(GateIssue(GateCode.EMPTY_SPEC, qualname, f"Spec '{qualname}' yielded zero cases"))
            symbol_reports.append(
                SymbolReport(qualname, meta.kind, (), (), False, (time.perf_counter() - sym_start) * 1000.0)
            )
            continue

        if meta.has_raise and not any(
            i.code == GateCode.MISSING_ERROR_CASE and i.symbol == qualname for i in gate_issues
        ):
            has_raises = any(
                (type(item) is Case and item.raises is not None)
                or (type(item) is Scenario and any(s.raises is not None for s in item.steps))
                for item in items
            )
            if not has_raises:
                gate_issues.append(
                    GateIssue(
                        GateCode.MISSING_ERROR_CASE,
                        qualname,
                        f"Source '{qualname}' raises an exception, but runtime cases contain no raises= check",
                        line=meta.line,
                    )
                )

        case_outcomes = execute_symbol_items(source_mod, meta, items, class_factory)
        cases_ok = all(c.status == CaseStatus.PASS for c in case_outcomes)

        mutant_outcomes: list[MutantOutcome] = []
        if mutate and cases_ok:
            mutant_outcomes = run_symbol_mutations(
                source_mod, source_tree, meta, lambda m=meta: extract_spec_items(spec_mod, m),
            )

        mutants_ok = all(m.killed for m in mutant_outcomes)
        sym_passed = cases_ok and mutants_ok
        symbol_reports.append(
            SymbolReport(
                symbol=qualname,
                kind=meta.kind,
                cases=tuple(case_outcomes),
                mutants=tuple(mutant_outcomes),
                passed=sym_passed,
                duration_ms=round((time.perf_counter() - sym_start) * 1000.0, 3),
            )
        )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    overall_passed = not gate_issues and all(s.passed for s in symbol_reports)
    return FileReport(rel_src, rel_spec, tuple(gate_issues), tuple(symbol_reports), overall_passed, total_ms, mutate)


__all__ = [
    "Case", "CaseOutcome", "CaseStatus", "FileReport", "GateCode", "GateIssue",
    "MutantOutcome", "Scenario", "Step", "StepContext", "SymbolReport", "UNSET",
    "cases_from_json", "evaluate_pair", "format_terminal_report",
    "save_batch_json_report", "save_file_json_report",
]
