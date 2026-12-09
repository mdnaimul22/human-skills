from __future__ import annotations
import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from .schema import GateCode, GateIssue

_FIXTURE_CLASS_PREFIXES: tuple[str, ...] = ("Fake", "Stub", "Mock", "Dummy")
_FIXTURE_FUNC_PREFIXES: tuple[str, ...] = ("fixture_", "make_", "build_")


@dataclass(frozen=True, slots=True)
class SymbolMeta:
    qualname: str
    class_name: Optional[str]
    func_name: str
    line: int
    is_async: bool
    is_property: bool
    is_classmethod: bool
    is_staticmethod: bool
    has_raise: bool
    returns_none: bool

    @property
    def kind(self) -> str:
        if self.is_property:
            return "property"
        if self.class_name is not None:
            return "async_method" if self.is_async else "method"
        return "async_function" if self.is_async else "function"


def validate_mirror_path(source_path: Path, spec_path: Path, project_root: Path) -> Optional[GateIssue]:
    root = project_root.resolve()
    src = source_path.resolve()
    spec = spec_path.resolve()
    src_root = root / "src"
    tests_root = root / "tests"
    if not src.is_relative_to(src_root):
        return GateIssue(
            code=GateCode.PATH_MISMATCH,
            symbol="<path>",
            message=f"Source file must live under src/: {source_path}",
        )
    expected_spec = tests_root / src.relative_to(src_root)
    if spec != expected_spec:
        return GateIssue(
            code=GateCode.PATH_MISMATCH,
            symbol="<path>",
            message=f"Mirror path mismatch: expected '{expected_spec.relative_to(root)}', got '{spec}'",
        )
    return None


def _is_protocol_class(node: ast.ClassDef) -> bool:
    for base in node.bases:
        match base:
            case ast.Name(id="Protocol"):
                return True
            case ast.Attribute(attr="Protocol"):
                return True
            case ast.Subscript(value=ast.Name(id="Protocol")):
                return True
            case ast.Subscript(value=ast.Attribute(attr="Protocol")):
                return True
    return False


def _is_stub_body(body: list[ast.stmt]) -> bool:
    if len(body) != 1:
        return False
    match body[0]:
        case ast.Expr(value=ast.Constant(value=val)) if val is Ellipsis:
            return True
        case ast.Pass():
            return True
    return False


def _decorator_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names: set[str] = set()
    for dec in node.decorator_list:
        match dec:
            case ast.Name(id=name):
                names.add(name)
            case ast.Attribute(attr=name):
                names.add(name)
    return names


def _body_has_raise(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for child in ast.walk(node):
        if type(child) is ast.Raise and child.exc is not None:
            return True
    return False


def _returns_none_annotation(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    match node.returns:
        case ast.Constant(value=None):
            return True
        case ast.Name(id="None"):
            return True
    return False


def _build_symbol_meta(
    node: ast.FunctionDef | ast.AsyncFunctionDef, class_name: Optional[str],
) -> SymbolMeta:
    decs = _decorator_names(node)
    qualname = f"{class_name}.{node.name}" if class_name is not None else node.name
    return SymbolMeta(
        qualname=qualname,
        class_name=class_name,
        func_name=node.name,
        line=node.lineno,
        is_async=type(node) is ast.AsyncFunctionDef,
        is_property="property" in decs,
        is_classmethod="classmethod" in decs,
        is_staticmethod="staticmethod" in decs,
        has_raise=_body_has_raise(node),
        returns_none=_returns_none_annotation(node),
    )


def extract_source_symbols(tree: ast.Module) -> tuple[dict[str, SymbolMeta], set[str]]:
    symbols: dict[str, SymbolMeta] = {}
    source_classes: set[str] = set()
    for node in tree.body:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                meta = _build_symbol_meta(node, None)
                symbols[meta.qualname] = meta
            case ast.ClassDef():
                if _is_protocol_class(node):
                    continue
                source_classes.add(node.name)
                for item in node.body:
                    match item:
                        case ast.FunctionDef() | ast.AsyncFunctionDef():
                            if item.name == "__init__":
                                continue
                            if _is_stub_body(item.body):
                                continue
                            meta = _build_symbol_meta(item, node.name)
                            symbols[meta.qualname] = meta
    return symbols, source_classes


def _is_fixture_class(name: str, source_classes: set[str]) -> bool:
    if name in source_classes:
        return False
    return name.startswith(_FIXTURE_CLASS_PREFIXES)


def _is_fixture_func(name: str, source_symbols: dict[str, SymbolMeta]) -> bool:
    if name in source_symbols:
        return False
    return name.startswith(_FIXTURE_FUNC_PREFIXES)


def extract_spec_symbols(
    tree: ast.Module,
    source_symbols: dict[str, SymbolMeta],
    source_classes: set[str],
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in tree.body:
        match node:
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                if _is_fixture_func(node.name, source_symbols):
                    continue
                found[node.name] = node
            case ast.ClassDef():
                if _is_fixture_class(node.name, source_classes):
                    continue
                for item in node.body:
                    match item:
                        case ast.FunctionDef() | ast.AsyncFunctionDef():
                            if item.name in ("factory", "__init__"):
                                continue
                            found[f"{node.name}.{item.name}"] = item
    return found


def _spec_returns_empty(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    returns = [n for n in ast.walk(node) if type(n) is ast.Return]
    if not returns:
        return True
    for ret in returns:
        match ret.value:
            case ast.List(elts=[]) | ast.Tuple(elts=[]) | ast.Constant(value=None):
                continue
            case _:
                return False
    return True


def _spec_has_silent_swallow(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for child in ast.walk(node):
        if type(child) is ast.ExceptHandler:
            if len(child.body) == 1 and type(child.body[0]) is ast.Pass:
                return True
    return False


def _call_target_name(call: ast.Call) -> Optional[str]:
    match call.func:
        case ast.Name(id=name):
            return name
        case ast.Attribute(attr=name):
            return name
    return None


def _spec_has_tautology_cheat(
    node: ast.FunctionDef | ast.AsyncFunctionDef, target_func_name: str,
) -> bool:
    for child in ast.walk(node):
        if type(child) is ast.keyword and child.arg == "expect":
            for inner in ast.walk(child.value):
                if type(inner) is ast.Call and _call_target_name(inner) == target_func_name:
                    return True
    return False


def _spec_uses_json_or_raises(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for child in ast.walk(node):
        if type(child) is ast.keyword and child.arg == "raises":
            match child.value:
                case ast.Constant(value=None):
                    continue
                case _:
                    return True
        if type(child) is ast.Call and _call_target_name(child) == "cases_from_json":
            return True
    return False


def run_ast_gate(
    source_path: Path,
    spec_path: Path,
    project_root: Path,
) -> tuple[list[GateIssue], dict[str, SymbolMeta], ast.Module]:
    issues: list[GateIssue] = []
    path_issue = validate_mirror_path(source_path, spec_path, project_root)
    if path_issue is not None:
        issues.append(path_issue)

    source_tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    spec_tree = ast.parse(spec_path.read_text(encoding="utf-8"), filename=str(spec_path))

    source_symbols, source_classes = extract_source_symbols(source_tree)
    spec_symbols = extract_spec_symbols(spec_tree, source_symbols, source_classes)

    for qualname, meta in source_symbols.items():
        if qualname not in spec_symbols:
            issues.append(
                GateIssue(
                    code=GateCode.MISSING_SPEC,
                    symbol=qualname,
                    message=f"Missing mirror spec def for '{qualname}' (defined at source line {meta.line})",
                    line=meta.line,
                )
            )

    for qualname, spec_node in spec_symbols.items():
        if qualname not in source_symbols:
            issues.append(
                GateIssue(
                    code=GateCode.ORPHAN_SPEC,
                    symbol=qualname,
                    message=f"Orphan spec def '{qualname}' does not exist in source file",
                    line=spec_node.lineno,
                )
            )
            continue

        meta = source_symbols[qualname]
        if _spec_returns_empty(spec_node):
            issues.append(
                GateIssue(
                    code=GateCode.EMPTY_SPEC,
                    symbol=qualname,
                    message=f"Spec def '{qualname}' returns no cases",
                    line=spec_node.lineno,
                )
            )
        if _spec_has_silent_swallow(spec_node):
            issues.append(
                GateIssue(
                    code=GateCode.SILENT_SWALLOW,
                    symbol=qualname,
                    message=f"Spec def '{qualname}' contains silent 'except: pass'",
                    line=spec_node.lineno,
                )
            )
        if _spec_has_tautology_cheat(spec_node, meta.func_name):
            issues.append(
                GateIssue(
                    code=GateCode.TAUTOLOGY_CHEAT,
                    symbol=qualname,
                    message=f"Spec def '{qualname}' computes expect= by calling '{meta.func_name}' directly",
                    line=spec_node.lineno,
                )
            )
        if meta.has_raise and not _spec_uses_json_or_raises(spec_node):
            issues.append(
                GateIssue(
                    code=GateCode.MISSING_ERROR_CASE,
                    symbol=qualname,
                    message=f"Source '{qualname}' raises an exception, but spec has no raises= case",
                    line=spec_node.lineno,
                )
            )

    return issues, source_symbols, source_tree
