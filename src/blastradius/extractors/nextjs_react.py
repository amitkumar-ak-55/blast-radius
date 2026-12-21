"""Pure Tree-sitter extractor for Next.js App Router, React JSX props, API wrappers, and mocks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.models import (
    ComponentPropSpec,
    HttpClientCall,
    HttpClientDef,
    JsxPropRef,
    MockRef,
    NextRewrite,
    ServerActionDef,
    ServerActionRef,
)
from blastradius.extractors.nextjs_helpers import (
    _callee,
    _collect_type_members,
    _detect_app_router_role,
    _extract_base_url,
    _extract_component_props,
    _extract_next_rewrites,
    _route_path_for_app_route,
    _snippet_at,
    _strip_quotes,
    _text,
    _unwrap_hoc,
)
from blastradius.extractors.nextjs_proxy import extract_app_router_proxy_rewrites
from blastradius.extractors.nextjs_server_actions import extract_server_actions
from blastradius.indexer import ContractEndpoint

if TYPE_CHECKING:
    import tree_sitter

_SERVER_ONLY_IMPORTS: frozenset[str] = frozenset({
    "server-only",
    "next/headers",
    "next/cookies",
    "fs",
    "node:fs",
    "fs/promises",
    "node:fs/promises",
    "prisma",
    "@prisma/client",
    "drizzle-orm",
    "pg",
    "mysql2",
})
_HTTP_VERBS: frozenset[str] = frozenset({"get", "post", "put", "patch", "delete"})


@dataclass(frozen=True)
class NextJsExtraction:
    """Pure extraction bundle returned by :func:`extract_nextjs_react`."""

    is_client_component: bool
    is_server_module: bool
    has_use_server: bool
    app_router_role: str
    server_action_defs: tuple[ServerActionDef, ...]
    server_action_refs: tuple[ServerActionRef, ...]
    jsx_props: tuple[JsxPropRef, ...]
    component_props: tuple[ComponentPropSpec, ...]
    http_client_defs: tuple[HttpClientDef, ...]
    http_client_calls: tuple[HttpClientCall, ...]
    mock_refs: tuple[MockRef, ...]
    next_rewrites: tuple[NextRewrite, ...]
    route_endpoints: tuple[ContractEndpoint, ...]


def extract_nextjs_react(
    root: tree_sitter.Node,
    file_posix: str,
    mod_prefix: str,
    src_bytes: bytes,
    lines: list[str],
) -> NextJsExtraction:
    """Extract Next.js directives, JSX props, axios wrappers, mocks, and rewrites."""
    is_client = False
    is_server = False

    # Inspect leading directive prologues ('use client' / 'use server').
    # 'use server' only records the module directive; is_server_module stays
    # reserved for _SERVER_ONLY_IMPORTS so boundaries distinguish actions.
    for stmt in root.named_children:
        if stmt.type == "comment":
            continue
        if stmt.type == "expression_statement" and stmt.named_children:
            first = stmt.named_children[0]
            if first.type == "string":
                directive = _strip_quotes(_text(first, src_bytes)).strip()
                if directive == "use client":
                    is_client = True
                    continue
                if directive == "use server":
                    continue
        break

    # Top-level module constants (const API_BASE = "/api/v1") & imports
    str_consts: dict[str, str] = {}
    for stmt in root.named_children:
        if stmt.type == "import_statement":
            src_node = stmt.child_by_field_name("source")
            if src_node is not None:
                mod_name = _strip_quotes(_text(src_node, src_bytes)).strip()
                if mod_name in _SERVER_ONLY_IMPORTS:
                    is_server = True
        target = (
            stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
        )
        if target is not None and target.type in (
            "lexical_declaration",
            "variable_declaration",
        ):
            for ch in target.named_children:
                if ch.type != "variable_declarator":
                    continue
                nm = ch.child_by_field_name("name")
                val = ch.child_by_field_name("value")
                if nm is not None and val is not None and val.type == "string":
                    str_consts[_text(nm, src_bytes)] = _strip_quotes(_text(val, src_bytes)).strip()

    type_members = _collect_type_members(root, src_bytes)
    app_role = _detect_app_router_role(file_posix)
    route_endpoints: list[ContractEndpoint] = []
    app_route_path = _route_path_for_app_route(file_posix)

    jsx_props: list[JsxPropRef] = []
    component_props: list[ComponentPropSpec] = []
    http_client_defs: list[HttpClientDef] = []
    http_client_calls: list[HttpClientCall] = []
    mock_refs: list[MockRef] = []

    default_export_ident = ""
    for stmt in root.named_children:
        if stmt.type == "export_statement" and any(c.type == "default" for c in stmt.children):
            decl = stmt.child_by_field_name("declaration")
            if decl is None:
                for ch in stmt.named_children:
                    if ch.type == "identifier":
                        default_export_ident = _text(ch, src_bytes)
                        break
            elif decl.type == "identifier":
                default_export_ident = _text(decl, src_bytes)

    def _walk(
        node: tree_sitter.Node,
        scope_stack: list[str],
        kind_stack: list[str],
        is_exported: bool = False,
        is_default: bool = False,
    ) -> None:
        ntype = node.type
        if ntype == "export_statement":
            has_default = any(c.type == "default" for c in node.children)
            decl = node.child_by_field_name("declaration")
            if decl is not None:
                _walk(decl, scope_stack, kind_stack, is_exported=True, is_default=has_default)
            return

        if ntype in ("function_declaration", "generator_function_declaration"):
            nm = node.child_by_field_name("name")
            name = _text(nm, src_bytes) if nm is not None else ("default" if is_default else "")
            if name:
                pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
                next_scope = (
                    [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
                )
                qname = f"{mod_prefix}.{'.'.join(next_scope)}"
                if name[0].isupper() or name == "default":
                    spec = _extract_component_props(node, qname, type_members, src_bytes)
                    if spec is not None:
                        component_props.append(spec)
                if (
                    not scope_stack
                    and is_exported
                    and app_route_path is not None
                    and name.lower() in _HTTP_VERBS
                ):
                    route_endpoints.append(
                        ContractEndpoint(
                            protocol="http",
                            role="server",
                            method=name.upper(),
                            path=app_route_path,
                            symbol=qname,
                            file=file_posix,
                            line=node.start_point.row + 1,
                        )
                    )
                for ch in node.children:
                    _walk(ch, next_scope, [*kind_stack, "function"])
                return

        if ntype in ("lexical_declaration", "variable_declaration"):
            for ch in node.children:
                _walk(ch, scope_stack, kind_stack, is_exported=is_exported, is_default=is_default)
            return

        if ntype == "variable_declarator":
            nm = node.child_by_field_name("name")
            val = node.child_by_field_name("value")
            var_name = _text(nm, src_bytes) if nm is not None and nm.type == "identifier" else ""
            if var_name and val is not None:
                if val.type == "call_expression":
                    fn = val.child_by_field_name("function")
                    callee_name = _callee(fn, src_bytes) if fn is not None else None
                    if callee_name in ("axios.create", "create"):
                        args = val.child_by_field_name("arguments")
                        base_url = _extract_base_url(args, str_consts, src_bytes)
                        if base_url is not None:
                            http_client_defs.append(
                                HttpClientDef(
                                    var_name=var_name,
                                    base_url=base_url,
                                    is_exported=is_exported and not scope_stack,
                                    is_default=(var_name == default_export_ident) or is_default,
                                    file=file_posix,
                                    line=node.start_point.row + 1,
                                )
                            )
                inner_fn = val if val.type in ("arrow_function", "function_expression") else (
                    _unwrap_hoc(val, src_bytes)
                )
                if inner_fn is not None:
                    pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
                    next_scope = (
                        [*scope_stack, "<locals>", var_name]
                        if pushed_locals
                        else [*scope_stack, var_name]
                    )
                    qname = f"{mod_prefix}.{'.'.join(next_scope)}"
                    if var_name[0].isupper():
                        spec = _extract_component_props(inner_fn, qname, type_members, src_bytes)
                        if spec is not None:
                            component_props.append(spec)
                    if (
                        not scope_stack
                        and is_exported
                        and app_route_path is not None
                        and var_name.lower() in _HTTP_VERBS
                    ):
                        route_endpoints.append(
                            ContractEndpoint(
                                protocol="http",
                                role="server",
                                method=var_name.upper(),
                                path=app_route_path,
                                symbol=qname,
                                file=file_posix,
                                line=node.start_point.row + 1,
                            )
                        )
                    for ch in inner_fn.children:
                        _walk(ch, next_scope, [*kind_stack, "function"])
                    return

        if ntype in ("jsx_opening_element", "jsx_self_closing_element"):
            nm = node.child_by_field_name("name")
            comp = _callee(nm, src_bytes) if nm is not None else None
            if comp and comp[0].isupper():
                ln = node.start_point.row + 1
                scope_str = ".".join(scope_stack)
                for attr in node.named_children:
                    if attr.type == "jsx_attribute":
                        prop_node = attr.named_children[0] if attr.named_children else None
                        if prop_node is not None:
                            jsx_props.append(
                                JsxPropRef(
                                    component_name=comp,
                                    prop_name=_text(prop_node, src_bytes),
                                    enclosing_function=scope_str,
                                    file=file_posix,
                                    line=ln,
                                    snippet=_snippet_at(lines, ln),
                                )
                            )

        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            callee_name = _callee(fn, src_bytes) if fn is not None else None
            ln = node.start_point.row + 1
            scope_str = ".".join(scope_stack)
            if (
                callee_name in ("jest.mock", "vi.mock")
                and args is not None
                and args.named_children
            ):
                arg0 = args.named_children[0]
                if arg0.type == "string":
                    mock_refs.append(
                        MockRef(
                            target_module=_strip_quotes(_text(arg0, src_bytes)).strip(),
                            enclosing_function=scope_str,
                            file=file_posix,
                            line=ln,
                            snippet=_snippet_at(lines, ln),
                        )
                    )
            elif callee_name and "." in callee_name and args is not None and args.named_children:
                recv, meth = callee_name.rsplit(".", 1)
                if meth.lower() in _HTTP_VERBS:
                    arg0 = args.named_children[0]
                    if arg0.type in ("string", "template_string"):
                        raw_p = _strip_quotes(_text(arg0, src_bytes)).strip().split("?", 1)[0]
                        if raw_p.startswith("/") or raw_p == "":
                            http_client_calls.append(
                                HttpClientCall(
                                    receiver_var=recv,
                                    method=meth.upper(),
                                    raw_path=raw_p or "/",
                                    enclosing_function=scope_str,
                                    file=file_posix,
                                    line=ln,
                                )
                            )

        for ch in node.children:
            _walk(ch, scope_stack, kind_stack, is_exported=is_exported, is_default=is_default)

    _walk(root, [], [])
    rewrites = [
        *_extract_next_rewrites(root, file_posix, src_bytes),
        *extract_app_router_proxy_rewrites(root, file_posix, src_bytes),
    ]
    server_actions = extract_server_actions(root, file_posix, mod_prefix, src_bytes, lines)

    return NextJsExtraction(
        is_client_component=is_client,
        is_server_module=is_server,
        has_use_server=server_actions.has_use_server,
        app_router_role=app_role,
        server_action_defs=server_actions.defs,
        server_action_refs=server_actions.refs,
        jsx_props=tuple(jsx_props),
        component_props=tuple(component_props),
        http_client_defs=tuple(http_client_defs),
        http_client_calls=tuple(http_client_calls),
        mock_refs=tuple(mock_refs),
        next_rewrites=tuple(rewrites),
        route_endpoints=tuple(route_endpoints),
    )
