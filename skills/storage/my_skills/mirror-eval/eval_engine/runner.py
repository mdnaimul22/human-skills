from __future__ import annotations
import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
import importlib
import importlib.util
import inspect
from pathlib import Path
import time
from types import ModuleType
from typing import Optional
from pydantic import BaseModel
from .ast_gate import SymbolMeta
from .schema import (
    UNSET,
    Case,
    CaseOutcome,
    CaseStatus,
    Scenario,
    Step,
    StepContext,
)


def strict_equal(actual: object, expected: object) -> bool:
    if type(actual) is bool or type(expected) is bool:
        return type(actual) is type(expected) and actual == expected
    if isinstance(actual, BaseModel) and isinstance(expected, BaseModel):
        return type(actual) is type(expected) and actual.model_dump() == expected.model_dump()
    if type(actual) is list and type(expected) is list:
        return len(actual) == len(expected) and all(strict_equal(a, b) for a, b in zip(actual, expected))
    if type(actual) is tuple and type(expected) is tuple:
        return len(actual) == len(expected) and all(strict_equal(a, b) for a, b in zip(actual, expected))
    if type(actual) is dict and type(expected) is dict:
        if actual.keys() != expected.keys():
            return False
        return all(strict_equal(actual[k], expected[k]) for k in actual)
    if type(actual) in (set, frozenset) and type(expected) in (set, frozenset):
        return type(actual) is type(expected) and actual == expected
    return type(actual) is type(expected) and actual == expected


def load_source_module(source_path: Path, project_root: Path) -> ModuleType:
    rel = source_path.resolve().relative_to(project_root.resolve())
    mod_name = ".".join(rel.with_suffix("").parts)
    return importlib.import_module(mod_name)


def load_spec_module(spec_path: Path, project_root: Path) -> ModuleType:
    rel = spec_path.resolve().relative_to(project_root.resolve())
    mod_name = "_eval_spec_" + "_".join(rel.with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(mod_name, str(spec_path.resolve()))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load spec module from {spec_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def extract_spec_items(spec_mod: ModuleType, meta: SymbolMeta) -> tuple[list[Case | Scenario], Optional[Callable[[], object]]]:
    factory: Optional[Callable[[], object]] = None
    if meta.class_name is not None:
        spec_cls = spec_mod.__dict__[meta.class_name]
        raw_factory = spec_cls.__dict__.get("factory")
        if raw_factory is not None:
            factory = getattr(spec_cls, "factory")
        spec_instance = spec_cls()
        spec_fn = getattr(spec_instance, meta.func_name)
    else:
        spec_fn = spec_mod.__dict__[meta.func_name]
    raw_items = spec_fn()
    items = list(raw_items) if type(raw_items) in (list, tuple) else [raw_items]
    return items, factory


async def _maybe_await(value: object) -> object:
    if inspect.isawaitable(value):
        return await value
    return value


async def _collect_result(value: object, max_items: Optional[int]) -> object:
    if inspect.isasyncgen(value):
        gen: AsyncGenerator[object, None] = value
        collected: list[object] = []
        try:
            async for item in gen:
                collected.append(item)
                if max_items is not None and len(collected) >= max_items:
                    break
        finally:
            await gen.aclose()
        return collected
    if inspect.isgenerator(value):
        sgen: Generator[object, None, None] = value
        collected_sync: list[object] = []
        try:
            for item in sgen:
                collected_sync.append(item)
                if max_items is not None and len(collected_sync) >= max_items:
                    break
        finally:
            sgen.close()
        return collected_sync
    if inspect.isawaitable(value):
        awaited = await value
        if inspect.isasyncgen(awaited):
            return await _collect_result(awaited, max_items)
        return awaited
    return value


def _check_exception(
    exc: BaseException, expected_type: Optional[type[BaseException]], match: Optional[str],
) -> Optional[str]:
    if expected_type is None:
        return f"Unexpected {type(exc).__name__}: {exc}"
    if not isinstance(exc, expected_type):
        return f"Expected {expected_type.__name__}, got {type(exc).__name__}: {exc}"
    if match is not None and match not in str(exc):
        return f"Expected message containing '{match}', got '{exc}'"
    return None


def _check_output(
    actual: object,
    expect: object,
    verify_return: Optional[Callable[[object], bool]],
    verify_state: Optional[Callable[[object], bool]],
    target: object,
    returns_none: bool,
) -> Optional[str]:
    if returns_none and verify_state is None and verify_return is None:
        return "None-returning function requires verify_state, verify_return, or raises"
    if expect is not UNSET and not strict_equal(actual, expect):
        return f"Expected {expect!r} ({type(expect).__name__}), got {actual!r} ({type(actual).__name__})"
    if verify_return is not None and not bool(verify_return(actual)):
        return f"verify_return failed for actual={actual!r}"
    if verify_state is not None and not bool(verify_state(target)):
        return "verify_state returned False"
    return None


async def _invoke_symbol(
    source_mod: ModuleType,
    meta: SymbolMeta,
    target: object,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    max_items: Optional[int],
) -> object:
    if meta.class_name is not None:
        real_cls = source_mod.__dict__[meta.class_name]
        if meta.is_classmethod or meta.is_staticmethod:
            callable_obj = getattr(real_cls, meta.func_name)
            return await _collect_result(callable_obj(*args, **kwargs), max_items)
        if meta.is_property:
            return getattr(target, meta.func_name)
        bound = getattr(target, meta.func_name)
        return await _collect_result(bound(*args, **kwargs), max_items)
    func = source_mod.__dict__[meta.func_name]
    return await _collect_result(func(*args, **kwargs), max_items)


async def _run_case_async(
    source_mod: ModuleType,
    meta: SymbolMeta,
    case: Case,
    class_factory: Optional[Callable[[], object]],
) -> CaseOutcome:
    start = time.perf_counter()
    target: object = None
    try:
        if meta.class_name is not None and not meta.is_classmethod and not meta.is_staticmethod:
            maker = case.target if case.target is not None else class_factory
            if maker is None:
                real_cls = source_mod.__dict__[meta.class_name]
                target = real_cls()
            else:
                target = await _maybe_await(maker())

        async with asyncio.timeout(case.timeout):
            if case.setup is not None:
                await _maybe_await(case.setup(target))
            try:
                actual = await _invoke_symbol(source_mod, meta, target, case.args, case.kwargs, case.max_items)
            except BaseException as exc:
                if type(exc) is asyncio.CancelledError:
                    raise
                err = _check_exception(exc, case.raises, case.match)
                elapsed = (time.perf_counter() - start) * 1000.0
                if err is not None:
                    return CaseOutcome(meta.qualname, case.name, CaseStatus.FAIL, round(elapsed, 3), err)
                if case.verify_state is not None and not bool(case.verify_state(target)):
                    return CaseOutcome(
                        meta.qualname, case.name, CaseStatus.FAIL, round(elapsed, 3), "verify_state returned False",
                    )
                return CaseOutcome(meta.qualname, case.name, CaseStatus.PASS, round(elapsed, 3))

            if case.raises is not None:
                elapsed = (time.perf_counter() - start) * 1000.0
                return CaseOutcome(
                    meta.qualname,
                    case.name,
                    CaseStatus.FAIL,
                    round(elapsed, 3),
                    f"Expected {case.raises.__name__}, but returned {actual!r}",
                )

            check_err = _check_output(
                actual, case.expect, case.verify_return, case.verify_state, target, meta.returns_none,
            )
            elapsed = (time.perf_counter() - start) * 1000.0
            if check_err is not None:
                return CaseOutcome(meta.qualname, case.name, CaseStatus.FAIL, round(elapsed, 3), check_err)
            return CaseOutcome(meta.qualname, case.name, CaseStatus.PASS, round(elapsed, 3))
    except TimeoutError:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CaseOutcome(
            meta.qualname, case.name, CaseStatus.TIMEOUT, round(elapsed, 3), f"Timed out after {case.timeout}s",
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CaseOutcome(
            meta.qualname, case.name, CaseStatus.ERROR, round(elapsed, 3),
            f"Setup/Target {type(exc).__name__}: {exc}",
        )
    finally:
        if case.teardown is not None:
            try:
                await _maybe_await(case.teardown(target))
            except Exception:
                pass


async def _run_scenario_async(
    source_mod: ModuleType,
    meta: SymbolMeta,
    scenario: Scenario,
    class_factory: Optional[Callable[[], object]],
) -> CaseOutcome:
    start = time.perf_counter()
    target: object = None
    if meta.class_name is not None:
        maker = scenario.target if scenario.target is not None else class_factory
        target = await _maybe_await(maker()) if maker is not None else source_mod.__dict__[meta.class_name]()
    ctx = StepContext(target)
    try:
        async with asyncio.timeout(scenario.timeout):
            if scenario.setup is not None:
                await _maybe_await(scenario.setup(target))
            for idx, step in enumerate(scenario.steps):
                step_args = step.args(ctx) if callable(step.args) else step.args
                step_kwargs = step.kwargs(ctx) if callable(step.kwargs) else step.kwargs
                try:
                    if meta.class_name is not None:
                        attr = getattr(target, step.method)
                        raw_val = attr(*step_args, **step_kwargs) if callable(attr) else attr
                    else:
                        fn = source_mod.__dict__[step.method]
                        raw_val = fn(*step_args, **step_kwargs)
                    actual = await _collect_result(raw_val, step.max_items)
                except BaseException as exc:
                    if type(exc) is asyncio.CancelledError:
                        raise
                    err = _check_exception(exc, step.raises, step.match)
                    if err is not None:
                        elapsed = (time.perf_counter() - start) * 1000.0
                        return CaseOutcome(
                            meta.qualname, scenario.name, CaseStatus.FAIL, round(elapsed, 3),
                            f"Step {idx} ({step.method}): {err}",
                        )
                    ctx.results.append(exc)
                    if step.verify_state is not None and not bool(step.verify_state(target)):
                        elapsed = (time.perf_counter() - start) * 1000.0
                        return CaseOutcome(
                            meta.qualname, scenario.name, CaseStatus.FAIL, round(elapsed, 3),
                            f"Step {idx} ({step.method}): verify_state returned False",
                        )
                    continue

                if step.raises is not None:
                    elapsed = (time.perf_counter() - start) * 1000.0
                    return CaseOutcome(
                        meta.qualname, scenario.name, CaseStatus.FAIL, round(elapsed, 3),
                        f"Step {idx} ({step.method}): Expected {step.raises.__name__}, got {actual!r}",
                    )
                ctx.results.append(actual)
                err = _check_output(actual, step.expect, step.verify_return, step.verify_state, target, False)
                if err is not None:
                    elapsed = (time.perf_counter() - start) * 1000.0
                    return CaseOutcome(
                        meta.qualname, scenario.name, CaseStatus.FAIL, round(elapsed, 3),
                        f"Step {idx} ({step.method}): {err}",
                    )
            elapsed = (time.perf_counter() - start) * 1000.0
            return CaseOutcome(meta.qualname, scenario.name, CaseStatus.PASS, round(elapsed, 3))
    except TimeoutError:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CaseOutcome(
            meta.qualname, scenario.name, CaseStatus.TIMEOUT, round(elapsed, 3),
            f"Scenario timed out after {scenario.timeout}s",
        )
    except Exception as exc:
        elapsed = (time.perf_counter() - start) * 1000.0
        return CaseOutcome(
            meta.qualname, scenario.name, CaseStatus.ERROR, round(elapsed, 3),
            f"Scenario setup {type(exc).__name__}: {exc}",
        )
    finally:
        if scenario.teardown is not None:
            try:
                await _maybe_await(scenario.teardown(target))
            except Exception:
                pass


def execute_symbol_items(
    source_mod: ModuleType,
    meta: SymbolMeta,
    items: list[Case | Scenario],
    class_factory: Optional[Callable[[], object]],
    *,
    timeout_override: Optional[float] = None,
) -> list[CaseOutcome]:
    async def _run_all() -> list[CaseOutcome]:
        outcomes: list[CaseOutcome] = []
        for item in items:
            match item:
                case Case():
                    eff = (
                        Case(
                            name=item.name,
                            args=item.args,
                            kwargs=item.kwargs,
                            expect=item.expect,
                            raises=item.raises,
                            match=item.match,
                            setup=item.setup,
                            teardown=item.teardown,
                            target=item.target,
                            verify_return=item.verify_return,
                            verify_state=item.verify_state,
                            max_items=item.max_items,
                            timeout=min(item.timeout, timeout_override) if timeout_override else item.timeout,
                        )
                        if timeout_override
                        else item
                    )
                    outcomes.append(await _run_case_async(source_mod, meta, eff, class_factory))
                case Scenario():
                    eff_sc = (
                        Scenario(
                            name=item.name,
                            steps=item.steps,
                            target=item.target,
                            setup=item.setup,
                            teardown=item.teardown,
                            timeout=min(item.timeout, timeout_override) if timeout_override else item.timeout,
                        )
                        if timeout_override
                        else item
                    )
                    outcomes.append(await _run_scenario_async(source_mod, meta, eff_sc, class_factory))
        return outcomes

    return asyncio.run(_run_all())
