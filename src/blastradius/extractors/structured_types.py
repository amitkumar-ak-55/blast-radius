"""Pure Python AST extractor for @dataclass, TypedDict, NamedTuple, and usages."""

from __future__ import annotations

import ast
from dataclasses import dataclass

from blastradius.extractors.db_sql_helpers import ast_const_str, ast_expr_name
from blastradius.extractors.models import (
    StructuredFieldInfo,
    StructuredTypeInfo,
    StructuredTypeUsage,
)
from blastradius.extractors.structured_types_helpers import (
    _DATACLASS_DECORATORS,
    _SERIALIZE_CALLS,
    _decorator_short,
    _kw_bool,
    _parse_dataclass_field,
    _unwrap_typeddict_req,
)
from blastradius.extractors.structured_types_inheritance import typed_dict_class_ids


@dataclass(frozen=True)
class StructuredTypesExtraction:
    """Extraction bundle returned by :func:`extract_structured_types`."""

    structured_types: tuple[StructuredTypeInfo, ...] = ()
    structured_usages: tuple[StructuredTypeUsage, ...] = ()


class _StructuredTypeVisitor(ast.NodeVisitor):
    """AST visitor collecting dataclass/TypedDict/NamedTuple schemas and usages."""

    def __init__(
        self,
        file_posix: str,
        mod_prefix: str,
        typed_dict_class_ids: set[int] | None = None,
    ) -> None:
        self.file = file_posix
        self._mod_prefix = mod_prefix
        self._typed_dict_class_ids = typed_dict_class_ids or set()
        self._scope_stack: list[str] = []
        self._kind_stack: list[str] = []
        self._local_types_stack: list[dict[str, str]] = [{}]
        self.types: list[StructuredTypeInfo] = []
        self.usages: list[StructuredTypeUsage] = []

    @property
    def _current_scope(self) -> str:
        return ".".join(self._scope_stack)

    def _qualify(self, name: str) -> str:
        if self._scope_stack:
            parent_kind = self._kind_stack[-1] if self._kind_stack else None
            if parent_kind in ("function", "method"):
                return f"{self._mod_prefix}.{'.'.join(self._scope_stack)}.<locals>.{name}"
            return f"{self._mod_prefix}.{'.'.join(self._scope_stack)}.{name}"
        return f"{self._mod_prefix}.{name}"

    def _add_usage(
        self,
        target_expr: str,
        usage_kind: str,
        line: int,
        positional_arg_count: int = 0,
    ) -> None:
        self.usages.append(
            StructuredTypeUsage(
                target_expr=target_expr,
                usage_kind=usage_kind,
                enclosing_function=self._current_scope,
                file=self.file,
                line=line,
                positional_arg_count=positional_arg_count,
            )
        )

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qname = self._qualify(node.name)
        bases = tuple(ast.unparse(b) for b in node.bases)
        base_shorts = {b.rsplit(".", 1)[-1].split("[", 1)[0] for b in bases}

        dc_call: ast.Call | None = None
        is_dc = False
        dc_frozen = False
        for dec in node.decorator_list:
            short, call = _decorator_short(dec)
            full = ast_expr_name(dec.func if isinstance(dec, ast.Call) else dec) or ""
            if short in _DATACLASS_DECORATORS or full in _DATACLASS_DECORATORS:
                is_dc = True
                dc_call = call
                if short == "frozen" or full == "attrs.frozen":
                    dc_frozen = True

        if is_dc:
            class_kw_only = _kw_bool(dc_call, "kw_only", False)
            dc_frozen = _kw_bool(dc_call, "frozen", dc_frozen)
            fields: list[StructuredFieldInfo] = []
            seen_kw_only = class_kw_only
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    ann_name = ast_expr_name(stmt.annotation) or ""
                    if ann_name.rsplit(".", 1)[-1] == "KW_ONLY":
                        seen_kw_only = True
                        continue
                    finfo = _parse_dataclass_field(stmt, seen_kw_only)
                    if finfo is not None:
                        fields.append(finfo)
            self.types.append(
                StructuredTypeInfo(
                    type_symbol=qname,
                    kind="dataclass",
                    bases=bases,
                    fields=tuple(fields),
                    frozen=dc_frozen,
                    kw_only=class_kw_only,
                    total=True,
                )
            )
        elif id(node) in self._typed_dict_class_ids:
            total = True
            for kw in node.keywords:
                if kw.arg == "total" and isinstance(kw.value, ast.Constant):
                    if isinstance(kw.value.value, bool):
                        total = kw.value.value
            td_fields: list[StructuredFieldInfo] = []
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    explicit_req, ann_str = _unwrap_typeddict_req(stmt.annotation)
                    req = total if explicit_req is None else explicit_req
                    td_fields.append(
                        StructuredFieldInfo(
                            name=stmt.target.id,
                            annotation=ann_str,
                            has_default=not req,
                            kw_only=False,
                            required=req,
                            line=stmt.lineno,
                        )
                    )
            self.types.append(
                StructuredTypeInfo(
                    type_symbol=qname,
                    kind="typed_dict",
                    bases=bases,
                    fields=tuple(td_fields),
                    frozen=False,
                    kw_only=False,
                    total=total,
                )
            )
        elif "NamedTuple" in base_shorts:
            nt_fields: list[StructuredFieldInfo] = []
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    has_def = stmt.value is not None
                    nt_fields.append(
                        StructuredFieldInfo(
                            name=stmt.target.id,
                            annotation=ast.unparse(stmt.annotation),
                            has_default=has_def,
                            kw_only=False,
                            required=not has_def,
                            line=stmt.lineno,
                        )
                    )
            self.types.append(
                StructuredTypeInfo(
                    type_symbol=qname,
                    kind="named_tuple",
                    bases=bases,
                    fields=tuple(nt_fields),
                    frozen=True,
                    kw_only=False,
                    total=True,
                )
            )

        for base_expr in node.bases:
            bname = ast_expr_name(base_expr)
            if bname and bname not in ("TypedDict", "NamedTuple", "object"):
                self._add_usage(bname, "subclass", node.lineno)

        pushed_locals = bool(self._kind_stack and self._kind_stack[-1] in ("function", "method"))
        if pushed_locals:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append("class")
        self._local_types_stack.append({})
        for stmt in node.body:
            self.visit(stmt)
        self._local_types_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed_locals:
            self._scope_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        enclosing_kind = self._kind_stack[-1] if self._kind_stack else None
        kind = "method" if enclosing_kind == "class" else "function"
        pushed = enclosing_kind in ("function", "method")
        if pushed:
            self._scope_stack.append("<locals>")
        self._scope_stack.append(node.name)
        self._kind_stack.append(kind)
        local_types: dict[str, str] = {}
        for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if arg.annotation is not None:
                ann = ast_expr_name(arg.annotation)
                if ann:
                    local_types[arg.arg] = ann
        self._local_types_stack.append(local_types)
        for stmt in node.body:
            self.visit(stmt)
        self._local_types_stack.pop()
        self._kind_stack.pop()
        self._scope_stack.pop()
        if pushed:
            self._scope_stack.pop()

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            ann = ast_expr_name(node.annotation)
            if ann:
                self._local_types_stack[-1][node.target.id] = ann
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            callee = ast_expr_name(node.value.func)
            if callee:
                short = callee.rsplit(".", 1)[-1]
                if (
                    short in ("TypedDict", "namedtuple", "NamedTuple")
                    and len(node.value.args) >= 2
                ):
                    self._record_functional_type(node, short, node.value)
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name):
                        self._local_types_stack[-1][tgt.id] = callee
        elif isinstance(node.value, ast.Name):
            recv_type = self._local_types_stack[-1].get(node.value.id, "")
            if recv_type and any(isinstance(t, (ast.Tuple, ast.List)) for t in node.targets):
                self._add_usage(recv_type, "unpack_or_serialize", node.lineno)
        self.generic_visit(node)

    def _record_functional_type(self, node: ast.Assign, short: str, call: ast.Call) -> None:
        kind = "typed_dict" if short == "TypedDict" else "named_tuple"
        total = _kw_bool(call, "total", True)
        fields: list[StructuredFieldInfo] = []
        spec = call.args[1]
        if isinstance(spec, ast.Dict):
            for k_node, v_node in zip(spec.keys, spec.values, strict=False):
                if k_node is not None:
                    k_str = ast_const_str(k_node)
                    if k_str:
                        req, ann_str = _unwrap_typeddict_req(v_node)
                        is_req = total if req is None else req
                        fields.append(
                            StructuredFieldInfo(
                                name=k_str,
                                annotation=ann_str,
                                has_default=not is_req,
                                kw_only=False,
                                required=is_req,
                                line=node.lineno,
                            )
                        )
        elif isinstance(spec, (ast.List, ast.Tuple)):
            for elt in spec.elts:
                f_name = ast_const_str(elt)
                f_ann = ""
                if f_name is None and isinstance(elt, ast.Tuple) and elt.elts:
                    f_name = ast_const_str(elt.elts[0])
                    if len(elt.elts) > 1:
                        f_ann = ast.unparse(elt.elts[1])
                if f_name:
                    fields.append(
                        StructuredFieldInfo(
                            name=f_name,
                            annotation=f_ann,
                            has_default=False,
                            kw_only=False,
                            required=True,
                            line=node.lineno,
                        )
                    )
        for tgt in node.targets:
            if isinstance(tgt, ast.Name):
                self.types.append(
                    StructuredTypeInfo(
                        type_symbol=self._qualify(tgt.id),
                        kind=kind,
                        bases=(),
                        fields=tuple(fields),
                        frozen=(kind == "named_tuple"),
                        kw_only=False,
                        total=total,
                    )
                )

    def visit_Dict(self, node: ast.Dict) -> None:
        for k_node, v_node in zip(node.keys, node.values, strict=False):
            if k_node is None and isinstance(v_node, ast.Name):
                recv = self._local_types_stack[-1].get(v_node.id, "")
                if recv:
                    self._add_usage(recv, "unpack_or_serialize", node.lineno)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        callee = ast_expr_name(node.func)
        if callee:
            short = callee.rsplit(".", 1)[-1]
            if short in _SERIALIZE_CALLS and node.args:
                arg0 = node.args[0]
                if isinstance(arg0, ast.Name):
                    recv = self._local_types_stack[-1].get(arg0.id, arg0.id)
                    self._add_usage(recv, "unpack_or_serialize", node.lineno)
            elif short[:1].isupper():
                has_kw_spread = any(kw.arg is None for kw in node.keywords)
                ukind = "unpack_or_serialize" if has_kw_spread else "instantiate"
                self._add_usage(callee, ukind, node.lineno, positional_arg_count=len(node.args))
        self.generic_visit(node)


def extract_structured_types(
    tree: ast.Module,
    file_posix: str,
    mod_prefix: str,
) -> StructuredTypesExtraction:
    """Extract @dataclass, TypedDict, NamedTuple schemas and consumer usages."""
    visitor = _StructuredTypeVisitor(
        file_posix=file_posix,
        mod_prefix=mod_prefix,
        typed_dict_class_ids=typed_dict_class_ids(tree),
    )
    visitor.visit(tree)
    return StructuredTypesExtraction(
        structured_types=tuple(visitor.types),
        structured_usages=tuple(visitor.usages),
    )
