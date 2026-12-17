"""Scope-aware handler and binding discovery for Next.js App Router proxies."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tree_sitter

HTTP_HANDLER_EXPORTS: frozenset[str] = frozenset({
    "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS",
})
_FUNCTION_TYPES: frozenset[str] = frozenset({
    "function_declaration", "generator_function_declaration",
    "function_expression", "arrow_function", "method_definition",
})
STATIC_TEMPLATE_CHILD_TYPES: frozenset[str] = frozenset({
    "string_fragment", "escape_sequence",
})


def _strip_quotes(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"', "`"):
        return raw[1:-1]
    return raw


def suffix_is_query_only(parts: list[str | None]) -> bool:
    """Accept an empty or query-only suffix after ``<param>.join('/')``."""
    seen_query = False
    for part in parts:
        if part is None:
            if not seen_query:
                return False
            continue
        if seen_query:
            continue
        if part == "":
            continue
        if part.startswith("?"):
            seen_query = True
            continue
        return False
    return True


def suffix_nodes_are_query_only(nodes: list[tree_sitter.Node], src_bytes: bytes) -> bool:
    """Accept trailing ``+`` operands only when empty or query-only."""
    seen_query = False
    for node in nodes:
        if node.type == "string":
            text = _strip_quotes(node_text(node, src_bytes))
            if seen_query:
                continue
            if text == "":
                continue
            if text.startswith("?"):
                seen_query = True
                continue
            return False
        elif not seen_query:
            return False
    return True


def template_suffix(
    children: list[tree_sitter.Node], start: int, src_bytes: bytes
) -> list[str | None]:
    """Return static fragments and dynamic placeholders after a join substitution."""
    suffix: list[str | None] = []
    for ch in children[start:]:
        if ch.type in STATIC_TEMPLATE_CHILD_TYPES:
            suffix.append(node_text(ch, src_bytes))
        elif ch.type == "template_substitution":
            suffix.append(None)
    return suffix



def node_text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    """Decode the UTF-8 byte slice covered by a tree-sitter node."""
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _declaration_bindings(
    decl: tree_sitter.Node, src_bytes: bytes
) -> list[tuple[str, tree_sitter.Node | None, tree_sitter.Node | None]]:
    """Return ``(name, function_node, value_node)`` for a declaration node."""
    if decl.type in ("function_declaration", "generator_function_declaration"):
        name = decl.child_by_field_name("name")
        if name is None:
            return []
        return [(node_text(name, src_bytes), decl, None)]
    if decl.type not in ("lexical_declaration", "variable_declaration"):
        return []
    bindings: list[tuple[str, tree_sitter.Node | None, tree_sitter.Node | None]] = []
    for child in decl.named_children:
        if child.type != "variable_declarator":
            continue
        name = child.child_by_field_name("name")
        value = child.child_by_field_name("value")
        if name is None or name.type != "identifier":
            continue
        func = value if value is not None and value.type in _FUNCTION_TYPES else None
        bindings.append((node_text(name, src_bytes), func, value))
    return bindings


def _statement_declaration(stmt: tree_sitter.Node) -> tree_sitter.Node | None:
    if stmt.type == "export_statement":
        return stmt.child_by_field_name("declaration")
    return stmt


def exported_handler_functions(
    root: tree_sitter.Node, src_bytes: bytes
) -> list[tree_sitter.Node]:
    """Return functions exported under a Next.js HTTP handler name."""
    handlers: list[tree_sitter.Node] = []
    for stmt in root.named_children:
        if stmt.type != "export_statement":
            continue
        decl = stmt.child_by_field_name("declaration")
        if decl is None:
            continue
        for name, func, _value in _declaration_bindings(decl, src_bytes):
            if func is not None and name in HTTP_HANDLER_EXPORTS:
                handlers.append(func)
    return handlers


def module_function_defs(
    root: tree_sitter.Node, src_bytes: bytes
) -> dict[str, tree_sitter.Node]:
    """Return module-level function declarations and function-valued constants."""
    defs: dict[str, tree_sitter.Node] = {}
    for stmt in root.named_children:
        decl = _statement_declaration(stmt)
        if decl is None:
            continue
        for name, func, _value in _declaration_bindings(decl, src_bytes):
            if func is not None:
                defs[name] = func
    return defs


def module_variable_inits(
    root: tree_sitter.Node, src_bytes: bytes
) -> dict[str, list[tree_sitter.Node]]:
    """Return module-level variable initializer nodes by binding name."""
    inits: dict[str, list[tree_sitter.Node]] = {}
    for stmt in root.named_children:
        decl = _statement_declaration(stmt)
        if decl is None or decl.type not in ("lexical_declaration", "variable_declaration"):
            continue
        for child in decl.named_children:
            if child.type != "variable_declarator":
                continue
            name = child.child_by_field_name("name")
            value = child.child_by_field_name("value")
            if name is not None and name.type == "identifier" and value is not None:
                inits.setdefault(node_text(name, src_bytes), []).append(value)
    return inits


def function_variable_inits(
    func: tree_sitter.Node, src_bytes: bytes
) -> dict[str, list[tree_sitter.Node]]:
    """Return initializer nodes bound in one function, excluding nested functions."""
    body = func.child_by_field_name("body")
    if body is None:
        return {}
    inits: dict[str, list[tree_sitter.Node]] = {}
    stack: list[tree_sitter.Node] = [body]
    while stack:
        cur = stack.pop()
        if cur is not body and cur.type in _FUNCTION_TYPES:
            continue
        if cur.type == "variable_declarator":
            name = cur.child_by_field_name("name")
            value = cur.child_by_field_name("value")
            if name is not None and name.type == "identifier" and value is not None:
                inits.setdefault(node_text(name, src_bytes), []).append(value)
        stack.extend(reversed(cur.named_children))
    return inits


def direct_calls(func: tree_sitter.Node) -> list[tree_sitter.Node]:
    """Return call expressions in one function body, excluding nested functions."""
    body = func.child_by_field_name("body")
    if body is None:
        return []
    calls: list[tree_sitter.Node] = []
    stack: list[tree_sitter.Node] = [body]
    while stack:
        cur = stack.pop()
        if cur is not body and cur.type in _FUNCTION_TYPES:
            continue
        if cur.type == "call_expression":
            calls.append(cur)
        stack.extend(reversed(cur.named_children))
    return calls


def _callee_name(call: tree_sitter.Node, src_bytes: bytes) -> str | None:
    func = call.child_by_field_name("function")
    if func is None or func.type != "identifier":
        return None
    return node_text(func, src_bytes)


def reachable_functions(
    handlers: list[tree_sitter.Node],
    defs: dict[str, tree_sitter.Node],
    src_bytes: bytes,
) -> list[tree_sitter.Node]:
    """Return exported handlers plus module helpers they demonstrably call."""
    reachable: list[tree_sitter.Node] = []
    seen: set[int] = set()
    stack = list(reversed(handlers))
    while stack:
        func = stack.pop()
        if id(func) in seen:
            continue
        seen.add(id(func))
        reachable.append(func)
        for call in direct_calls(func):
            callee = _callee_name(call, src_bytes)
            target = defs.get(callee) if callee is not None else None
            if target is not None and id(target) not in seen:
                stack.append(target)
    return reachable


def _unwrap_parens(node: tree_sitter.Node) -> tree_sitter.Node:
    cur = node
    while cur.type == "parenthesized_expression" and cur.named_children:
        cur = cur.named_children[0]
    return cur


def _signature_route_bindings(
    handler_params: tree_sitter.Node | None, src_bytes: bytes
) -> tuple[set[str], set[str]]:
    """Return ``(params_idents, context_idents)`` bound in handler formal parameters."""
    params_idents: set[str] = set()
    ctx_idents: set[str] = set()
    if handler_params is None:
        return params_idents, ctx_idents
    for formal in handler_params.named_children:
        pat = formal.child_by_field_name("pattern") or formal
        if pat.type == "identifier":
            ctx_idents.add(node_text(pat, src_bytes))
        elif pat.type == "object_pattern":
            for child in pat.named_children:
                if child.type == "shorthand_property_identifier_pattern":
                    if (ident := node_text(child, src_bytes)) == "params":
                        params_idents.add(ident)
                elif child.type == "pair_pattern":
                    key, val = child.child_by_field_name("key"), child.child_by_field_name("value")
                    if (
                        key is not None and val is not None and val.type == "identifier"
                        and node_text(key, src_bytes) == "params"
                    ):
                        params_idents.add(node_text(val, src_bytes))
    return params_idents, ctx_idents


def _is_trusted_params_member(
    arg: tree_sitter.Node, param_name: str,
    params_idents: set[str], ctx_idents: set[str], src_bytes: bytes,
) -> bool:
    """Match ``params.<p>``, ``(await params).<p>``, or ``(await ctx.params).<p>``."""
    cur = _unwrap_parens(arg)
    if cur.type != "member_expression":
        return False
    prop, obj = cur.child_by_field_name("property"), cur.child_by_field_name("object")
    if prop is None or obj is None or node_text(prop, src_bytes) != param_name:
        return False
    raw_obj = _unwrap_parens(obj)
    if raw_obj.type == "identifier":
        return node_text(raw_obj, src_bytes) in params_idents
    if raw_obj.type != "await_expression" or not raw_obj.named_children:
        return False
    awaited = _unwrap_parens(raw_obj.named_children[0])
    if awaited.type == "identifier":
        return node_text(awaited, src_bytes) in params_idents
    if awaited.type == "member_expression":
        a_prop = awaited.child_by_field_name("property")
        a_obj = awaited.child_by_field_name("object")
        return (
            a_prop is not None and a_obj is not None and a_obj.type == "identifier"
            and node_text(a_prop, src_bytes) == "params"
            and node_text(a_obj, src_bytes) in ctx_idents
        )
    return False


def helper_param_provenance(
    handlers: list[tree_sitter.Node],
    defs: dict[str, tree_sitter.Node],
    param_name: str,
    src_bytes: bytes,
) -> dict[tuple[int, int], set[str]]:
    """Map one-hop helper parameters fed by a handler's catch-all path."""
    trusted: dict[tuple[int, int], set[str]] = {}
    for handler in handlers:
        handler_text = node_text(handler, src_bytes)
        params_idents, ctx_idents = _signature_route_bindings(
            handler.child_by_field_name("parameters"), src_bytes
        )
        for m in re.finditer(
            r"\b(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:await\s+)?(?:([A-Za-z_]\w*)\.)?params\b",
            handler_text,
        ):
            if m.group(2) is None or m.group(2) in ctx_idents:
                params_idents.add(m.group(1))
        destructured = bool(re.search(
            rf"\bconst\s*\{{[^}}]*\b{re.escape(param_name)}\b[^}}]*\}}"
            r"\s*=\s*(?:await\s+)?(?:\w+\.)?params\b", handler_text
        ))
        for call in direct_calls(handler):
            callee = _callee_name(call, src_bytes)
            target = defs.get(callee) if callee is not None else None
            args = call.child_by_field_name("arguments")
            params = target.child_by_field_name("parameters") if target is not None else None
            if target is None or args is None or params is None:
                continue
            for arg, formal in zip(args.named_children, params.named_children, strict=False):
                if formal.type not in ("required_parameter", "optional_parameter", "identifier"):
                    continue
                name = formal.child_by_field_name("pattern") or formal
                if name.type != "identifier":
                    continue
                arg_text = node_text(arg, src_bytes)
                direct = _is_trusted_params_member(
                    arg, param_name, params_idents, ctx_idents, src_bytes
                )
                local = arg_text == param_name and destructured
                if direct or local:
                    trusted.setdefault((target.start_byte, target.end_byte), set()).add(
                        node_text(name, src_bytes)
                    )
    return trusted
