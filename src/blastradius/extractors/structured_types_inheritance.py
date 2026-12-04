"""Inheritance resolution for dataclass, TypedDict, and NamedTuple schemas.

Extraction records only fields declared directly on each class. This module
merges base-class fields into each schema (child declarations override base
fields by name) and drops imported TypedDict candidates whose base cannot be
confirmed as another TypedDict.
"""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import replace

from blastradius.extractors.models import StructuredFieldInfo, StructuredTypeInfo

BaseResolver = Callable[[str, str], str | None]
_DIRECT_TYPED_DICT_BASES: frozenset[str] = frozenset({
    "TypedDict",
    "typing.TypedDict",
    "typing_extensions.TypedDict",
})
_NON_TYPED_DICT_BASES: frozenset[str] = frozenset({
    "ABC",
    "BaseModel",
    "DeclarativeBase",
    "Generic",
    "Model",
    "NamedTuple",
    "Protocol",
    "SQLModel",
    "TypedDict",
    "object",
})


def _short_base_expr(base: ast.expr) -> str:
    return ast.unparse(base).rsplit(".", 1)[-1].split("[", 1)[0]


def _annotations_only(node: ast.ClassDef) -> bool:
    has_annotation = False
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign):
            has_annotation = True
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if isinstance(stmt.value.value, str):
                continue
        if isinstance(stmt, ast.Pass):
            continue
        return False
    return has_annotation


def typed_dict_class_ids(tree: ast.Module) -> set[int]:
    """Return class node ids that are direct or inherited TypedDicts."""
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    by_name = {node.name: node for node in classes}
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update((alias.asname or alias.name).split(".")[0] for alias in node.names)
    memo: dict[int, bool] = {}

    def is_typed_dict(node: ast.ClassDef, seen: frozenset[int]) -> bool:
        cached = memo.get(id(node))
        if cached is not None:
            return cached
        if any(_short_base_expr(base) == "TypedDict" for base in node.bases):
            memo[id(node)] = True
            return True
        if id(node) in seen:
            return False
        result = False
        for base in node.bases:
            short = _short_base_expr(base)
            local = by_name.get(short)
            if local is not None and is_typed_dict(local, seen | {id(node)}):
                result = True
                break
            if (
                short in imported
                and short not in _NON_TYPED_DICT_BASES
                and _annotations_only(node)
            ):
                result = True
                break
        memo[id(node)] = result
        return result

    return {id(node) for node in classes if is_typed_dict(node, frozenset())}


def _base_short(base: str) -> str:
    return base.rsplit(".", 1)[-1].split("[", 1)[0]


def _is_direct_typed_dict(st: StructuredTypeInfo) -> bool:
    if st.kind != "typed_dict":
        return False
    return not st.bases or any(_base_short(b) in _DIRECT_TYPED_DICT_BASES for b in st.bases)


def _merge_fields(
    symbol: str,
    types: dict[str, StructuredTypeInfo],
    resolve_base: BaseResolver,
    valid: Callable[[str, tuple[str, ...]], bool],
    fields_cache: dict[str, tuple[StructuredFieldInfo, ...]],
    stack: tuple[str, ...],
) -> tuple[StructuredFieldInfo, ...]:
    if symbol in fields_cache:
        return fields_cache[symbol]
    st = types.get(symbol)
    if st is None or symbol in stack:
        return ()
    merged: dict[str, StructuredFieldInfo] = {}
    order: list[str] = []
    for base_expr in st.bases:
        base_symbol = resolve_base(symbol, base_expr)
        if base_symbol is None or base_symbol == symbol:
            continue
        base_st = types.get(base_symbol)
        if base_st is None or base_st.kind != st.kind or not valid(base_symbol, stack):
            continue
        for field in _merge_fields(
            base_symbol, types, resolve_base, valid, fields_cache, (*stack, symbol)
        ):
            if field.name not in merged:
                order.append(field.name)
            merged[field.name] = field
    for field in st.fields:
        if field.name not in merged:
            order.append(field.name)
        merged[field.name] = field
    result = tuple(merged[name] for name in order)
    fields_cache[symbol] = result
    return result


def resolve_structured_inheritance(
    types: dict[str, StructuredTypeInfo],
    resolve_base: BaseResolver,
) -> dict[str, StructuredTypeInfo]:
    """Return schemas with effective (inherited + own) fields."""
    validity_cache: dict[str, bool] = {}

    def valid_typed_dict(symbol: str, stack: tuple[str, ...]) -> bool:
        if symbol in validity_cache:
            return validity_cache[symbol]
        st = types.get(symbol)
        if st is None or st.kind != "typed_dict":
            return False
        if _is_direct_typed_dict(st):
            validity_cache[symbol] = True
            return True
        if symbol in stack:
            return False
        result = any(
            valid_typed_dict(base_symbol, (*stack, symbol))
            for base_expr in st.bases
            if (base_symbol := resolve_base(symbol, base_expr)) is not None
        )
        validity_cache[symbol] = result
        return result

    def valid_any(symbol: str, stack: tuple[str, ...]) -> bool:
        st = types.get(symbol)
        if st is None:
            return False
        return st.kind != "typed_dict" or valid_typed_dict(symbol, stack)

    fields_cache: dict[str, tuple[StructuredFieldInfo, ...]] = {}
    resolved: dict[str, StructuredTypeInfo] = {}
    for symbol, st in types.items():
        if st.kind == "typed_dict" and not valid_typed_dict(symbol, ()):
            continue
        resolved[symbol] = replace(
            st,
            fields=_merge_fields(
                symbol, types, resolve_base, valid_any, fields_cache, ()
            ),
        )
    return resolved


def effective_types_for_file(
    types: tuple[StructuredTypeInfo, ...],
    mod_prefix: str,
) -> dict[str, StructuredTypeInfo]:
    """Merge same-file base fields without requiring repo-wide resolution."""
    types_by_symbol = {st.type_symbol: st for st in types}

    def resolve_base(_symbol: str, base_expr: str) -> str | None:
        short = _base_short(base_expr)
        local = f"{mod_prefix}.{short}"
        return local if local in types_by_symbol else None

    return resolve_structured_inheritance(types_by_symbol, resolve_base)
