from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
import inspect
import json
from pathlib import Path
from typing import Optional


class _UnsetType:
    def __repr__(self) -> str:
        return "<UNSET>"


UNSET = _UnsetType()


class CaseStatus(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    ERROR = "error"
    TIMEOUT = "timeout"


class GateCode(StrEnum):
    PATH_MISMATCH = "path_mismatch"
    MISSING_SPEC = "missing_spec"
    ORPHAN_SPEC = "orphan_spec"
    MISSING_ERROR_CASE = "missing_error_case"
    EMPTY_SPEC = "empty_spec"
    TAUTOLOGY_CHEAT = "tautology_cheat"
    SILENT_SWALLOW = "silent_swallow"
    MISSING_STATE_CHECK = "missing_state_check"
    LOAD_ERROR = "load_error"


@dataclass(frozen=True, slots=True)
class GateIssue:
    code: GateCode
    symbol: str
    message: str
    line: int = 0


class StepContext:
    __slots__ = ("target", "results")

    def __init__(self, target: object) -> None:
        self.target = target
        self.results: list[object] = []

    @property
    def prev(self) -> object:
        if not self.results:
            raise IndexError("No previous step result available")
        return self.results[-1]


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    args: tuple[object, ...] = ()
    kwargs: dict[str, object] = field(default_factory=dict)
    expect: object = UNSET
    raises: Optional[type[BaseException]] = None
    match: Optional[str] = None
    setup: Optional[Callable[[object], object]] = None
    teardown: Optional[Callable[[object], object]] = None
    target: Optional[Callable[[], object]] = None
    verify_return: Optional[Callable[[object], bool]] = None
    verify_state: Optional[Callable[[object], bool]] = None
    max_items: Optional[int] = None
    timeout: float = 2.0


@dataclass(frozen=True, slots=True)
class Step:
    method: str
    args: tuple[object, ...] | Callable[[StepContext], tuple[object, ...]] = ()
    kwargs: dict[str, object] | Callable[[StepContext], dict[str, object]] = field(default_factory=dict)
    expect: object = UNSET
    raises: Optional[type[BaseException]] = None
    match: Optional[str] = None
    verify_return: Optional[Callable[[object], bool]] = None
    verify_state: Optional[Callable[[object], bool]] = None
    max_items: Optional[int] = None


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    steps: tuple[Step, ...] | list[Step]
    target: Optional[Callable[[], object]] = None
    setup: Optional[Callable[[object], object]] = None
    teardown: Optional[Callable[[object], object]] = None
    timeout: float = 3.0


@dataclass(frozen=True, slots=True)
class CaseOutcome:
    symbol: str
    case_name: str
    status: CaseStatus
    duration_ms: float
    detail: str = ""


@dataclass(frozen=True, slots=True)
class MutantOutcome:
    symbol: str
    line: int
    mutation: str
    killed: bool


@dataclass(frozen=True, slots=True)
class SymbolReport:
    symbol: str
    kind: str
    cases: tuple[CaseOutcome, ...]
    mutants: tuple[MutantOutcome, ...]
    passed: bool
    duration_ms: float


@dataclass(frozen=True, slots=True)
class FileReport:
    source_path: str
    spec_path: str
    gate_issues: tuple[GateIssue, ...]
    symbols: tuple[SymbolReport, ...]
    passed: bool
    total_duration_ms: float
    mutation_enabled: bool


def _caller_directory() -> Path:
    frame = inspect.currentframe()
    try:
        caller = frame.f_back.f_back if frame and frame.f_back else None
        if caller is None:
            return Path.cwd()
        return Path(caller.f_code.co_filename).resolve().parent
    finally:
        del frame


def cases_from_json(json_filename: str, section: str) -> list[Case]:
    json_path = Path(json_filename)
    if not json_path.is_absolute():
        json_path = _caller_directory() / json_path
    if not json_path.is_file():
        raise FileNotFoundError(f"JSON spec file not found: {json_path}")
    raw = json.loads(json_path.read_text(encoding="utf-8"))
    if type(raw) is not dict or section not in raw:
        raise KeyError(f"Section '{section}' not found in {json_path}")
    rows = raw[section]
    if type(rows) is not list:
        raise ValueError(f"Section '{section}' in {json_path} must be a list of case objects")
    parsed: list[Case] = []
    for idx, row in enumerate(rows):
        if type(row) is not dict:
            raise ValueError(f"Case #{idx} in '{section}' must be a JSON object")
        name = str(row.get("name", f"{section}_{idx}"))
        raw_args = row.get("args", [])
        args = tuple(raw_args) if type(raw_args) is list else (raw_args,)
        raw_kwargs = row.get("kwargs", {})
        kwargs = dict(raw_kwargs) if type(raw_kwargs) is dict else {}
        expect = row["expect"] if "expect" in row else UNSET
        raw_max = row.get("max_items")
        max_items = int(raw_max) if type(raw_max) is int else None
        parsed.append(
            Case(
                name=name,
                args=args,
                kwargs=kwargs,
                expect=expect,
                max_items=max_items,
            )
        )
    return parsed
