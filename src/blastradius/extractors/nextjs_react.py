"""Pure Tree-sitter extractor for Next.js App Router, React JSX props, API wrappers, and mocks."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.models import (
    ComponentPropSpec,
    HttpClientCall,
    HttpClientDef,
    JsxPropRef,
    MockRef,
    NextRewrite,
)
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
_APP_ROUTER_FILES: frozenset[str] = frozenset({
    "layout",
    "page",
    "loading",
    "error",
    "middleware",
    "route",
})
_NEXT_PARAM_RE = re.compile(r"\[(?:\.\.\.)?([^\]]+)\]")


@dataclass(frozen=True)
class NextJsExtraction:
    """Pure extraction bundle returned by :func:`extract_nextjs_react`."""

    is_client_component: bool
    is_server_module: bool
    app_router_role: str
    jsx_props: tuple[JsxPropRef, ...]
    component_props: tuple[ComponentPropSpec, ...]
    http_client_defs: tuple[HttpClientDef, ...]
    http_client_calls: tuple[HttpClientCall, ...]
    mock_refs: tuple[MockRef, ...]
    next_rewrites: tuple[NextRewrite, ...]
    route_endpoints: tuple[ContractEndpoint, ...]


def _text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8")


def _strip_quotes(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"', "`"):
        return raw[1:-1]
    return raw


def _callee(node: tree_sitter.Node, src_bytes: bytes) -> str | None:
    ntype = node.type
    if ntype in ("identifier", "property_identifier", "type_identifier", "this", "super"):
        return _text(node, src_bytes)
    if ntype == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None:
            left = _callee(obj, src_bytes)
            if left:
                return f"{left}.{_text(prop, src_bytes)}"
    if (
        ntype in ("parenthesized_expression", "await_expression", "non_null_expression")
        and node.named_children
    ):
        return _callee(node.named_children[0], src_bytes)
    return None


def _snippet_at(lines: list[str], ln: int) -> str:
    if not lines or ln < 1 or ln > len(lines):
        return ""
    return "\n".join(lines[ln - 1 : min(len(lines), ln + 1)])


def _detect_app_router_role(file_posix: str) -> str:
    base = posixpath.basename(file_posix)
    stem = base.split(".", 1)[0]
    if stem in _APP_ROUTER_FILES:
        return stem
    return ""


def _route_path_for_app_route(file_posix: str) -> str | None:
    """Convert `app/api/orders/[id]/route.ts` or `src/app/...` to `/api/orders/{id}`."""
    parts = file_posix.split("/")
    if not parts or not parts[-1].startswith("route."):
        return None
    if "app" not in parts[:-1]:
        return None
    app_idx = parts.index("app")
    route_segs: list[str] = []
    for seg in parts[app_idx + 1 : -1]:
        if seg.startswith("(") and seg.endswith(")"):
            continue
        route_segs.append(_NEXT_PARAM_RE.sub(r"{\1}", seg))
    return "/" + "/".join(route_segs)


def _collect_type_members(root: tree_sitter.Node, src_bytes: bytes) -> dict[str, tuple[str, ...]]:
    """Collect interface and object-type property names declared in the module."""
    members: dict[str, tuple[str, ...]] = {}

    def _props_from_object_type(body: tree_sitter.Node | None) -> tuple[str, ...]:
        if body is None:
            return ()
        names: list[str] = []
        for ch in body.named_children:
            if ch.type == "property_signature":
                name_node = ch.child_by_field_name("name")
                if name_node is not None:
                    names.append(_text(name_node, src_bytes))
        return tuple(names)

    for stmt in root.named_children:
        target = (
            stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
        )
        if target is None:
            continue
        if target.type == "interface_declaration":
            nm = target.child_by_field_name("name")
            body = target.child_by_field_name("body")
            if nm is not None:
                props = _props_from_object_type(body)
                if props:
                    members[_text(nm, src_bytes)] = props
        elif target.type == "type_alias_declaration":
            nm = target.child_by_field_name("name")
            val = target.child_by_field_name("value")
            if nm is not None and val is not None and val.type == "object_type":
                props = _props_from_object_type(val)
                if props:
                    members[_text(nm, src_bytes)] = props
    return members


def _extract_component_props(
    fn_node: tree_sitter.Node,
    comp_qname: str,
    type_members: dict[str, tuple[str, ...]],
    src_bytes: bytes,
) -> ComponentPropSpec | None:
    """Extract typed/destructured JSX prop names accepted by a React component."""
    params = fn_node.child_by_field_name("parameters")
    if params is None or not params.named_children:
        return None
    first_param = params.named_children[0]
    if first_param.type not in ("required_parameter", "optional_parameter"):
        return None

    props: list[str] = []
    props_type = ""
    pat = first_param.child_by_field_name("pattern")
    if pat is None:
        for ch in first_param.named_children:
            if ch.type in ("identifier", "object_pattern"):
                pat = ch
                break
    if pat is not None and pat.type == "object_pattern":
        for sub in pat.named_children:
            if sub.type == "shorthand_property_identifier_pattern":
                props.append(_text(sub, src_bytes))
            elif sub.type == "pair_pattern":
                key = sub.child_by_field_name("key")
                if key is not None:
                    props.append(_text(key, src_bytes))

    type_node = first_param.child_by_field_name("type")
    if type_node is None:
        for ch in first_param.named_children:
            if ch.type == "type_annotation":
                type_node = ch
                break
    if type_node is not None:
        for sub in type_node.named_children:
            if sub.type == "type_identifier":
                tname = _text(sub, src_bytes)
                props_type = tname
                for pname in type_members.get(tname, ()):
                    if pname not in props:
                        props.append(pname)
            elif sub.type == "object_type":
                for m in sub.named_children:
                    if m.type == "property_signature":
                        nm = m.child_by_field_name("name")
                        if nm is not None and _text(nm, src_bytes) not in props:
                            props.append(_text(nm, src_bytes))

    if not props and not props_type:
        return None
    return ComponentPropSpec(
        component_symbol=comp_qname,
        prop_names=tuple(sorted(set(props))),
        props_type=props_type,
    )


def _extract_next_rewrites(
    root: tree_sitter.Node,
    file_posix: str,
    src_bytes: bytes,
) -> list[NextRewrite]:
    """Extract static `{ source: '...', destination: '...' }` pairs from next.config.*."""
    rewrites: list[NextRewrite] = []
    if not posixpath.basename(file_posix).startswith("next.config."):
        return rewrites
    stack = [root]
    while stack:
        cur = stack.pop()
        if cur.type == "object":
            src_val = ""
            dst_val = ""
            for ch in cur.named_children:
                if ch.type != "pair":
                    continue
                k = ch.child_by_field_name("key")
                v = ch.child_by_field_name("value")
                if k is None or v is None or v.type != "string":
                    continue
                key = _strip_quotes(_text(k, src_bytes)).strip()
                if key == "source":
                    src_val = _strip_quotes(_text(v, src_bytes)).strip()
                elif key == "destination":
                    dst_val = _strip_quotes(_text(v, src_bytes)).strip()
            if src_val.startswith("/") and dst_val:
                rewrites.append(
                    NextRewrite(
                        source=src_val,
                        destination=dst_val,
                        file=file_posix,
                        line=cur.start_point.row + 1,
                    )
                )
        stack.extend(reversed(cur.named_children))
    return rewrites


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

    # Inspect leading directive prologues ('use client' / 'use server')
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
                    is_server = True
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
    rewrites = _extract_next_rewrites(root, file_posix, src_bytes)

    return NextJsExtraction(
        is_client_component=is_client,
        is_server_module=is_server,
        app_router_role=app_role,
        jsx_props=tuple(jsx_props),
        component_props=tuple(component_props),
        http_client_defs=tuple(http_client_defs),
        http_client_calls=tuple(http_client_calls),
        mock_refs=tuple(mock_refs),
        next_rewrites=tuple(rewrites),
        route_endpoints=tuple(route_endpoints),
    )


def _unwrap_hoc(node: tree_sitter.Node, src_bytes: bytes) -> tree_sitter.Node | None:
    cur = node
    seen = False
    while cur.type == "call_expression":
        fn = cur.child_by_field_name("function")
        callee_name = _callee(fn, src_bytes) if fn is not None else None
        if callee_name not in ("memo", "React.memo", "forwardRef", "React.forwardRef"):
            return None
        args = cur.child_by_field_name("arguments")
        if args is None or not args.named_children:
            return None
        cur = args.named_children[0]
        seen = True
    if seen and cur.type in ("arrow_function", "function_expression"):
        return cur
    return None


def _extract_base_url(
    args: tree_sitter.Node | None,
    str_consts: dict[str, str],
    src_bytes: bytes,
) -> str | None:
    if args is None or not args.named_children:
        return None
    obj = args.named_children[0]
    if obj.type != "object":
        return None
    for prop in obj.named_children:
        if prop.type != "pair":
            continue
        k = prop.child_by_field_name("key")
        v = prop.child_by_field_name("value")
        if k is None or v is None:
            continue
        if _strip_quotes(_text(k, src_bytes)).strip() != "baseURL":
            continue
        if v.type in ("string", "template_string"):
            return _strip_quotes(_text(v, src_bytes)).strip()
        if v.type == "identifier":
            ident = _text(v, src_bytes)
            return str_consts[ident] if ident in str_consts else f"$ref:{ident}"
    return None
