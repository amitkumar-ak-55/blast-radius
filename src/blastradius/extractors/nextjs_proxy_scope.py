"""Scope-aware handler and binding discovery for Next.js App Router proxies."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import tree_sitter

HTTP_HANDLER_EXPORTS: frozenset[str] = frozenset({
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
})

_FUNCTION_TYPES: frozenset[str] = frozenset({
    "function_declaration",
    "generator_function_declaration",
    "function_expression",
    "arrow_function",
    "method_definition",
})
STATIC_TEMPLATE_CHILD_TYPES: frozenset[str] = frozenset({
    "string_fragment",
    "escape_sequence",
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
