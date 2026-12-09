from __future__ import annotations
import argparse
from pathlib import Path
import sys

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from tests.eval_engine import (
    Case,
    Scenario,
    Step,
    StepContext,
    cases_from_json,
    evaluate_pair,
    format_terminal_report,
    save_batch_json_report,
    save_file_json_report,
)


def _discover_pairs(source_dir: Path, spec_dir: Path) -> list[tuple[Path, Path]]:
    pairs: list[tuple[Path, Path]] = []
    for src_file in sorted(source_dir.rglob("*.py")):
        if "__pycache__" in src_file.parts or src_file.name == "__init__.py":
            continue
        rel = src_file.relative_to(source_dir)
        pairs.append((src_file, spec_dir / rel))
    return pairs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evaluator.py")
    parser.add_argument("source_path", type=str)
    parser.add_argument("spec_path", type=str)
    parser.add_argument("--json", action="store_true", dest="save_json")
    parser.add_argument("--no-mutate", action="store_true", dest="no_mutate")
    args = parser.parse_args(argv)

    src = Path(args.source_path)
    spec = Path(args.spec_path)
    mutate = not args.no_mutate

    if src.is_dir() or spec.is_dir():
        if not src.is_dir() or not spec.is_dir():
            print("ERROR: Both source_path and spec_path must be directories for batch evaluation.", file=sys.stderr)
            return 2
        pairs = _discover_pairs(src, spec)
        if not pairs:
            print(f"ERROR: No Python modules found under {src}", file=sys.stderr)
            return 2
        reports = []
        for s_file, t_file in pairs:
            report = evaluate_pair(s_file, t_file, _PROJECT_ROOT, mutate=mutate)
            reports.append(report)
            print(format_terminal_report(report))
            if args.save_json and t_file.is_file():
                saved = save_file_json_report(report, t_file)
                print(f"JSON saved: {saved}")
        if args.save_json:
            batch_path = save_batch_json_report(reports, spec)
            print(f"Batch JSON saved: {batch_path}")
        return 0 if all(r.passed for r in reports) else 1

    report = evaluate_pair(src, spec, _PROJECT_ROOT, mutate=mutate)
    print(format_terminal_report(report))
    if args.save_json:
        saved = save_file_json_report(report, spec)
        print(f"JSON saved: {saved}")
    return 0 if report.passed else 1


__all__ = ["Case", "Scenario", "Step", "StepContext", "cases_from_json", "main"]

if __name__ == "__main__":
    raise SystemExit(main())
