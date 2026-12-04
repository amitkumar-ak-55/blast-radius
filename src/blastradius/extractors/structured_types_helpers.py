"""Pure helpers for the structured-types extractor (``@dataclass``, TypedDict, NamedTuple)."""

from __future__ import annotations

import ast

from blastradius.extractors.db_sql_helpers import ast_expr_name, ast_kw_node
from blastradius.extractors.models import StructuredFieldInfo

_DATACLASS_DECORATORS: frozenset[str] = frozenset({
    "dataclass",
    "attr.s",
    "attrs.define",
    "attrs.frozen",
    "attrs.mutable",
    "define",
    "frozen",
})
_SERIALIZE_CALLS: frozenset[str] = frozenset({
    "asdict",
    "astuple",
    "fields",
    "replace",
    "is_dataclass",
})


def _decorator_short(dec: ast.expr) -> tuple[str, ast.Call | None]:
    """Return the short decorator name and the call node (if decorated with a call)."""
    if isinstance(dec, ast.Call):
        name = ast_expr_name(dec.func) or ""
        return name.rsplit(".", 1)[-1], dec
    name = ast_expr_name(dec) or ""
    return name.rsplit(".", 1)[-1], None


def _kw_bool(call: ast.Call | None, name: str, default: bool) -> bool:
    """Read a boolean keyword from a decorator/call, falling back to ``default``."""
    if call is None:
        return default
    val = ast_kw_node(call, name)
    if isinstance(val, ast.Constant) and isinstance(val.value, bool):
        return val.value
    return default


def _is_classvar(ann: ast.expr) -> bool:
    """True when ``ann`` is ``ClassVar[...]`` or ``typing.ClassVar[...]``."""
    outer = ast_expr_name(ann.value) if isinstance(ann, ast.Subscript) else ast_expr_name(ann)
    return bool(outer and outer.rsplit(".", 1)[-1] == "ClassVar")


def _unwrap_typeddict_req(ann: ast.expr) -> tuple[bool | None, str]:
    """Return ``(explicit_required_or_none, unparsed_annotation)`` for a TypedDict field."""
    ann_str = ast.unparse(ann)
    if isinstance(ann, ast.Subscript):
        outer = ast_expr_name(ann.value)
        short = outer.rsplit(".", 1)[-1] if outer else ""
        if short == "NotRequired":
            return False, ann_str
        if short == "Required":
            return True, ann_str
    return None, ann_str


def _parse_dataclass_field(
    stmt: ast.AnnAssign,
    class_kw_only: bool,
) -> StructuredFieldInfo | None:
    """Parse a dataclass annotated assignment into a :class:`StructuredFieldInfo`."""
    if not isinstance(stmt.target, ast.Name):
        return None
    if _is_classvar(stmt.annotation):
        return None
    has_default = False
    kw_only = class_kw_only
    if stmt.value is not None:
        if isinstance(stmt.value, ast.Call):
            fn_name = ast_expr_name(stmt.value.func) or ""
            if fn_name.rsplit(".", 1)[-1] == "field":
                has_default = (
                    ast_kw_node(stmt.value, "default") is not None
                    or ast_kw_node(stmt.value, "default_factory") is not None
                )
                kw_only = _kw_bool(stmt.value, "kw_only", class_kw_only)
            else:
                has_default = True
        else:
            has_default = True
    return StructuredFieldInfo(
        name=stmt.target.id,
        annotation=ast.unparse(stmt.annotation),
        has_default=has_default,
        kw_only=kw_only,
        required=not has_default,
        line=stmt.lineno,
    )
