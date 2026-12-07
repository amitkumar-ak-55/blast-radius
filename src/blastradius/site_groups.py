"""Occurrence-level AST-shape grouping for compact Python call sites."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True)
class SiteRecord:
    """One resolved occurrence for AST-shape grouping."""

    file: str
    line: int
    start_col: int | None
    end_col: int | None
    confidence: str
    edge_type: str
    target_names: tuple[str, ...] = ()


def _call_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _call_name(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _build_call_index(
    source_bytes: bytes,
) -> tuple[
    dict[tuple[int, int, int], tuple[ast.Call, ast.Call | None]],
    dict[int, list[tuple[ast.Call, ast.Call | None]]],
]:
    """Index Python ast.Call nodes by (line, start_col, end_col) plus outer Depends wrapper."""
    by_span: dict[tuple[int, int, int], tuple[ast.Call, ast.Call | None]] = {}
    by_line: dict[int, list[tuple[ast.Call, ast.Call | None]]] = {}
    try:
        text = source_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        tree = ast.parse(text)
    except (UnicodeDecodeError, SyntaxError):
        return by_span, by_line

    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or node.end_col_offset is None:
            continue
        parent_node = parents.get(id(node))
        outer: ast.Call | None = None
        if isinstance(parent_node, ast.Call) and _call_name(parent_node.func).endswith("Depends"):
            outer = parent_node
        span = (node.lineno, node.col_offset, node.end_col_offset)
        by_span[span] = (node, outer)
        by_line.setdefault(node.lineno, []).append((node, outer))
    return by_span, by_line


def _normalize_call_shape(
    call: ast.Call,
    outer: ast.Call | None,
) -> tuple[str, list[str]] | None:
    """Return (canonical_template, raw_arg_literals) or None if irregular/starred."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(
        kw.arg is None for kw in call.keywords
    ):
        return None
    raw_args: list[str] = []
    placeholders: list[str] = []
    idx = 0
    for arg in call.args:
        raw_args.append(ast.unparse(arg))
        placeholders.append(f"${idx}")
        idx += 1
    for kw in call.keywords:
        raw_args.append(ast.unparse(kw.value))
        placeholders.append(f"{kw.arg}=${idx}")
        idx += 1
    callee = _call_name(call.func) or "call"
    inner_shape = f"{callee}({', '.join(placeholders)})"
    if outer is not None:
        outer_name = _call_name(outer.func) or "Depends"
        return f"{outer_name}({inner_shape})", raw_args
    return inner_shape, raw_args


def group_python_call_sites(
    file_sources: dict[str, bytes],
    resolved_sites: list[SiteRecord],
    *,
    grouping: Literal["ungrouped", "grouped"] = "grouped",
) -> dict[str, Any]:
    """Group confirmed Python call occurrences by canonical AST shape when count >= 2."""
    if grouping == "ungrouped" or not resolved_sites:
        return {"exceptions": [], "groups": []}

    parsed_cache: dict[
        str,
        tuple[
            dict[tuple[int, int, int], tuple[ast.Call, ast.Call | None]],
            dict[int, list[tuple[ast.Call, ast.Call | None]]],
        ],
    ] = {}

    buckets: dict[tuple[tuple[str, ...], str, str], list[tuple[SiteRecord, list[str]]]] = {}
    exceptions: list[dict[str, Any]] = []

    for site in resolved_sites:
        if not site.file.endswith(".py") or site.file not in file_sources:
            exceptions.append(_exception_dict(site, "non_python_or_unreadable"))
            continue
        if site.file not in parsed_cache:
            parsed_cache[site.file] = _build_call_index(file_sources[site.file])
        by_span, by_line = parsed_cache[site.file]

        matched: tuple[ast.Call, ast.Call | None] | None = None
        if site.start_col is not None and site.end_col is not None:
            matched = by_span.get((site.line, site.start_col, site.end_col))
        if matched is None:
            line_calls = by_line.get(site.line, [])
            if site.target_names:
                for cand, outer in line_calls:
                    cname = _call_name(cand.func).rsplit(".", 1)[-1]
                    if cname in site.target_names:
                        matched = (cand, outer)
                        break
            elif len(line_calls) == 1:
                matched = line_calls[0]

        if matched is None:
            exceptions.append(_exception_dict(site, "unmatched_ast_call"))
            continue
        normalized = _normalize_call_shape(matched[0], matched[1])
        if normalized is None:
            exceptions.append(_exception_dict(site, "starred_or_dynamic_args"))
            continue

        shape, raw_args = normalized
        key = (site.target_names, site.edge_type, shape)
        buckets.setdefault(key, []).append((site, raw_args))

    groups: list[dict[str, Any]] = []
    sorted_buckets = sorted(buckets.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    for (_targets, use_kind, shape), items in sorted_buckets:
        if len(items) < 2:
            for site, _args in items:
                exceptions.append(_exception_dict(site, "singleton_shape"))
            continue
        occ_by_file: dict[str, list[dict[str, Any]]] = {}
        for site, raw_args in items:
            entry: dict[str, Any] = {"args": raw_args, "line": site.line}
            if site.start_col is not None:
                entry["start"] = site.start_col
            if site.end_col is not None:
                entry["end"] = site.end_col
            occ_by_file.setdefault(site.file, []).append(entry)
        for rel in occ_by_file:
            occ_by_file[rel].sort(key=lambda o: (o["line"], o.get("start", -1)))
        groups.append(
            {
                "count": len(items),
                "occurrences_by_file": {f: occ_by_file[f] for f in sorted(occ_by_file)},
                "shape": shape,
                "shape_note": "same_observed_shape",
                "use_kind": use_kind,
            }
        )

    exceptions.sort(key=lambda e: (e["file"], e["line"], e.get("start", -1)))
    return {"exceptions": exceptions, "groups": groups}


def _exception_dict(site: SiteRecord, reason: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "confidence": site.confidence,
        "file": site.file,
        "line": site.line,
        "reason": reason,
        "use_kind": site.edge_type,
    }
    if site.start_col is not None:
        item["start"] = site.start_col
    if site.end_col is not None:
        item["end"] = site.end_col
    return item
