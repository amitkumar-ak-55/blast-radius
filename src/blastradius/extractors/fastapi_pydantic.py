"""Pure AST extractor for FastAPI routers, Depends/factories, and Pydantic models."""

from __future__ import annotations

import ast

from blastradius.extractors.fastapi_helpers import (
    HTTP_METHODS as _HTTP_METHODS,
    ROUTE_METHODS as _ROUTE_METHODS,
    FastApiExtraction,
    _const_str,
    _expr_name,
    _extract_annotated_base,
    _extract_annotated_depends,
    _extract_dependencies_kw,
    _extract_di_from_call,
    _has_from_attributes_true,
    _kw_value,
    _parse_pydantic_field,
    _short_call_name,
    _snippet,
)
from blastradius.extractors.models import (
    AttrAccessRef,
    DependsRef,
    FactoryReturn,
    PydanticFieldInfo,
    PydanticModelInfo,
    RouteDeclaration,
    RouterInit,
    RouterMount,
)

__all__ = [
    "FastApiExtraction",
    "extract_fastapi_pydantic",
]


class _FastApiPydanticVisitor(ast.NodeVisitor):
    """AST visitor extracting FastAPI routing/DI and Pydantic model metadata."""

    def __init__(self, file_posix: str, mod_prefix: str, lines: list[str]) -> None:
        self.file = file_posix
        self._mod_prefix = mod_prefix
        self._lines = lines
        self._scope_stack: list[str] = []
        self._kind_stack: list[str] = []
        self._local_types_stack: list[dict[str, str]] = [{}]

        self.depends_refs: list[DependsRef] = []
        self.router_inits: list[RouterInit] = []
        self.router_mounts: list[RouterMount] = []
        self.route_declarations: list[RouteDeclaration] = []
        self.factory_returns: list[FactoryReturn] = []
        self.pydantic_models: list[PydanticModelInfo] = []
        self.attr_accesses: list[AttrAccessRef] = []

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

    def _push_scope(self, name: str, kind: str, local_types: dict[str, str]) -> int:
        parent_kind = self._kind_stack[-1] if self._kind_stack else None
        if parent_kind in ("function", "method"):
            self._scope_stack.extend(["<locals>", name])
            pushed = 2
        else:
            self._scope_stack.append(name)
            pushed = 1
        self._kind_stack.append(kind)
        self._local_types_stack.append(local_types)
        return pushed

    def _pop_scope(self, pushed: int) -> None:
        self._local_types_stack.pop()
        self._kind_stack.pop()
        for _ in range(pushed):
            self._scope_stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qname = self._qualify(node.name)
        bases = tuple(ast.unparse(b) for b in node.bases)
        if bases:
            fields: list[PydanticFieldInfo] = []
            from_attributes = False
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign):
                    finfo = _parse_pydantic_field(stmt)
                    if finfo is not None:
                        fields.append(finfo)
                if _has_from_attributes_true(stmt):
                    from_attributes = True
            self.pydantic_models.append(
                PydanticModelInfo(
                    model_symbol=qname,
                    bases=bases,
                    fields=tuple(fields),
                    from_attributes=from_attributes,
                )
            )
        pushed = self._push_scope(node.name, "class", {})
        for stmt in node.body:
            self.visit(stmt)
        self._pop_scope(pushed)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_func(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        enclosing_kind = self._kind_stack[-1] if self._kind_stack else None
        kind = "method" if enclosing_kind == "class" else "function"
        qname = self._qualify(node.name)

        self._extract_route_decorators(node, qname)
        self._extract_param_dependencies(node, qname)

        local_types: dict[str, str] = {}
        all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        for arg in all_args:
            if arg.annotation is not None:
                base_type = _extract_annotated_base(arg.annotation)
                if base_type:
                    local_types[arg.arg] = base_type

        # Track direct inner functions for factory-closure return detection.
        inner_defs: dict[str, str] = {}
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner_defs[stmt.name] = f"{qname}.<locals>.{stmt.name}"

        pushed = self._push_scope(node.name, kind, local_types)
        for stmt in node.body:
            self.visit(stmt)
        self._pop_scope(pushed)

        if inner_defs:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and isinstance(sub.value, ast.Name):
                    ret_name = sub.value.id
                    if ret_name in inner_defs:
                        self.factory_returns.append(
                            FactoryReturn(
                                factory_symbol=qname,
                                returned_symbol=inner_defs[ret_name],
                                line=sub.lineno,
                            )
                        )

    def _extract_route_decorators(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        handler_qn: str,
    ) -> None:
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            raw = _expr_name(dec.func)
            if not raw or "." not in raw:
                continue
            router_var, verb = raw.rsplit(".", 1)
            verb_lower = verb.lower()
            if verb_lower not in _ROUTE_METHODS:
                continue
            raw_path = _const_str(dec.args[0] if dec.args else _kw_value(dec, "path"))
            if raw_path is None or (raw_path != "" and not raw_path.startswith("/")):
                continue

            resp_expr_node = _kw_value(dec, "response_model")
            resp_expr = ast.unparse(resp_expr_node) if resp_expr_node is not None else ""
            dep_refs = tuple(
                _extract_dependencies_kw(dec, handler_qn, "route_decorator")
            )
            self.depends_refs.extend(dep_refs)

            methods = [verb_lower.upper()] if verb_lower in _HTTP_METHODS else ["ANY"]
            if verb_lower in ("api_route", "route"):
                methods_kw = _kw_value(dec, "methods")
                if isinstance(methods_kw, (ast.List, ast.Tuple)):
                    extracted = [
                        s.upper()
                        for elt in methods_kw.elts
                        for s in (_const_str(elt),)
                        if s
                    ]
                    if extracted:
                        methods = extracted

            for meth in methods:
                self.route_declarations.append(
                    RouteDeclaration(
                        router_var=router_var,
                        handler_symbol=handler_qn,
                        http_method=meth,
                        raw_path=raw_path,
                        response_model_expr=resp_expr,
                        dependencies=dep_refs,
                        line=node.lineno,
                    )
                )

    def _extract_param_dependencies(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        caller_qn: str,
    ) -> None:
        args = node.args
        positional = [*args.posonlyargs, *args.args]
        defaults: list[ast.expr | None] = [None] * (
            len(positional) - len(args.defaults)
        ) + list(args.defaults)
        for arg, default in zip(positional, defaults, strict=False):
            if arg.annotation is not None:
                self.depends_refs.extend(_extract_annotated_depends(arg.annotation, caller_qn))
            if isinstance(default, ast.Call):
                ref = _extract_di_from_call(default, caller_qn, "param_default")
                if ref is not None:
                    self.depends_refs.append(ref)

        for arg, kw_def in zip(args.kwonlyargs, args.kw_defaults, strict=False):
            if arg.annotation is not None:
                self.depends_refs.extend(_extract_annotated_depends(arg.annotation, caller_qn))
            if isinstance(kw_def, ast.Call):
                ref = _extract_di_from_call(kw_def, caller_qn, "param_default")
                if ref is not None:
                    self.depends_refs.append(ref)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            base_type = _extract_annotated_base(node.annotation)
            if base_type:
                self._local_types_stack[-1][node.target.id] = base_type
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            short = _short_call_name(node.value.func)
            if short in ("APIRouter", "FastAPI"):
                prefix = _const_str(_kw_value(node.value, "prefix")) or ""
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        caller_sym = self._qualify(target.id)
                        deps = tuple(
                            _extract_dependencies_kw(node.value, caller_sym, "router_init")
                        )
                        self.router_inits.append(
                            RouterInit(
                                var_name=target.id,
                                prefix=prefix,
                                dependencies=deps,
                                is_app=(short == "FastAPI"),
                                line=node.lineno,
                            )
                        )
            elif short:
                callee = _expr_name(node.value.func)
                if callee:
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            self._local_types_stack[-1][target.id] = callee
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        raw = _expr_name(node.func)
        if raw and "." in raw:
            parent_var, method = raw.rsplit(".", 1)
            if method == "include_router":
                child_node = node.args[0] if node.args else _kw_value(node, "router")
                child_expr = _expr_name(child_node) if child_node is not None else None
                if child_expr:
                    prefix = _const_str(_kw_value(node, "prefix")) or ""
                    caller_sym = self._qualify(parent_var)
                    deps = tuple(
                        _extract_dependencies_kw(node, caller_sym, "include_router")
                    )
                    self.router_mounts.append(
                        RouterMount(
                            parent_var=parent_var,
                            child_expr=child_expr,
                            prefix=prefix,
                            dependencies=deps,
                            line=node.lineno,
                        )
                    )
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self._scope_stack and isinstance(node.value, ast.Name):
            var_name = node.value.id
            recv_type = self._local_types_stack[-1].get(var_name, "")
            if recv_type:
                self.attr_accesses.append(
                    AttrAccessRef(
                        var_name=var_name,
                        attr_name=node.attr,
                        receiver_type=recv_type,
                        enclosing_function=self._current_scope,
                        file=self.file,
                        line=node.lineno,
                        snippet=_snippet(self._lines, node.lineno),
                    )
                )
        self.generic_visit(node)


def extract_fastapi_pydantic(
    tree: ast.Module,
    file_posix: str,
    mod_prefix: str,
    lines: list[str],
) -> FastApiExtraction:
    """Extract FastAPI routers, Depends/factory closures, and Pydantic models from AST."""
    visitor = _FastApiPydanticVisitor(file_posix=file_posix, mod_prefix=mod_prefix, lines=lines)
    visitor.visit(tree)
    return FastApiExtraction(
        depends_refs=tuple(visitor.depends_refs),
        router_inits=tuple(visitor.router_inits),
        router_mounts=tuple(visitor.router_mounts),
        route_declarations=tuple(visitor.route_declarations),
        factory_returns=tuple(visitor.factory_returns),
        pydantic_models=tuple(visitor.pydantic_models),
        attr_accesses=tuple(visitor.attr_accesses),
    )
