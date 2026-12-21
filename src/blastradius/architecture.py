"""Architecture views derived from the BlastRadius dependency graph (v0.3)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import networkx as nx

from blastradius.blast import DEFAULT_CAP, normalize_scope
from blastradius.graph import CONFIDENCE_ORDER, BlastGraph, is_test_file

VALID_VIEWS = (
    "summary",
    "entry_points",
    "core_modules",
    "shared_utilities",
    "critical_paths",
    "module_boundaries",
    "circular_dependencies",
    "layers",
    "calibration",
)

_ENTRY_DECORATOR_RE = re.compile(
    r"(?:^|\.)(?:route|get|post|put|patch|delete|api_view|endpoint|command|group|tool)$"
)

_SYMBOL_EDGE_TYPES = {"call", "type_ref", "inheritance"}


def _module_to_file(graph: BlastGraph) -> dict[str, str]:
    """Map module qualified name to its POSIX relative file path."""
    mapping: dict[str, str] = {}
    for node, attrs in graph._graph.nodes(data=True):
        if attrs.get("kind") == "module":
            file_path = attrs.get("file", "")
            if file_path:
                mapping[node] = file_path
    return mapping


def _non_test_modules(graph: BlastGraph) -> dict[str, str]:
    """Return {module_qname: posix_file} for non-test modules."""
    return {
        mod: path
        for mod, path in _module_to_file(graph).items()
        if not is_test_file(path)
    }


def _boundary_for_file(posix_file: str) -> str:
    """Return top-level package/directory boundary for a POSIX relative path."""
    parts = posix_file.split("/")
    if len(parts) <= 1:
        return "(root)"
    if parts[0] in ("src", "lib", "app", "packages") and len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _has_entry_decorator(decorators: list[str]) -> bool:
    """Return True if any decorator matches a route, HTTP verb, CLI, or MCP tool pattern."""
    for dec in decorators:
        name = dec.strip().lstrip("@").split("(", 1)[0].strip().lower()
        if _ENTRY_DECORATOR_RE.search(name):
            return True
    return False


def _matches_scope(posix_file: str, scope: str) -> bool:
    if scope == "repo":
        return True
    return posix_file == scope or posix_file.startswith(f"{scope}/")


def _build_module_import_graph(graph: BlastGraph, scope: str = "repo") -> nx.DiGraph:
    """Build directed graph of non-test module -> module dependencies."""
    mod_files = _non_test_modules(graph)
    file_to_mod = {path: mod for mod, path in mod_files.items()}
    mod_graph = nx.DiGraph()

    for mod, path in sorted(mod_files.items()):
        if _matches_scope(path, scope):
            mod_graph.add_node(mod, file=path)

    for src, dst, attrs in graph.iter_edges():
        src_file = attrs.get("source_file") or graph._graph.nodes.get(src, {}).get("file", "")
        dst_file = attrs.get("target_file") or graph._graph.nodes.get(dst, {}).get("file", "")
        if not src_file or not dst_file or src_file == dst_file:
            continue
        src_mod = file_to_mod.get(src_file)
        dst_mod = file_to_mod.get(dst_file)
        if not src_mod or not dst_mod:
            continue
        if src_mod not in mod_graph or dst_mod not in mod_graph:
            continue
        conf = attrs.get("confidence", "name-match-only")
        if mod_graph.has_edge(src_mod, dst_mod):
            existing = mod_graph[src_mod][dst_mod]["confidence"]
            if CONFIDENCE_ORDER.get(conf, 99) < CONFIDENCE_ORDER.get(existing, 99):
                mod_graph[src_mod][dst_mod]["confidence"] = conf
            mod_graph[src_mod][dst_mod]["edge_count"] += 1
        else:
            mod_graph.add_edge(src_mod, dst_mod, confidence=conf, edge_count=1)

    return mod_graph


def _count_non_test_callers(
    graph: BlastGraph,
    node: str,
) -> tuple[int, set[str]]:
    """Return (non-test inbound symbol edge count, calling non-test files) excluding self-edges."""
    caller_files: set[str] = set()
    caller_count = 0
    for pred in graph._graph.predecessors(node):
        if pred == node:
            continue
        pred_node_file = graph._graph.nodes.get(pred, {}).get("file", "")
        edge_dict = graph._graph.get_edge_data(pred, node) or {}
        for attrs in edge_dict.values():
            if attrs.get("edge_type") not in _SYMBOL_EDGE_TYPES:
                continue
            src_file = attrs.get("source_file") or pred_node_file
            if src_file and is_test_file(src_file):
                continue
            caller_count += 1
            if src_file:
                caller_files.add(src_file)
    return caller_count, caller_files


def _compute_entry_points(graph: BlastGraph, scope: str = "repo") -> list[dict[str, Any]]:
    """Find non-test definitions with zero non-test inbound calls or entry decorators."""
    results: list[dict[str, Any]] = []
    for node, attrs in graph._graph.nodes(data=True):
        kind = attrs.get("kind", "")
        file_path = attrs.get("file", "")
        if kind == "module" or not file_path or is_test_file(file_path):
            continue
        if not _matches_scope(file_path, scope):
            continue

        inbound_non_test, _ = _count_non_test_callers(graph, node)
        decorators = list(attrs.get("decorators") or [])
        has_dec = _has_entry_decorator(decorators)
        if inbound_non_test == 0 or has_dec:
            reason = "decorator" if has_dec else "no_inbound_calls"
            if has_dec and inbound_non_test == 0:
                reason = "decorator_and_no_inbound_calls"
            results.append({
                "decorators": decorators,
                "file": file_path,
                "inbound_calls": inbound_non_test,
                "kind": kind,
                "line": attrs.get("line_start", 1),
                "name": graph.display_name(node),
                "reason": reason,
            })

    results.sort(
        key=lambda r: (0 if "decorator" in r["reason"] else 1, r["file"], r["line"], r["name"])
    )
    return results


def _compute_core_modules(graph: BlastGraph, scope: str = "repo") -> list[dict[str, Any]]:
    """Rank non-test modules by inbound dependent module count."""
    mod_graph = _build_module_import_graph(graph, scope=scope)
    results: list[dict[str, Any]] = []
    for mod, attrs in mod_graph.nodes(data=True):
        in_deg = mod_graph.in_degree(mod)
        out_deg = mod_graph.out_degree(mod)
        dependents = sorted(mod_graph.nodes[p]["file"] for p in mod_graph.predecessors(mod))
        results.append({
            "dependents": dependents,
            "file": attrs["file"],
            "inbound_modules": in_deg,
            "module": graph.display_name(mod),
            "outbound_modules": out_deg,
        })
    results.sort(key=lambda r: (-r["inbound_modules"], -r["outbound_modules"], r["file"]))
    return results


def _compute_shared_utilities(graph: BlastGraph, scope: str = "repo") -> list[dict[str, Any]]:
    """Rank non-test symbols by inbound non-test caller fan-in."""
    results: list[dict[str, Any]] = []
    for node, attrs in graph._graph.nodes(data=True):
        kind = attrs.get("kind", "")
        file_path = attrs.get("file", "")
        if kind == "module" or not file_path or is_test_file(file_path):
            continue
        if not _matches_scope(file_path, scope):
            continue

        caller_count, caller_files = _count_non_test_callers(graph, node)
        if caller_count > 0:
            results.append({
                "caller_count": caller_count,
                "calling_files": sorted(caller_files),
                "file": file_path,
                "kind": kind,
                "line": attrs.get("line_start", 1),
                "name": graph.display_name(node),
            })

    results.sort(
        key=lambda r: (
            -r["caller_count"],
            -len(r["calling_files"]),
            r["file"],
            r["line"],
            r["name"],
        )
    )
    return results


def _compute_critical_paths(
    graph: BlastGraph,
    scope: str = "repo",
    max_paths: int = DEFAULT_CAP,
) -> list[dict[str, Any]]:
    """Find shortest dependency paths from entry points to high fan-in symbols."""
    sym_graph = nx.DiGraph()
    for node, attrs in graph._graph.nodes(data=True):
        kind = attrs.get("kind", "")
        file_path = attrs.get("file", "")
        if kind == "module" or not file_path or is_test_file(file_path):
            continue
        if _matches_scope(file_path, scope):
            sym_graph.add_node(node, file=file_path, line=attrs.get("line_start", 1))

    for src, dst, attrs in graph.iter_edges():
        if attrs.get("edge_type") in _SYMBOL_EDGE_TYPES and src in sym_graph and dst in sym_graph:
            sym_graph.add_edge(src, dst)

    graph._ensure_symbol_indexes()

    def _match_node(item: dict[str, Any]) -> str | None:
        for node in graph._display_index.get(item["name"], []):
            if node not in sym_graph:
                continue
            attrs = sym_graph.nodes[node]
            if attrs.get("file") == item["file"] and attrs.get("line") == item["line"]:
                return node
        return None

    entries = [
        node
        for e in _compute_entry_points(graph, scope=scope)
        if (node := _match_node(e)) is not None
    ]
    shared = _compute_shared_utilities(graph, scope=scope)
    sinks = [
        node
        for u in shared
        if u["caller_count"] >= 2 and (node := _match_node(u)) is not None
    ]
    if not sinks:
        sinks = [
            node
            for u in shared[:10]
            if (node := _match_node(u)) is not None
        ]

    paths: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for entry in entries[:25]:
        for sink in sinks[:25]:
            if entry == sink or (entry, sink) in seen:
                continue
            try:
                path = nx.shortest_path(sym_graph, source=entry, target=sink)
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                continue
            if len(path) < 2:
                continue
            seen.add((entry, sink))
            display_path = [graph.display_name(node) for node in path]
            paths.append({
                "entry": graph.display_name(entry),
                "hops": len(path) - 1,
                "path": display_path,
                "target": graph.display_name(sink),
            })
            if len(paths) >= max_paths * 2:
                break
        if len(paths) >= max_paths * 2:
            break

    paths.sort(key=lambda p: (-p["hops"], p["entry"], p["target"]))
    return paths


def _compute_module_boundaries(graph: BlastGraph, scope: str = "repo") -> list[dict[str, Any]]:
    """Aggregate cross-boundary module dependency edges."""
    mod_graph = _build_module_import_graph(graph, scope=scope)
    grouped: dict[tuple[str, str], dict[str, Any]] = {}

    for src_mod, dst_mod, attrs in mod_graph.edges(data=True):
        src_file = mod_graph.nodes[src_mod]["file"]
        dst_file = mod_graph.nodes[dst_mod]["file"]
        src_b = _boundary_for_file(src_file)
        dst_b = _boundary_for_file(dst_file)
        if src_b == dst_b:
            continue
        key = (src_b, dst_b)
        entry = grouped.setdefault(
            key,
            {
                "confidence": attrs.get("confidence", "name-match-only"),
                "edge_count": 0,
                "sample_edges": [],
                "source_boundary": src_b,
                "target_boundary": dst_b,
            },
        )
        entry["edge_count"] += attrs.get("edge_count", 1)
        conf = attrs.get("confidence", "name-match-only")
        if CONFIDENCE_ORDER.get(conf, 99) < CONFIDENCE_ORDER.get(entry["confidence"], 99):
            entry["confidence"] = conf
        entry["sample_edges"].append({"from": src_file, "to": dst_file})

    results = list(grouped.values())
    for item in results:
        item["sample_edges"] = sorted(
            item["sample_edges"], key=lambda e: (e["from"], e["to"])
        )[:5]
    results.sort(key=lambda r: (-r["edge_count"], r["source_boundary"], r["target_boundary"]))
    return results


def _compute_circular_dependencies(graph: BlastGraph, scope: str = "repo") -> list[dict[str, Any]]:
    """Detect strongly connected components of size > 1 in the module import graph."""
    mod_graph = _build_module_import_graph(graph, scope=scope)
    cycles: list[dict[str, Any]] = []
    for scc in nx.strongly_connected_components(mod_graph):
        if len(scc) <= 1:
            continue
        files = sorted(mod_graph.nodes[m]["file"] for m in scc)
        modules = sorted(graph.display_name(m) for m in scc)
        cycles.append({
            "files": files,
            "modules": modules,
            "size": len(files),
        })
    cycles.sort(key=lambda c: (-c["size"], c["files"]))
    return cycles


def _compute_layers(
    graph: BlastGraph,
    scope: str = "repo",
    layer_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Infer architectural layers from import direction or evaluate configured layer_rules."""
    mod_graph = _build_module_import_graph(graph, scope=scope)
    condensation = nx.condensation(mod_graph)

    # Layer 0 = leaf/foundation modules (no outbound imports); higher layers depend on lower ones.
    depth_map: dict[int, int] = {}
    for scc_id in reversed(list(nx.topological_sort(condensation))):
        succs = list(condensation.successors(scc_id))
        depth_map[scc_id] = 0 if not succs else 1 + max(depth_map[s] for s in succs)

    inferred_layers: dict[int, list[str]] = defaultdict(list)
    for mod, attrs in mod_graph.nodes(data=True):
        scc_id = condensation.graph["mapping"][mod]
        lvl = depth_map.get(scc_id, 0)
        inferred_layers[lvl].append(attrs["file"])

    layers_list = [
        {"files": sorted(files), "layer": lvl}
        for lvl, files in sorted(inferred_layers.items(), reverse=True)
    ]

    violations: list[dict[str, Any]] = []
    configured = False
    if layer_rules is not None:
        order_raw = layer_rules.get("order")
        if order_raw is not None:
            if not isinstance(order_raw, list):
                raise ValueError("layer_rules['order'] must be a list of layer names")
            configured = True
            rank = {str(name): idx for idx, name in enumerate(order_raw)}
            for src_mod, dst_mod in mod_graph.edges():
                src_file = mod_graph.nodes[src_mod]["file"]
                dst_file = mod_graph.nodes[dst_mod]["file"]
                src_b = _boundary_for_file(src_file)
                dst_b = _boundary_for_file(dst_file)
                if src_b in rank and dst_b in rank and rank[src_b] > rank[dst_b]:
                    violations.append({
                        "from": src_file,
                        "from_layer": src_b,
                        "to": dst_file,
                        "to_layer": dst_b,
                    })
            violations.sort(key=lambda v: (v["from"], v["to"]))

    return {
        "configured": configured,
        "layers": layers_list,
        "violations": violations,
    }


def _truncate_list(items: list[Any], cap: int) -> tuple[list[Any], bool]:
    if len(items) > cap:
        return items[:cap], True
    return items, False


_LIST_VIEW_COMPUTERS: dict[str, Callable[[BlastGraph, str], list[dict[str, Any]]]] = {
    "entry_points": _compute_entry_points,
    "core_modules": _compute_core_modules,
    "shared_utilities": _compute_shared_utilities,
    "module_boundaries": _compute_module_boundaries,
    "circular_dependencies": _compute_circular_dependencies,
}


def get_architecture_view_result(
    graph: BlastGraph,
    view: str = "summary",
    scope: str = "repo",
    repo_root: Path | None = None,
    cap: int = DEFAULT_CAP,
    layer_rules: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute a deterministic, read-only architecture view from BlastGraph."""
    clean_view = (view or "summary").strip().lower()
    if clean_view not in VALID_VIEWS:
        raise ValueError(
            f"Unsupported architecture view {view!r}. Valid views: {', '.join(VALID_VIEWS)}"
        )
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    if layer_rules is not None and not isinstance(layer_rules, dict):
        raise ValueError("layer_rules must be a mapping when provided")

    norm_scope = normalize_scope(scope, repo_root=repo_root)

    if clean_view == "calibration":
        if repo_root is None:
            from blastradius.cache import DEFAULT_FACTOR_MAX_POINTS, MIN_CALIBRATION_RUNS

            return {
                "active": False,
                "calibrated_weights": dict(DEFAULT_FACTOR_MAX_POINTS),
                "confidence_stats": {},
                "default_weights": dict(DEFAULT_FACTOR_MAX_POINTS),
                "factor_stats": {},
                "min_runs_required": MIN_CALIBRATION_RUNS,
                "runs_count": 0,
                "scope": norm_scope,
                "truncated": False,
                "view": "calibration",
                "warnings": ["cannot load calibration without repo_root"],
            }
        from blastradius.verify import get_calibration_status_result

        cal = get_calibration_status_result(repo_root)
        cal["scope"] = norm_scope
        cal["view"] = "calibration"
        return cal

    if clean_view in _LIST_VIEW_COMPUTERS:
        raw = _LIST_VIEW_COMPUTERS[clean_view](graph, norm_scope)
        items, truncated = _truncate_list(raw, cap)
        return {
            "items": items,
            "scope": norm_scope,
            "total": len(raw),
            "truncated": truncated,
            "view": clean_view,
        }

    if clean_view == "critical_paths":
        raw = _compute_critical_paths(graph, scope=norm_scope, max_paths=cap)
        items, truncated = _truncate_list(raw, cap)
        return {
            "items": items,
            "scope": norm_scope,
            "total": len(raw),
            "truncated": truncated,
            "view": clean_view,
        }

    if clean_view == "layers":
        layer_data = _compute_layers(graph, scope=norm_scope, layer_rules=layer_rules)
        layers_capped, trunc_layers = _truncate_list(layer_data["layers"], cap)
        viol_capped, trunc_viol = _truncate_list(layer_data["violations"], cap)
        return {
            "configured": layer_data["configured"],
            "layers": layers_capped,
            "scope": norm_scope,
            "total_layers": len(layer_data["layers"]),
            "total_violations": len(layer_data["violations"]),
            "truncated": trunc_layers or trunc_viol,
            "view": clean_view,
            "violations": viol_capped,
        }

    summary_cap = min(cap, 10)
    entries = _compute_entry_points(graph, scope=norm_scope)
    core = _compute_core_modules(graph, scope=norm_scope)
    shared = _compute_shared_utilities(graph, scope=norm_scope)
    paths = _compute_critical_paths(graph, scope=norm_scope, max_paths=summary_cap)
    boundaries = _compute_module_boundaries(graph, scope=norm_scope)
    cycles = _compute_circular_dependencies(graph, scope=norm_scope)
    layers_data = _compute_layers(graph, scope=norm_scope, layer_rules=layer_rules)

    sections = {
        "circular_dependencies": cycles[:summary_cap],
        "core_modules": core[:summary_cap],
        "critical_paths": paths[:summary_cap],
        "entry_points": entries[:summary_cap],
        "layers": layers_data["layers"][:summary_cap],
        "layer_violations": layers_data["violations"][:summary_cap],
        "module_boundaries": boundaries[:summary_cap],
        "shared_utilities": shared[:summary_cap],
    }
    truncated = any(
        len(full) > summary_cap
        for full in (
            entries,
            core,
            shared,
            paths,
            boundaries,
            cycles,
            layers_data["layers"],
            layers_data["violations"],
        )
    )
    return {
        "counts": {
            "circular_dependencies": len(cycles),
            "core_modules": len(core),
            "critical_paths": len(paths),
            "entry_points": len(entries),
            "layer_violations": len(layers_data["violations"]),
            "layers": len(layers_data["layers"]),
            "module_boundaries": len(boundaries),
            "shared_utilities": len(shared),
        },
        "scope": norm_scope,
        "sections": sections,
        "truncated": truncated,
        "view": "summary",
    }
