"""Next.js App Router Server Action extraction and cross-file resolution.

A top-level ``"use server"`` module directive marks exported async functions as
Server Actions. Inline ``"use server"`` directives inside function bodies mark
individual actions. Consumers bind those actions through ``<form action={...}>``,
``<button formAction={...}>``, ``useActionState`` / ``useFormState``, or direct
``await action(...)`` calls. Resolution only emits ``"server_action"`` edges when
the target is present in the extracted Server Action registry.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from blastradius.extractors.models import ServerActionDef, ServerActionRef
from blastradius.extractors.nextjs_helpers import _callee, _snippet_at, _text
from blastradius.extractors.nextjs_server_actions_helpers import (
    FORM_ACTION_TAGS,
    FORM_TAGS,
    HOOK_KINDS,
    SERVER_DIRECTIVE,
    SymbolResolver,
    TsFileResolver,
    body_starts_with_use_server,
    dedupe_defs,
    dedupe_refs,
    is_async,
    leading_directives,
    module_actions,
    resolve_action_target,
    rpc_path,
    second_array_binding,
)
from blastradius.indexer import ContractEndpoint, FileFacts, module_path_for_file

if TYPE_CHECKING:
    import tree_sitter

    from blastradius.resolver import ResolvedEdge


@dataclass(frozen=True)
class ServerActionExtraction:
    """Pure extraction bundle for Next.js Server Actions."""

    has_use_server: bool
    defs: tuple[ServerActionDef, ...]
    refs: tuple[ServerActionRef, ...]


@dataclass(frozen=True)
class ServerActionResolution:
    """Resolved Server Action edges and RPC contract endpoints."""

    edges: tuple[ResolvedEdge, ...]
    extra_client_endpoints: tuple[ContractEndpoint, ...]
    server_endpoints: tuple[ContractEndpoint, ...]


def extract_server_actions(
    root: tree_sitter.Node,
    file_posix: str,
    mod_prefix: str,
    src_bytes: bytes,
    lines: list[str],
) -> ServerActionExtraction:
    """Extract module/inline Server Action definitions and consumer sites."""
    has_use_server = SERVER_DIRECTIVE in leading_directives(root, src_bytes)
    defs = module_actions(root, file_posix, mod_prefix, src_bytes) if has_use_server else []
    refs: list[ServerActionRef] = []

    def _record(
        action_expr: str,
        trigger_kind: str,
        scope: list[str],
        node: tree_sitter.Node,
        aliases: dict[str, str],
    ) -> None:
        if not action_expr:
            return
        ln = node.start_point.row + 1
        refs.append(
            ServerActionRef(
                action_expr=aliases.get(action_expr, action_expr),
                trigger_kind=trigger_kind,
                enclosing_function=".".join(scope),
                file=file_posix,
                line=ln,
                snippet=_snippet_at(lines, ln),
            )
        )

    def _walk(
        node: tree_sitter.Node,
        scope: list[str],
        kinds: list[str],
        aliases: dict[str, str],
        in_transition: bool = False,
        is_exported: bool = False,
        is_default: bool = False,
    ) -> None:
        ntype = node.type
        if ntype == "export_statement":
            decl = node.child_by_field_name("declaration")
            if decl is not None:
                _walk(
                    decl,
                    scope,
                    kinds,
                    aliases,
                    in_transition,
                    is_exported=True,
                    is_default=any(ch.type == "default" for ch in node.children),
                )
            return

        if ntype in ("function_declaration", "generator_function_declaration"):
            name_node = node.child_by_field_name("name")
            name = _text(name_node, src_bytes) if name_node is not None else ""
            if not name:
                return
            pushed_locals = bool(kinds and kinds[-1] in ("function", "method"))
            next_scope = [*scope, "<locals>", name] if pushed_locals else [*scope, name]
            if body_starts_with_use_server(node, src_bytes):
                defs.append(
                    ServerActionDef(
                        action_name=name,
                        symbol=f"{mod_prefix}.{'.'.join(next_scope)}",
                        kind="inline_action",
                        is_exported=is_exported,
                        is_default=is_default,
                        is_async=is_async(node),
                        file=file_posix,
                        line=node.start_point.row + 1,
                    )
                )
            child_aliases = dict(aliases)
            for ch in node.children:
                _walk(ch, next_scope, [*kinds, "function"], child_aliases, in_transition)
            return

        if ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            value_node = node.child_by_field_name("value")
            var_name = (
                _text(name_node, src_bytes)
                if name_node is not None and name_node.type == "identifier"
                else ""
            )
            if value_node is not None and value_node.type == "call_expression":
                fn = value_node.child_by_field_name("function")
                callee = _callee(fn, src_bytes) if fn is not None else None
                hook_kind = HOOK_KINDS.get(callee.rsplit(".", 1)[-1]) if callee else None
                args = value_node.child_by_field_name("arguments")
                arg0 = args.named_children[0] if args is not None and args.named_children else None
                if hook_kind and arg0 is not None:
                    target = _callee(arg0, src_bytes)
                    if target:
                        _record(target, hook_kind, scope, value_node, aliases)
                        if name_node is not None and name_node.type == "array_pattern":
                            bound = second_array_binding(name_node, src_bytes)
                            if bound:
                                aliases[bound] = aliases.get(target, target)
            if var_name and value_node is not None and value_node.type in (
                "arrow_function",
                "function_expression",
            ):
                pushed_locals = bool(kinds and kinds[-1] in ("function", "method"))
                next_scope = (
                    [*scope, "<locals>", var_name] if pushed_locals else [*scope, var_name]
                )
                if body_starts_with_use_server(value_node, src_bytes):
                    defs.append(
                        ServerActionDef(
                            action_name=var_name,
                            symbol=f"{mod_prefix}.{'.'.join(next_scope)}",
                            kind="inline_action",
                            is_exported=is_exported,
                            is_default=is_default,
                            is_async=is_async(value_node),
                            file=file_posix,
                            line=value_node.start_point.row + 1,
                        )
                    )
                child_aliases = dict(aliases)
                for ch in value_node.children:
                    _walk(ch, next_scope, [*kinds, "function"], child_aliases, in_transition)
                return
            if value_node is not None:
                _walk(value_node, scope, kinds, aliases, in_transition)
            return

        if ntype in ("jsx_opening_element", "jsx_self_closing_element"):
            name_node = node.child_by_field_name("name")
            tag = _callee(name_node, src_bytes) if name_node is not None else None
            if tag is not None and tag[:1].islower():
                for attr in node.named_children:
                    if attr.type != "jsx_attribute" or not attr.named_children:
                        continue
                    prop = _text(attr.named_children[0], src_bytes)
                    expr = next(
                        (ch for ch in attr.named_children if ch.type == "jsx_expression"),
                        None,
                    )
                    if expr is None or not expr.named_children:
                        continue
                    target = _callee(expr.named_children[0], src_bytes)
                    trigger = FORM_TAGS.get(tag) if prop == "action" else None
                    if trigger is None and prop == "formAction" and tag in FORM_ACTION_TAGS:
                        trigger = "button_form_action"
                    if target and trigger:
                        _record(target, trigger, scope, expr, aliases)
            for ch in node.children:
                _walk(ch, scope, kinds, aliases, in_transition)
            return

        if ntype == "call_expression":
            fn = node.child_by_field_name("function")
            callee = _callee(fn, src_bytes) if fn is not None else None
            short = callee.rsplit(".", 1)[-1] if callee else ""
            args = node.child_by_field_name("arguments")
            arg0 = args.named_children[0] if args is not None and args.named_children else None
            hook_kind = HOOK_KINDS.get(short)
            if hook_kind and arg0 is not None:
                target = _callee(arg0, src_bytes)
                if target:
                    _record(target, hook_kind, scope, node, aliases)
            if short == "startTransition":
                for arg in args.named_children if args is not None else ():
                    _walk(arg, scope, kinds, aliases, True)
                return
            if in_transition and callee:
                _record(callee, "direct_call", scope, node, aliases)
            for ch in node.children:
                _walk(ch, scope, kinds, aliases, in_transition)
            return

        if ntype == "await_expression":
            inner = next((ch for ch in node.named_children if ch.type != "comment"), None)
            if inner is not None and inner.type == "call_expression":
                fn = inner.child_by_field_name("function")
                callee = _callee(fn, src_bytes) if fn is not None else None
                if callee:
                    _record(callee, "direct_call", scope, inner, aliases)
            for ch in node.children:
                _walk(ch, scope, kinds, aliases, in_transition)
            return

        for ch in node.children:
            _walk(ch, scope, kinds, aliases, in_transition)

    _walk(root, [], [], {})
    return ServerActionExtraction(
        has_use_server=has_use_server,
        defs=dedupe_defs(defs),
        refs=dedupe_refs(refs),
    )


def resolve_server_actions(
    file_facts: dict[str, FileFacts],
    resolve_symbol: SymbolResolver,
    resolve_ts_file: TsFileResolver,
) -> ServerActionResolution:
    """Resolve consumer sites against the Server Action registry and emit edges."""
    from blastradius.resolver import ResolvedEdge

    actions_by_file: dict[str, list[ServerActionDef]] = {}
    action_by_symbol: dict[str, ServerActionDef] = {}
    for _posix_file, facts in sorted(file_facts.items()):
        for defn in facts.server_action_defs:
            actions_by_file.setdefault(defn.file, []).append(defn)
            existing = action_by_symbol.get(defn.symbol)
            is_canonical = defn.symbol.rsplit(".", 1)[-1] == defn.action_name
            existing_canonical = existing is not None and (
                existing.symbol.rsplit(".", 1)[-1] == existing.action_name
            )
            if existing is None or (is_canonical and not existing_canonical):
                action_by_symbol[defn.symbol] = defn

    if not actions_by_file:
        return ServerActionResolution(edges=(), extra_client_endpoints=(), server_endpoints=())

    edges: list[ResolvedEdge] = []
    client_endpoints: list[ContractEndpoint] = []
    used_actions: dict[tuple[str, str], ServerActionDef] = {}
    seen_sites: set[tuple[str, int, str, str]] = set()

    for posix_file, facts in sorted(file_facts.items()):
        mod_prefix = module_path_for_file(posix_file)
        candidates: list[tuple[str, str, int, str]] = [
            (ref.action_expr, ref.enclosing_function, ref.line, ref.snippet)
            for ref in facts.server_action_refs
        ] + [
            (call.raw_name, call.enclosing_function, call.line, call.snippet)
            for call in facts.calls
        ]
        for expr, enclosing, line, snippet in candidates:
            action_def = resolve_action_target(
                expr,
                posix_file,
                facts,
                actions_by_file,
                action_by_symbol,
                file_facts,
                resolve_symbol,
                resolve_ts_file,
            )
            if action_def is None:
                continue
            caller = f"{mod_prefix}.{enclosing}" if enclosing else mod_prefix
            site_key = (posix_file, line, caller, action_def.symbol)
            if site_key in seen_sites:
                continue
            seen_sites.add(site_key)
            edges.append(
                ResolvedEdge(
                    source_file=posix_file,
                    source_name=caller,
                    source_line=line,
                    target_file=action_def.file,
                    target_name=action_def.symbol,
                    edge_type="server_action",
                    confidence="direct",
                    snippet=snippet,
                )
            )
            if posix_file != action_def.file:
                used_actions[(action_def.symbol, action_def.action_name)] = action_def
                client_endpoints.append(
                    ContractEndpoint(
                        protocol="rpc",
                        role="client",
                        method="RPC",
                        path=rpc_path(action_def),
                        symbol=caller,
                        file=posix_file,
                        line=line,
                    )
                )

    server_endpoints = [
        ContractEndpoint(
            protocol="rpc",
            role="server",
            method="RPC",
            path=rpc_path(action_def),
            symbol=action_def.symbol,
            file=action_def.file,
            line=action_def.line,
        )
        for _, action_def in sorted(used_actions.items())
    ]
    edges.sort(
        key=lambda e: (e.source_file, e.source_line, e.source_name, e.target_name, e.edge_type)
    )
    client_endpoints.sort(key=lambda e: (e.file, e.line, e.symbol, e.path))
    server_endpoints.sort(key=lambda e: (e.file, e.line, e.symbol, e.path))
    return ServerActionResolution(
        edges=tuple(edges),
        extra_client_endpoints=tuple(client_endpoints),
        server_endpoints=tuple(server_endpoints),
    )
