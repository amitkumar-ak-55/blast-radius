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
    MountHelperCall,
    MountHelperDef,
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

_BUILTIN_SKIP_CALLS: frozenset[str] = frozenset({
    "APIRouter", "Depends", "FastAPI", "Security", "all", "any", "dict", "enumerate",
    "getattr", "hasattr", "int", "isinstance", "len", "list", "max", "min", "open",
    "print", "range", "set", "sorted", "str", "sum", "super", "tuple", "zip",
})


def _prefix_expr_str(node: ast.expr | None) -> str:
    if node is None:
        return ""
    lit = _const_str(node)
    return lit if lit is not None else f"$expr:{ast.unparse(node)}"


def _substitute_locals(node: ast.expr, locals_map: dict[str, ast.expr]) -> ast.expr:
    """Substitute 1-level local variable aliases inside a mount helper prefix expression."""
    if isinstance(node, ast.Name) and node.id in locals_map:
        return locals_map[node.id]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return ast.BinOp(
            left=_substitute_locals(node.left, locals_map),
            op=ast.Add(),
            right=_substitute_locals(node.right, locals_map),
        )
    if isinstance(node, ast.JoinedStr):
        new_vals: list[ast.expr] = []
        for v in node.values:
            if isinstance(v, ast.FormattedValue):
                new_vals.append(
                    ast.FormattedValue(
                        value=_substitute_locals(v.value, locals_map),
                        conversion=v.conversion,
                        format_spec=v.format_spec,
                    )
                )
            else:
                new_vals.append(v)
        return ast.JoinedStr(values=new_vals)
    return node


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
        self.mount_helpers: list[MountHelperDef] = []
        self._pending_mount_calls: list[tuple[str, ast.Call]] = []
        self.route_declarations: list[RouteDeclaration] = []
        self.factory_returns: list[FactoryReturn] = []
        self.pydantic_models: list[PydanticModelInfo] = []
        self.attr_accesses: list[AttrAccessRef] = []
        self._fn_param_stack: list[set[str]] = []
        self._has_fastapi_import: bool = False

    def visit_Import(self, node: ast.Import) -> None:
        if any(a.name.split(".", 1)[0] == "fastapi" for a in node.names):
            self._has_fastapi_import = True

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module and node.module.split(".", 1)[0] == "fastapi":
            self._has_fastapi_import = True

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

        fn_params = {arg.arg for arg in all_args}
        if not self._scope_stack:
            self._extract_mount_helper(node, qname)

        # Track direct inner functions for factory-closure return detection.
        inner_defs: dict[str, str] = {}
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner_defs[stmt.name] = f"{qname}.<locals>.{stmt.name}"

        self._fn_param_stack.append(fn_params)
        pushed = self._push_scope(node.name, kind, local_types)
        for stmt in node.body:
            self.visit(stmt)
        self._pop_scope(pushed)
        self._fn_param_stack.pop()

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

    def _extract_mount_helper(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        caller_sym: str,
    ) -> None:
        """Detect a 1-hop helper wrapping ``<parent>.include_router(<router_param>, ...)``."""
        args = node.args
        pos_params = [a.arg for a in (*args.posonlyargs, *args.args)]
        kw_params = [a.arg for a in args.kwonlyargs]
        all_params = tuple([*pos_params, *kw_params])
        param_set = set(all_params)
        if not param_set:
            return

        defaults: list[tuple[str, str]] = []
        pos_offset = len(pos_params) - len(args.defaults)
        for idx, d_node in enumerate(args.defaults):
            defaults.append((pos_params[pos_offset + idx], ast.unparse(d_node)))
        for kw_arg, kw_def in zip(args.kwonlyargs, args.kw_defaults, strict=False):
            if kw_def is not None:
                defaults.append((kw_arg.arg, ast.unparse(kw_def)))

        local_assigns: dict[str, ast.expr] = {}
        rebound_locals: set[str] = set()
        calls: list[ast.Call] = []
        stack: list[ast.AST] = list(reversed(node.body))
        while stack:
            cur = stack.pop()
            if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if (
                isinstance(cur, ast.Assign)
                and len(cur.targets) == 1
                and isinstance(cur.targets[0], ast.Name)
            ):
                lname = cur.targets[0].id
                if lname in local_assigns:
                    rebound_locals.add(lname)
                else:
                    local_assigns[lname] = cur.value
            elif (
                isinstance(cur, ast.AnnAssign)
                and isinstance(cur.target, ast.Name)
                and cur.value is not None
            ):
                lname = cur.target.id
                if lname in local_assigns:
                    rebound_locals.add(lname)
                else:
                    local_assigns[lname] = cur.value
            elif isinstance(cur, ast.Call):
                calls.append(cur)
            stack.extend(reversed(list(ast.iter_child_nodes(cur))))

        clean_locals = {
            k: v
            for k, v in local_assigns.items()
            if k not in rebound_locals and k not in param_set
        }
        for call in calls:
            raw = _expr_name(call.func)
            if not raw or "." not in raw:
                continue
            parent_var, method = raw.rsplit(".", 1)
            if method != "include_router":
                continue
            child_node = call.args[0] if call.args else _kw_value(call, "router")
            if not isinstance(child_node, ast.Name) or child_node.id not in param_set:
                continue
            prefix_node = _kw_value(call, "prefix")
            prefix_expr = ""
            if prefix_node is not None:
                sub_node = _substitute_locals(prefix_node, clean_locals)
                prefix_expr = ast.unparse(sub_node)
            deps = tuple(_extract_dependencies_kw(call, caller_sym, "include_router"))
            self.mount_helpers.append(
                MountHelperDef(
                    name=node.name,
                    params=all_params,
                    pos_count=len(pos_params),
                    defaults=tuple(defaults),
                    parent_expr=parent_var,
                    parent_is_param=(parent_var in param_set),
                    child_param=child_node.id,
                    prefix_expr=prefix_expr,
                    dependencies=deps,
                    line=call.lineno,
                )
            )
            return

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
            path_node = dec.args[0] if dec.args else _kw_value(dec, "path")
            if path_node is None:
                continue
            raw_path = _const_str(path_node)
            if raw_path is None:
                raw_path = f"$expr:{ast.unparse(path_node)}"
            elif raw_path != "" and not raw_path.startswith("/"):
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

    def _record_router_call(self, target_name: str, call: ast.Call, line: int) -> bool:
        short = _short_call_name(call.func)
        if short in ("APIRouter", "FastAPI"):
            prefix = _prefix_expr_str(_kw_value(call, "prefix"))
            caller_sym = self._qualify(target_name)
            deps = tuple(_extract_dependencies_kw(call, caller_sym, "router_init"))
            self.router_inits.append(
                RouterInit(
                    var_name=target_name,
                    prefix=prefix,
                    dependencies=deps,
                    is_app=(short == "FastAPI"),
                    line=line,
                )
            )
            return True
        return False

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name):
            base_type = _extract_annotated_base(node.annotation)
            if base_type:
                self._local_types_stack[-1][node.target.id] = base_type
            if isinstance(node.value, ast.Call):
                if not self._record_router_call(node.target.id, node.value, node.lineno):
                    callee = _expr_name(node.value.func)
                    if callee:
                        self._local_types_stack[-1][node.target.id] = callee
        self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        if isinstance(node.value, ast.Call):
            short = _short_call_name(node.value.func)
            if short in ("APIRouter", "FastAPI"):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self._record_router_call(target.id, node.value, node.lineno)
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
                in_helper_param = (
                    isinstance(child_node, ast.Name)
                    and bool(self._fn_param_stack)
                    and child_node.id in self._fn_param_stack[-1]
                )
                if child_expr and not in_helper_param:
                    prefix = _prefix_expr_str(_kw_value(node, "prefix"))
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
                return
        if raw and raw.rsplit(".", 1)[-1] not in _BUILTIN_SKIP_CALLS:
            total_args = len(node.args) + len(node.keywords)
            has_starred = any(isinstance(a, ast.Starred) for a in node.args) or any(
                kw.arg is None for kw in node.keywords
            )
            if 1 <= total_args <= 8 and not has_starred:
                all_arg_exprs = [*node.args, *(kw.value for kw in node.keywords)]
                if any(isinstance(a, (ast.Name, ast.Attribute)) for a in all_arg_exprs):
                    self._pending_mount_calls.append((raw, node))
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


def _arg_has_router_attr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Attribute) and expr.attr == "router":
        return True
    return any(isinstance(sub, ast.Attribute) and sub.attr == "router" for sub in ast.walk(expr))


def _to_mount_helper_call(raw: str, node: ast.Call) -> MountHelperCall:
    return MountHelperCall(
        callee_expr=raw,
        pos_args=tuple(ast.unparse(a) for a in node.args),
        kw_args=tuple(
            (kw.arg, ast.unparse(kw.value))
            for kw in node.keywords
            if kw.arg is not None
        ),
        line=node.lineno,
    )


def extract_fastapi_pydantic(
    tree: ast.Module,
    file_posix: str,
    mod_prefix: str,
    lines: list[str],
) -> FastApiExtraction:
    """Extract FastAPI routers, Depends/factory closures, and Pydantic models from AST."""
    visitor = _FastApiPydanticVisitor(file_posix=file_posix, mod_prefix=mod_prefix, lines=lines)
    visitor.visit(tree)
    has_fastapi_context = bool(
        visitor._has_fastapi_import
        or visitor.router_inits
        or visitor.mount_helpers
        or visitor.route_declarations
    )
    kept_calls: list[MountHelperCall] = []
    if has_fastapi_context:
        kept_calls = [
            _to_mount_helper_call(raw, node) for raw, node in visitor._pending_mount_calls
        ]
    else:
        for raw, node in visitor._pending_mount_calls:
            low_callee = raw.lower()
            if any(k in low_callee for k in ("router", "mount", "include")) or any(
                _arg_has_router_attr(a)
                for a in (*node.args, *(kw.value for kw in node.keywords if kw.arg is not None))
            ):
                mc = _to_mount_helper_call(raw, node)
                if any(k in low_callee for k in ("router", "mount", "include")) or any(
                    a.endswith(".router") for a in (*mc.pos_args, *(v for _, v in mc.kw_args))
                ):
                    kept_calls.append(mc)
    return FastApiExtraction(
        depends_refs=tuple(visitor.depends_refs),
        router_inits=tuple(visitor.router_inits),
        router_mounts=tuple(visitor.router_mounts),
        route_declarations=tuple(visitor.route_declarations),
        factory_returns=tuple(visitor.factory_returns),
        pydantic_models=tuple(visitor.pydantic_models),
        attr_accesses=tuple(visitor.attr_accesses),
        mount_helpers=tuple(visitor.mount_helpers),
        mount_helper_calls=tuple(kept_calls),
    )
