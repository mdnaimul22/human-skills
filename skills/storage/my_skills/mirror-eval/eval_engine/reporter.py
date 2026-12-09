from __future__ import annotations
import json
from pathlib import Path
from .schema import CaseStatus, FileReport


def _report_to_dict(report: FileReport) -> dict[str, object]:
    return {
        "source_path": report.source_path,
        "spec_path": report.spec_path,
        "passed": report.passed,
        "mutation_enabled": report.mutation_enabled,
        "total_duration_ms": round(report.total_duration_ms, 3),
        "gate_issues": [
            {
                "code": issue.code.value,
                "symbol": issue.symbol,
                "line": issue.line,
                "message": issue.message,
            }
            for issue in report.gate_issues
        ],
        "symbols": [
            {
                "symbol": sym.symbol,
                "kind": sym.kind,
                "passed": sym.passed,
                "duration_ms": round(sym.duration_ms, 3),
                "cases": [
                    {
                        "name": c.case_name,
                        "status": c.status.value,
                        "duration_ms": round(c.duration_ms, 3),
                        "detail": c.detail,
                    }
                    for c in sym.cases
                ],
                "mutants": [
                    {
                        "line": m.line,
                        "mutation": m.mutation,
                        "killed": m.killed,
                    }
                    for m in sym.mutants
                ],
            }
            for sym in report.symbols
        ],
    }


def format_terminal_report(report: FileReport) -> str:
    lines: list[str] = []
    status_tag = "PASS" if report.passed else "FAIL"
    lines.append("=" * 84)
    lines.append(f"EVAL [{status_tag}] {report.source_path}  <->  {report.spec_path}")
    lines.append("=" * 84)

    if report.gate_issues:
        lines.append(f"AST / Gate Violations ({len(report.gate_issues)}):")
        for issue in report.gate_issues:
            loc = f":{issue.line}" if issue.line else ""
            lines.append(f"  [GATE:{issue.code.value}] {issue.symbol}{loc} -> {issue.message}")
        lines.append("-" * 84)

    if report.symbols:
        lines.append(f"{'SYMBOL':<42} {'CASES':>9} {'MUTANTS':>10} {'MS':>8} {'STATUS':>8}")
        lines.append("-" * 84)
        total_cases = 0
        passed_cases = 0
        total_mutants = 0
        killed_mutants = 0
        failures: list[str] = []
        survivors: list[str] = []

        for sym in report.symbols:
            c_total = len(sym.cases)
            c_pass = sum(1 for c in sym.cases if c.status == CaseStatus.PASS)
            m_total = len(sym.mutants)
            m_kill = sum(1 for m in sym.mutants if m.killed)
            total_cases += c_total
            passed_cases += c_pass
            total_mutants += m_total
            killed_mutants += m_kill
            m_col = f"{m_kill}/{m_total}" if report.mutation_enabled and m_total > 0 else "-"
            s_col = "PASS" if sym.passed else "FAIL"
            name_disp = sym.symbol if len(sym.symbol) <= 42 else sym.symbol[:39] + "..."
            lines.append(f"{name_disp:<42} {f'{c_pass}/{c_total}':>9} {m_col:>10} {sym.duration_ms:>8.2f} {s_col:>8}")

            for c in sym.cases:
                if c.status != CaseStatus.PASS:
                    failures.append(f"  [FAIL] {sym.symbol}::{c.case_name} ({c.status.value}) -> {c.detail}")
            for m in sym.mutants:
                if not m.killed:
                    survivors.append(f"  [SURVIVED] {sym.symbol} (line {m.line}): {m.mutation}")

        lines.append("-" * 84)
        mut_summary = (
            f" | Mutants killed: {killed_mutants}/{total_mutants}"
            if report.mutation_enabled
            else ""
        )
        lines.append(
            f"Summary: {len(report.symbols)} defs | Cases: {passed_cases}/{total_cases}"
            f"{mut_summary} | Time: {report.total_duration_ms:.2f}ms"
        )

        if failures:
            lines.append("\nCase Failures:")
            lines.extend(failures)
        if survivors:
            lines.append("\nSurviving Mutants (Weak Spec):")
            lines.extend(survivors)

    lines.append("=" * 84)
    return "\n".join(lines)


def save_file_json_report(report: FileReport, spec_path: Path) -> Path:
    out_path = spec_path.resolve().with_suffix(".eval.json")
    out_path.write_text(json.dumps(_report_to_dict(report), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_path


def save_batch_json_report(reports: list[FileReport], spec_dir: Path) -> Path:
    out_path = spec_dir.resolve() / "eval_report.json"
    payload = {
        "passed": all(r.passed for r in reports),
        "files_evaluated": len(reports),
        "total_duration_ms": round(sum(r.total_duration_ms for r in reports), 3),
        "reports": [_report_to_dict(r) for r in reports],
    }
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_path
