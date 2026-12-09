from __future__ import annotations
import ast
from collections.abc import Callable
import copy
import signal
from types import FrameType, ModuleType
from typing import Optional
from .ast_gate import SymbolMeta
from .runner import execute_symbol_items
from .schema import Case, CaseStatus, MutantOutcome, Scenario

_MAX_MUTANTS_PER_SYMBOL = 8
_MUTANT_TIMEOUT_OVERRIDE_SEC = 10.0
_MUTANT_HARD_TIMEOUT_SEC = 12.0


class _MutantWatchdogTimeout(BaseException):
    pass


def _watchdog_handler(_signum: int, _frame: Optional[FrameType]) -> None:
    raise _MutantWatchdogTimeout("Mutant exceeded hard CPU/wall timeout")


def _find_source_func_node(
    source_tree: ast.Module, meta: SymbolMeta,
) -> Optional[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in source_tree.body:
        if meta.class_name is None:
            match node:
                case ast.FunctionDef(name=n) | ast.AsyncFunctionDef(name=n) if n == meta.func_name:
                    return node
        else:
            match node:
                case ast.ClassDef(name=cn) if cn == meta.class_name:
                    for item in node.body:
                        match item:
                            case ast.FunctionDef(name=n) | ast.AsyncFunctionDef(name=n) if n == meta.func_name:
                                return item
    return None


def _has_future_annotations(source_tree: ast.Module) -> bool:
    for node in source_tree.body:
        match node:
            case ast.ImportFrom(module="__future__", names=aliases):
                if any(a.name == "annotations" for a in aliases):
                    return True
    return False


def _is_null_guard_and(node: ast.BoolOp) -> bool:
    if type(node.op) is not ast.And or len(node.values) < 2:
        return False
    first = node.values[0]
    match first:
        case ast.Compare(left=ast.Name(id=var_name), ops=[ast.IsNot()], comparators=[ast.Constant(value=None)]):
            for other in node.values[1:]:
                for child in ast.walk(other):
                    if type(child) is ast.Name and child.id == var_name:
                        return True
    return False


def _is_skipped_node(node: ast.AST) -> bool:
    match node:
        case ast.Expr(value=ast.Call(func=ast.Attribute(value=ast.Name(id="logger")))):
            return True
        case ast.keyword(arg="return_exceptions"):
            return True
        case ast.If(body=body, orelse=orelse):
            return bool(body) and all(_is_skipped_node(s) for s in body) and all(_is_skipped_node(s) for s in orelse)
    return False


def _is_log_only_break_guard(node: ast.AST, parent_map: dict[int, ast.AST]) -> bool:
    cur: Optional[ast.AST] = node
    if_node: Optional[ast.If] = None
    while cur is not None:
        if type(cur) is ast.If:
            if_node = cur
            break
        cur = parent_map.get(id(cur))
    if if_node is None or len(if_node.body) != 1 or type(if_node.body[0]) is not ast.Break:
        return False
    handler = parent_map.get(id(if_node))
    if type(handler) is not ast.ExceptHandler:
        return False
    remaining = [stmt for stmt in handler.body if stmt is not if_node]
    return bool(remaining) and all(_is_skipped_node(stmt) for stmt in remaining)


def _collect_mutations(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[tuple[int, str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    mutants: list[tuple[int, str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
    parent_map: dict[int, ast.AST] = {}
    for parent in ast.walk(func_node):
        for child in ast.iter_child_nodes(parent):
            parent_map[id(child)] = parent

    def _walk_skip_logger(root: ast.AST) -> list[ast.AST]:
        nodes: list[ast.AST] = []
        stack: list[ast.AST] = [root]
        while stack:
            cur = stack.pop()
            if _is_skipped_node(cur):
                continue
            nodes.append(cur)
            for child in reversed(list(ast.iter_child_nodes(cur))):
                stack.append(child)
        return nodes

    orig_nodes = _walk_skip_logger(func_node)

    def _add_mutant(node_idx: int, desc: str, mutator_fn: Callable[[ast.AST], None]) -> None:
        if len(mutants) >= _MAX_MUTANTS_PER_SYMBOL:
            return
        cloned = copy.deepcopy(func_node)
        cloned_nodes = _walk_skip_logger(cloned)
        if node_idx >= len(cloned_nodes):
            return
        target = cloned_nodes[node_idx]
        line = int(getattr(target, "lineno", func_node.lineno))
        mutator_fn(target)
        ast.fix_missing_locations(cloned)
        mutants.append((line, desc, cloned))

    for idx, node in enumerate(orig_nodes):
        if len(mutants) >= _MAX_MUTANTS_PER_SYMBOL:
            break
        match node:
            case ast.Compare(ops=[ast.Eq()]):
                _add_mutant(idx, "== -> !=", lambda n: setattr(n, "ops", [ast.NotEq()]))
            case ast.Compare(ops=[ast.NotEq()]):
                _add_mutant(idx, "!= -> ==", lambda n: setattr(n, "ops", [ast.Eq()]))
            case ast.Compare(ops=[ast.Lt()]):
                _add_mutant(idx, "< -> <=", lambda n: setattr(n, "ops", [ast.LtE()]))
            case ast.Compare(ops=[ast.LtE()]):
                _add_mutant(idx, "<= -> <", lambda n: setattr(n, "ops", [ast.Lt()]))
            case ast.Compare(ops=[ast.Gt()]):
                _add_mutant(idx, "> -> >=", lambda n: setattr(n, "ops", [ast.GtE()]))
            case ast.Compare(ops=[ast.GtE()]):
                _add_mutant(idx, ">= -> >", lambda n: setattr(n, "ops", [ast.Gt()]))
            case ast.Compare(ops=[ast.In()]):
                _add_mutant(idx, "in -> not in", lambda n: setattr(n, "ops", [ast.NotIn()]))
            case ast.Compare(ops=[ast.NotIn()]):
                _add_mutant(idx, "not in -> in", lambda n: setattr(n, "ops", [ast.In()]))
            case ast.Compare(ops=[ast.Is()]):
                _add_mutant(idx, "is -> is not", lambda n: setattr(n, "ops", [ast.IsNot()]))
            case ast.Compare(ops=[ast.IsNot()]):
                _add_mutant(idx, "is not -> is", lambda n: setattr(n, "ops", [ast.Is()]))
            case ast.BoolOp(op=ast.And()) if not _is_null_guard_and(node):
                _add_mutant(idx, "and -> or", lambda n: setattr(n, "op", ast.Or()))
            case ast.BoolOp(op=ast.Or()) if not _is_log_only_break_guard(node, parent_map):
                _add_mutant(idx, "or -> and", lambda n: setattr(n, "op", ast.And()))
            case ast.Constant(value=True):
                _add_mutant(idx, "True -> False", lambda n: setattr(n, "value", False))
            case ast.Constant(value=False):
                _add_mutant(idx, "False -> True", lambda n: setattr(n, "value", True))
            case ast.Return(value=val) if val is not None and not (type(val) is ast.Constant and val.value is None):
                _add_mutant(idx, "return <val> -> return None", lambda n: setattr(n, "value", ast.Constant(value=None)))

    return mutants


def _compile_mutated_func(
    source_mod: ModuleType,
    mutated_node: ast.FunctionDef | ast.AsyncFunctionDef,
    use_future_annotations: bool,
    owner_cls: Optional[type[object]] = None,
) -> object:
    clean_node = copy.deepcopy(mutated_node)
    clean_node.decorator_list = []
    orig_name = clean_node.name
    temp_name = "__eval_mutant_factory__"
    body: list[ast.stmt] = []
    if use_future_annotations:
        body.append(ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0))

    if owner_cls is not None:
        factory_node = ast.FunctionDef(
            name=temp_name,
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg="__class__")],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=[clean_node, ast.Return(value=ast.Name(id=orig_name, ctx=ast.Load()))],
            decorator_list=[],
        )
        body.append(factory_node)
    else:
        clean_node.name = temp_name
        body.append(clean_node)

    mod_ast = ast.Module(body=body, type_ignores=[])
    ast.fix_missing_locations(mod_ast)
    ns = source_mod.__dict__
    exec(compile(mod_ast, f"<mutant:{orig_name}>", "exec"), ns)
    compiled = ns.pop(temp_name)
    if owner_cls is not None and callable(compiled):
        return compiled(owner_cls)
    compiled.__name__ = orig_name
    return compiled


def _wrap_descriptor(fn: object, meta: SymbolMeta) -> object:
    if meta.is_property and callable(fn):
        return property(fn)
    if meta.is_classmethod and callable(fn):
        return classmethod(fn)
    if meta.is_staticmethod and callable(fn):
        return staticmethod(fn)
    return fn


def run_symbol_mutations(
    source_mod: ModuleType,
    source_tree: ast.Module,
    meta: SymbolMeta,
    items_loader: Callable[[], tuple[list[Case | Scenario], Optional[Callable[[], object]]]],
) -> list[MutantOutcome]:
    func_node = _find_source_func_node(source_tree, meta)
    if func_node is None:
        return []
    use_future = _has_future_annotations(source_tree)
    mutations = _collect_mutations(func_node)
    if not mutations:
        return []

    owner_cls: Optional[type[object]] = (
        source_mod.__dict__[meta.class_name] if meta.class_name is not None else None
    )
    outcomes: list[MutantOutcome] = []
    for line, desc, mutated_ast in mutations:
        try:
            mutated_fn = _compile_mutated_func(source_mod, mutated_ast, use_future, owner_cls=owner_cls)
        except Exception:
            continue

        fresh_items, fresh_factory = items_loader()
        prev_handler = signal.signal(signal.SIGALRM, _watchdog_handler)
        signal.setitimer(signal.ITIMER_REAL, _MUTANT_HARD_TIMEOUT_SEC)
        killed = False
        try:
            if meta.class_name is not None:
                real_cls = source_mod.__dict__[meta.class_name]
                original = real_cls.__dict__[meta.func_name]
                setattr(real_cls, meta.func_name, _wrap_descriptor(mutated_fn, meta))
                try:
                    results = execute_symbol_items(
                        source_mod, meta, fresh_items, fresh_factory, timeout_override=_MUTANT_TIMEOUT_OVERRIDE_SEC,
                    )
                    killed = any(r.status != CaseStatus.PASS for r in results)
                finally:
                    setattr(real_cls, meta.func_name, original)
            else:
                original = source_mod.__dict__[meta.func_name]
                source_mod.__dict__[meta.func_name] = mutated_fn
                try:
                    results = execute_symbol_items(
                        source_mod, meta, fresh_items, fresh_factory, timeout_override=_MUTANT_TIMEOUT_OVERRIDE_SEC,
                    )
                    killed = any(r.status != CaseStatus.PASS for r in results)
                finally:
                    source_mod.__dict__[meta.func_name] = original
        except _MutantWatchdogTimeout:
            killed = True
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, prev_handler)

        outcomes.append(MutantOutcome(symbol=meta.qualname, line=line, mutation=desc, killed=killed))

    return outcomes
