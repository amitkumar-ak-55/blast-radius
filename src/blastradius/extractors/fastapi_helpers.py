"""Pure AST helpers for FastAPI Depends, routers, and Pydantic field parsing."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.models import (
    AttrAccessRef,
    DependsRef,
    FactoryReturn,
    MountHelperCall,
    MountHelperDef,
    PydanticFieldInfo,
    PydanticModelInfo,
    RouteDeclaration,
    RouterInit,
    RouterMount,
)

if TYPE_CHECKING:
    from blastradius.indexer import FileFacts

ModuleResolver = Callable[[str, str], str | None]

HTTP_METHODS: frozenset[str] = frozenset({
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
})
ROUTE_METHODS: frozenset[str] = HTTP_METHODS | frozenset({"api_route", "route"})
DI_WRAPPERS: frozenset[str] = frozenset({"Depends", "Security"})


@dataclass(frozen=True)
class FastApiExtraction:
    """Pure extraction bundle returned by :func:`extract_fastapi_pydantic`."""

    depends_refs: tuple[DependsRef, ...]
    router_inits: tuple[RouterInit, ...]
    router_mounts: tuple[RouterMount, ...]
    route_declarations: tuple[RouteDeclaration, ...]
    factory_returns: tuple[FactoryReturn, ...]
    pydantic_models: tuple[PydanticModelInfo, ...]
    attr_accesses: tuple[AttrAccessRef, ...]
    mount_helpers: tuple[MountHelperDef, ...] = ()
    mount_helper_calls: tuple[MountHelperCall, ...] = ()


def _expr_name(node: ast.expr) -> str | None:
    """Return dotted identifier name for Name or Attribute chains."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def _short_call_name(node: ast.expr) -> str:
    """Return the final identifier of a callee expression, or '' if non-named."""
    name = _expr_name(node)
    if not name:
        return ""
    return name.rsplit(".", 1)[-1]


def _const_str(node: ast.expr | None) -> str | None:
    """Extract stripped string literal from an AST Constant node."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip()
    return None


def _kw_value(call: ast.Call, name: str) -> ast.expr | None:
    """Find a keyword argument expression by name on an ast.Call."""
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _extract_di_from_call(
    call: ast.Call,
    caller_symbol: str,
    source_kind: str,
) -> DependsRef | None:
    """Extract a Depends(...) or Security(...) call into a DependsRef."""
    short = _short_call_name(call.func)
    if short not in DI_WRAPPERS:
        return None
    target_node = call.args[0] if call.args else _kw_value(call, "dependency")
    if target_node is None:
        return None
    if isinstance(target_node, ast.Call):
        target_expr = _expr_name(target_node.func)
        if not target_expr:
            return None
        return DependsRef(
            caller_symbol=caller_symbol,
            target_expr=target_expr,
            is_factory_call=True,
            line=call.lineno,
            source_kind=source_kind,
        )
    target_expr = _expr_name(target_node)
    if not target_expr:
        return None
    return DependsRef(
        caller_symbol=caller_symbol,
        target_expr=target_expr,
        is_factory_call=False,
        line=call.lineno,
        source_kind=source_kind,
    )


def _extract_dependencies_kw(
    call: ast.Call,
    caller_symbol: str,
    source_kind: str,
) -> list[DependsRef]:
    """Extract Depends/Security entries inside a `dependencies=[...]` keyword list."""
    dep_expr = _kw_value(call, "dependencies")
    if not isinstance(dep_expr, (ast.List, ast.Tuple, ast.Set)):
        return []
    refs: list[DependsRef] = []
    for elt in dep_expr.elts:
        if isinstance(elt, ast.Call):
            ref = _extract_di_from_call(elt, caller_symbol, source_kind)
            if ref is not None:
                refs.append(ref)
    return refs


def _extract_annotated_base(annotation: ast.expr) -> str:
    """Return the underlying type name from `Annotated[T, ...]` if present."""
    if isinstance(annotation, ast.Subscript):
        outer = _short_call_name(annotation.value)
        if outer == "Annotated" and isinstance(annotation.slice, ast.Tuple):
            if annotation.slice.elts:
                return _expr_name(annotation.slice.elts[0]) or ""
    return _expr_name(annotation) or ""


def _extract_annotated_depends(
    annotation: ast.expr,
    caller_symbol: str,
) -> list[DependsRef]:
    """Extract Depends/Security markers embedded inside `Annotated[T, Depends(...)]`."""
    if not isinstance(annotation, ast.Subscript):
        return []
    if _short_call_name(annotation.value) != "Annotated":
        return []
    if not isinstance(annotation.slice, ast.Tuple):
        return []
    refs: list[DependsRef] = []
    for item in annotation.slice.elts[1:]:
        if isinstance(item, ast.Call):
            ref = _extract_di_from_call(item, caller_symbol, "annotated")
            if ref is not None:
                refs.append(ref)
    return refs


def _snippet(lines: list[str], line_num: int) -> str:
    """Return a 2-line code snippet starting at 1-based line_num."""
    if not lines or line_num < 1 or line_num > len(lines):
        return ""
    end = min(len(lines), line_num + 1)
    return "\n".join(lines[line_num - 1 : end])


def _parse_pydantic_field(stmt: ast.AnnAssign) -> PydanticFieldInfo | None:
    """Parse an annotated attribute assignment inside a class into PydanticFieldInfo."""
    if not isinstance(stmt.target, ast.Name):
        return None
    fname = stmt.target.id
    if fname in ("model_config", "Config") or fname.startswith("_"):
        return None
    ann = ast.unparse(stmt.annotation)
    has_default = False
    alias = ""

    val = stmt.value
    if val is not None:
        if isinstance(val, ast.Call) and _short_call_name(val.func) == "Field":
            alias_expr = _kw_value(val, "alias") or _kw_value(val, "validation_alias")
            alias = _const_str(alias_expr) or ""
            default_kw = _kw_value(val, "default")
            default_factory_kw = _kw_value(val, "default_factory")
            if default_factory_kw is not None:
                has_default = True
            elif default_kw is not None:
                has_default = not (
                    isinstance(default_kw, ast.Constant) and default_kw.value is Ellipsis
                )
            elif val.args:
                first = val.args[0]
                has_default = not (
                    isinstance(first, ast.Constant) and first.value is Ellipsis
                )
            else:
                has_default = False
        else:
            has_default = True

    return PydanticFieldInfo(
        name=fname,
        annotation=ann,
        has_default=has_default,
        alias=alias,
        line=stmt.lineno,
    )


def _has_from_attributes_true(stmt: ast.stmt) -> bool:
    """Check model_config = ConfigDict(from_attributes=True) or Config.from_attributes."""
    if isinstance(stmt, ast.Assign):
        if not any(isinstance(t, ast.Name) and t.id == "model_config" for t in stmt.targets):
            return False
        if isinstance(stmt.value, ast.Call) and _short_call_name(stmt.value.func) == "ConfigDict":
            fa = _kw_value(stmt.value, "from_attributes")
            return isinstance(fa, ast.Constant) and fa.value is True
        if isinstance(stmt.value, ast.Dict):
            for k, v in zip(stmt.value.keys, stmt.value.values, strict=False):
                if (
                    _const_str(k) == "from_attributes"
                    and isinstance(v, ast.Constant)
                    and v.value is True
                ):
                    return True
    elif isinstance(stmt, ast.ClassDef) and stmt.name == "Config":
        for sub in stmt.body:
            if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Constant):
                if sub.value.value is True and any(
                    isinstance(t, ast.Name) and t.id in ("from_attributes", "orm_mode")
                    for t in sub.targets
                ):
                    return True
    return False


def _join_url_paths(*parts: str) -> str:
    """Join URL route prefixes cleanly into a normalized path starting with '/'."""
    cleaned = [p.strip("/") for p in parts if p and p.strip("/")]
    if not cleaned:
        return "/"
    return "/" + "/".join(cleaned)


@dataclass(frozen=True)
class RouterVarIndex:
    """Per-file assignment and router-init variables, built once per resolution pass."""

    assignments_by_file: dict[str, frozenset[str]]
    inits_by_file: dict[str, frozenset[str]]

    @classmethod
    def build(cls, file_facts: dict[str, FileFacts]) -> RouterVarIndex:
        return cls(
            assignments_by_file={
                f: frozenset(a.name for a in ff.assignments)
                for f, ff in file_facts.items()
            },
            inits_by_file={
                f: frozenset(ri.var_name for ri in ff.router_inits)
                for f, ff in file_facts.items()
            },
        )

    def has_var(self, target_file: str, var_name: str) -> bool:
        return (
            var_name in self.inits_by_file.get(target_file, ())
            or var_name in self.assignments_by_file.get(target_file, ())
        )


def _resolve_router_ref(
    expr: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
    module_index: dict[str, str],
    resolve_rel_mod: ModuleResolver,
    resolve_module: Callable[[str, str], str | None] | None = None,
    index: RouterVarIndex | None = None,
) -> tuple[str, str] | None:
    """Resolve a router expression (local var, imported alias, or mod.router) to (file, var)."""
    facts = file_facts.get(from_file)
    if facts is None:
        return None
    var_index = index if index is not None else RouterVarIndex.build(file_facts)

    def _has_var(target_file: str, var_name: str) -> bool:
        return var_index.has_var(target_file, var_name)

    def _lookup_mod(mod_name: str) -> str | None:
        if resolve_module is not None:
            hit = resolve_module(from_file, mod_name)
            if hit is not None:
                return hit
        return module_index.get(mod_name)

    if "." not in expr:
        if _has_var(from_file, expr):
            return (from_file, expr)
        fmap = import_map.get(from_file, {})
        if expr in fmap:
            tgt_qn, tgt_file = fmap[expr]
            return (tgt_file, tgt_qn.rsplit(".", 1)[-1])
        for imp in facts.imports:
            if not imp.is_from:
                continue
            res_mod = resolve_rel_mod(from_file, imp.module)
            tgt_file_opt = _lookup_mod(res_mod) if res_mod else None
            if tgt_file_opt is not None:
                for orig, alias in imp.names:
                    local = alias or orig
                    if local == expr and _has_var(tgt_file_opt, orig):
                        return (tgt_file_opt, orig)
        return None

    head, tail = expr.rsplit(".", 1)
    fmap = import_map.get(from_file, {})
    if head in fmap:
        _, tgt_file = fmap[head]
        if _has_var(tgt_file, tail):
            return (tgt_file, tail)
    tgt_head = _lookup_mod(head)
    if tgt_head is not None and _has_var(tgt_head, tail):
        return (tgt_head, tail)
    for imp in facts.imports:
        if not imp.is_from:
            continue
        res_mod = resolve_rel_mod(from_file, imp.module)
        if res_mod is not None:
            cand_mod = (
                f"{res_mod}.{head}"
                if res_mod and not res_mod.endswith(f".{head}")
                else (res_mod or head)
            )
            for orig, alias in imp.names:
                local = alias or orig
                if local == head:
                    sub_mod = f"{res_mod}.{orig}" if res_mod else orig
                    tgt_sub = _lookup_mod(sub_mod)
                    if tgt_sub is not None and _has_var(tgt_sub, tail):
                        return (tgt_sub, tail)
            tgt_cand = _lookup_mod(cand_mod)
            if tgt_cand is not None and _has_var(tgt_cand, tail):
                return (tgt_cand, tail)
        elif imp.module == ".":
            for orig, alias in imp.names:
                if (alias or orig) == head:
                    tgt_orig = _lookup_mod(orig)
                    if tgt_orig is not None and _has_var(tgt_orig, tail):
                        return (tgt_orig, tail)
    return None
