"""TS/TSX barrel re-export, path-alias, and baseline JSX call helpers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import tree_sitter

from blastradius.ts_parser import parse_ts_tree


def ts_text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def resolve_ts_spec_in_sources(
    from_file: str,
    spec: str,
    extra_sources: Mapping[str, str],
    ts_configs: list[Any] | tuple[Any, ...] = (),
) -> str | None:
    """Resolve relative or configured tsconfig TS/TSX import specifier in extra_sources."""
    from blastradius.resolver import _resolve_ts_module_file
    from blastradius.tsx_type_props import resolve_rel_ts_path

    if spec.startswith(("./", "../")):
        return resolve_rel_ts_path(from_file, spec, dict(extra_sources))
    if not ts_configs:
        return None
    # _resolve_ts_module_file only probes membership against the mapping keys.
    proxy_map: Mapping[str, Any] = extra_sources
    return _resolve_ts_module_file(from_file, spec, proxy_map, list(ts_configs))


def collect_barrel_reexports(
    filepath: str,
    tree: tree_sitter.Tree,
    src: bytes,
    extra_sources: Mapping[str, str],
    ts_configs: list[Any] | tuple[Any, ...] = (),
) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """Extract ``export { A as B } from '...'`` and ``export * from '...'`` targets."""
    named: dict[str, tuple[str, str]] = {}
    stars: list[str] = []
    for stmt in tree.root_node.children:
        if stmt.type != "export_statement":
            continue
        src_n = stmt.child_by_field_name("source")
        if src_n is None:
            continue
        spec = ts_text(src_n, src).strip("'\"")
        tgt = resolve_ts_spec_in_sources(filepath, spec, extra_sources, ts_configs)
        if tgt is None:
            continue
        ec = next((c for c in stmt.named_children if c.type == "export_clause"), None)
        if ec is not None:
            for sp in ec.named_children:
                if sp.type == "export_specifier" and (nm_n := sp.child_by_field_name("name")):
                    orig = ts_text(nm_n, src)
                    al_n = sp.child_by_field_name("alias")
                    alias = ts_text(al_n, src) if al_n is not None else orig
                    named[alias] = (tgt, orig)
        elif any(c.type == "*" for c in stmt.children) or "*" in ts_text(stmt, src):
            if tgt not in stars:
                stars.append(tgt)
    return named, stars


def collect_consumer_jsx_calls(
    cfile: str, csrc: str
) -> list[tuple[str, int, bool, frozenset[str]]]:
    """Return ``(tag_name, line, has_spread, passed_props)`` for all JSX elements."""
    raw = csrc.encode("utf-8")
    out: list[tuple[str, int, bool, frozenset[str]]] = []
    stack = [parse_ts_tree(cfile, raw).root_node]
    while stack:
        n = stack.pop()
        open_node: tree_sitter.Node | None = None
        has_jsx_children = False
        if n.type == "jsx_element":
            for ch in n.children:
                if ch.type == "jsx_opening_element" and open_node is None:
                    open_node = ch
                elif ch.type in (
                    "jsx_element",
                    "jsx_self_closing_element",
                    "jsx_expression",
                    "jsx_fragment",
                ):
                    has_jsx_children = True
                elif ch.type == "jsx_text" and ts_text(ch, raw).strip():
                    has_jsx_children = True
        elif n.type == "jsx_self_closing_element":
            open_node = n

        if open_node is not None and (nm := open_node.child_by_field_name("name")) is not None:
            loc = ts_text(nm, raw)
            ln = open_node.start_point[0] + 1
            has_sp = any(
                c.type == "jsx_expression" and "..." in ts_text(c, raw)
                for c in open_node.children
            )
            passed = {
                ts_text(ch.named_children[0], raw)
                for ch in open_node.children
                if ch.type == "jsx_attribute"
                and ch.named_children
                and ts_text(ch.named_children[0], raw) not in ("key", "ref")
            }
            if has_jsx_children:
                passed.add("children")
            out.append((loc, ln, has_sp, frozenset(passed)))
        stack.extend(reversed(n.children))
    return out
