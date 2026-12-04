"""Shared extraction and resolution helpers for Next.js App Router Server Actions."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from blastradius.extractors.models import ServerActionDef, ServerActionRef
from blastradius.extractors.nextjs_helpers import _strip_quotes, _text

if TYPE_CHECKING:
    import tree_sitter

    from blastradius.indexer import FileFacts

SymbolResolver = Callable[[str, str], tuple[str, str, str] | None]
TsFileResolver = Callable[[str, str], str | None]

SERVER_DIRECTIVE = "use server"
HOOK_KINDS: dict[str, str] = {
    "useActionState": "use_action_state",
    "useFormState": "use_form_state",
}
FORM_TAGS: dict[str, str] = {"form": "form_action"}
FORM_ACTION_TAGS: frozenset[str] = frozenset({"button", "input"})


def directive_text(node: tree_sitter.Node, src_bytes: bytes) -> str | None:
    """Return a string-literal directive value for an expression statement."""
    if node.type != "expression_statement" or not node.named_children:
        return None
    first = node.named_children[0]
    if first.type != "string":
        return None
    return _strip_quotes(_text(first, src_bytes)).strip()


def leading_directives(root: tree_sitter.Node, src_bytes: bytes) -> tuple[str, ...]:
    """Return top-level directive prologue strings, skipping comments."""
    directives: list[str] = []
    for stmt in root.named_children:
        if stmt.type == "comment":
            continue
        directive = directive_text(stmt, src_bytes)
        if directive is None:
            break
        directives.append(directive)
    return tuple(directives)


def body_starts_with_use_server(node: tree_sitter.Node, src_bytes: bytes) -> bool:
    """Return True when a function body begins with a ``"use server"`` directive."""
    body = node.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return False
    for ch in body.named_children:
        if ch.type == "comment":
            continue
        return directive_text(ch, src_bytes) == SERVER_DIRECTIVE
    return False


def is_async(node: tree_sitter.Node) -> bool:
    """Return True when a function node carries the ``async`` modifier."""
    return any(ch.type == "async" for ch in node.children)


def second_array_binding(pattern: tree_sitter.Node, src_bytes: bytes) -> str:
    """Return the identifier at index 1 of an array destructuring pattern (supports ``[, fn]``)."""
    slot = 0
    for ch in pattern.children:
        if ch.type == ",":
            slot += 1
        elif ch.type == "identifier" and slot == 1:
            return _text(ch, src_bytes)
    return ""


def top_level_functions(
    root: tree_sitter.Node, src_bytes: bytes
) -> dict[str, tree_sitter.Node]:
    """Map top-level function/arrow-const names to their defining nodes."""
    functions: dict[str, tree_sitter.Node] = {}
    for stmt in root.named_children:
        target = (
            stmt.child_by_field_name("declaration")
            if stmt.type == "export_statement"
            else stmt
        )
        if target is None:
            continue
        if target.type in ("function_declaration", "generator_function_declaration"):
            name_node = target.child_by_field_name("name")
            if name_node is not None:
                functions[_text(name_node, src_bytes)] = target
        elif target.type in ("lexical_declaration", "variable_declaration"):
            for ch in target.named_children:
                if ch.type != "variable_declarator":
                    continue
                name_node = ch.child_by_field_name("name")
                value_node = ch.child_by_field_name("value")
                if (
                    name_node is not None
                    and name_node.type == "identifier"
                    and value_node is not None
                    and value_node.type in ("arrow_function", "function_expression")
                ):
                    functions[_text(name_node, src_bytes)] = value_node
    return functions


def module_actions(
    root: tree_sitter.Node,
    file_posix: str,
    mod_prefix: str,
    src_bytes: bytes,
) -> list[ServerActionDef]:
    """Collect exported module-level Server Actions from a ``"use server"`` file."""
    local_functions = top_level_functions(root, src_bytes)
    defs: list[ServerActionDef] = []

    def _add(
        action_name: str,
        symbol: str,
        is_default: bool,
        is_async_flag: bool,
        line: int,
    ) -> None:
        defs.append(
            ServerActionDef(
                action_name=action_name,
                symbol=symbol,
                kind="module_action",
                is_exported=True,
                is_default=is_default,
                is_async=is_async_flag,
                file=file_posix,
                line=line,
            )
        )

    for stmt in root.named_children:
        if stmt.type != "export_statement" or stmt.child_by_field_name("source") is not None:
            continue
        has_default = any(ch.type == "default" for ch in stmt.children)
        clause = next((ch for ch in stmt.named_children if ch.type == "export_clause"), None)
        if clause is not None:
            for spec in clause.named_children:
                if spec.type != "export_specifier":
                    continue
                orig_node = spec.child_by_field_name("name")
                alias_node = spec.child_by_field_name("alias")
                if orig_node is None:
                    continue
                orig = _text(orig_node, src_bytes)
                alias = _text(alias_node, src_bytes) if alias_node is not None else None
                fn = local_functions.get(orig)
                if fn is None:
                    continue
                _add(
                    alias or orig,
                    f"{mod_prefix}.{alias or orig}",
                    alias == "default",
                    is_async(fn),
                    fn.start_point.row + 1,
                )
            continue

        decl = stmt.child_by_field_name("declaration")
        if decl is None:
            continue
        if decl.type in ("function_declaration", "generator_function_declaration"):
            name_node = decl.child_by_field_name("name")
            name = _text(name_node, src_bytes) if name_node is not None else ""
            if not name and has_default:
                name = "default"
            if name:
                _add(
                    name,
                    f"{mod_prefix}.{name}",
                    has_default,
                    is_async(decl),
                    decl.start_point.row + 1,
                )
        elif decl.type in ("lexical_declaration", "variable_declaration"):
            for ch in decl.named_children:
                if ch.type != "variable_declarator":
                    continue
                name_node = ch.child_by_field_name("name")
                value_node = ch.child_by_field_name("value")
                if (
                    name_node is None
                    or name_node.type != "identifier"
                    or value_node is None
                    or value_node.type not in ("arrow_function", "function_expression")
                ):
                    continue
                name = _text(name_node, src_bytes)
                _add(
                    name,
                    f"{mod_prefix}.{name}",
                    has_default,
                    is_async(value_node),
                    ch.start_point.row + 1,
                )
        elif decl.type in ("arrow_function", "function_expression") and has_default:
            _add(
                "default",
                f"{mod_prefix}.default",
                True,
                is_async(decl),
                decl.start_point.row + 1,
            )
        elif decl.type == "identifier" and has_default:
            name = _text(decl, src_bytes)
            fn = local_functions.get(name)
            if fn is not None:
                _add(name, f"{mod_prefix}.{name}", True, is_async(fn), decl.start_point.row + 1)
    return defs


def dedupe_defs(defs: list[ServerActionDef]) -> tuple[ServerActionDef, ...]:
    """Deduplicate action definitions, preferring module-level records."""
    by_key: dict[tuple[str, str, str], ServerActionDef] = {}
    for defn in defs:
        key = (defn.file, defn.symbol, defn.action_name)
        existing = by_key.get(key)
        if existing is None or (existing.kind != "module_action" and defn.kind == "module_action"):
            by_key[key] = defn
    return tuple(
        sorted(
            by_key.values(),
            key=lambda d: (d.file, d.line, d.action_name, d.symbol, d.kind),
        )
    )


def dedupe_refs(refs: list[ServerActionRef]) -> tuple[ServerActionRef, ...]:
    """Deduplicate action consumer sites deterministically."""
    by_key: dict[tuple[str, int, str, str, str], ServerActionRef] = {}
    for ref in refs:
        key = (
            ref.file,
            ref.line,
            ref.trigger_kind,
            ref.action_expr,
            ref.enclosing_function,
        )
        by_key.setdefault(key, ref)
    return tuple(
        sorted(
            by_key.values(),
            key=lambda r: (
                r.file,
                r.line,
                r.trigger_kind,
                r.action_expr,
                r.enclosing_function,
                r.snippet,
            ),
        )
    )


def rpc_path(action_def: ServerActionDef) -> str:
    """Return canonical RPC contract path for a Server Action."""
    return f"server_action://{action_def.file}#{action_def.action_name}"


def find_action_in_file(
    target_file: str,
    name: str,
    actions_by_file: dict[str, list[ServerActionDef]],
    file_facts: dict[str, FileFacts],
    resolve_ts_file: TsFileResolver,
    visited: set[str],
) -> ServerActionDef | None:
    """Resolve exported/re-exported Server Action across barrels (including ``export *``)."""
    if target_file in visited:
        return None
    visited.add(target_file)
    for defn in actions_by_file.get(target_file, []):
        if (name == "default" and defn.is_default) or defn.action_name == name:
            return defn
        if defn.symbol.rsplit(".", 1)[-1] == name:
            return defn
    facts = file_facts.get(target_file)
    if facts is None:
        return None
    for reexp in facts.reexports:
        next_file = resolve_ts_file(target_file, reexp.module)
        if next_file is None:
            continue
        for orig, alias in reexp.names:
            if orig == "*" and alias is None and name != "default":
                found = find_action_in_file(
                    next_file, name, actions_by_file, file_facts, resolve_ts_file, visited
                )
                if found is not None:
                    return found
                continue
            if (alias or orig) != name and not (name == "default" and alias == "default"):
                continue
            found = find_action_in_file(
                next_file,
                "default" if orig == "default" else orig,
                actions_by_file,
                file_facts,
                resolve_ts_file,
                visited,
            )
            if found is not None:
                return found
    return None


def resolve_action_target(
    expr: str,
    posix_file: str,
    facts: FileFacts,
    actions_by_file: dict[str, list[ServerActionDef]],
    action_by_symbol: dict[str, ServerActionDef],
    file_facts: dict[str, FileFacts],
    resolve_symbol: SymbolResolver,
    resolve_ts_file: TsFileResolver,
) -> ServerActionDef | None:
    """Resolve an action expression to its :class:`ServerActionDef`, or ``None``."""
    for defn in facts.server_action_defs:
        if defn.action_name == expr or defn.symbol == expr:
            return defn
        if expr == "default" and defn.is_default:
            return defn
    resolved = resolve_symbol(expr, posix_file)
    if resolved is not None and resolved[0] in action_by_symbol:
        return action_by_symbol[resolved[0]]
    if "." in expr:
        head, tail = expr.split(".", 1)
        for imp in facts.imports:
            if not any((alias or orig) == head and orig == "*" for orig, alias in imp.names):
                continue
            target_file = resolve_ts_file(posix_file, imp.module)
            if target_file is not None:
                found = find_action_in_file(
                    target_file, tail, actions_by_file, file_facts, resolve_ts_file, set()
                )
                if found is not None:
                    return found
        return None
    for imp in facts.imports:
        for orig, alias in imp.names:
            if (alias or orig) != expr:
                continue
            target_file = resolve_ts_file(posix_file, imp.module)
            if target_file is None:
                continue
            found = find_action_in_file(
                target_file,
                "default" if orig == "default" else orig,
                actions_by_file,
                file_facts,
                resolve_ts_file,
                set(),
            )
            if found is not None:
                return found
    return None
