"""Independent storage representation and warm-load probes."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import sys
from typing import Any


def inspect_graph(root: Path, *, edges: bool) -> dict[str, Any]:
    from blastradius.snapshot_service import ensure_graph_state, last_cache_behavior

    calls: Counter[str] = Counter()
    watched = {"resolve_references", "resolve_incremental", "materialize_all", "index_repo"}

    def count(frame: Any, event: str, arg: Any) -> None:
        if event == "call" and frame.f_code.co_name in watched:
            calls[frame.f_code.co_name] += 1

    previous = sys.getprofile()
    try:
        if not edges:
            sys.setprofile(count)
        graph, warnings, stale = ensure_graph_state(root, persist_cache=True)
    finally:
        sys.setprofile(previous)
    facts = graph._file_facts
    snap = graph._lazy_snap
    out: dict[str, Any] = {
        "mode": last_cache_behavior(), "stages": dict(calls),
        "hydrated": len(getattr(facts, "_loaded", facts)), "files": len(facts),
        "networkx": "networkx" in sys.modules or graph._nx_graph is not None,
        "edge_rows_loaded": isinstance(snap, dict) and "edge_rows" in snap,
        "warnings": len(warnings), "stale": stale, "nodes": graph.snapshot_node_count,
        "canonical_edges": graph.canonical_edge_count, "edges": graph.canonical_edge_count,
        "expanded_edges": graph.expanded_edge_count,
    }
    if not edges:
        return out
    from blastradius.canonical_edges import unpack_canonical_edges

    if not isinstance(snap, dict):
        raise ValueError("No persisted graph to reconcile")
    raw = graph.resolution._lazy_raw_edges_loader()
    rows, groups = raw["edge_rows"], raw["candidate_sources"]
    extras = raw["extra_res_edges"]
    counts = {
        "edge_row_count": len(rows), "cand_source_count": sum(map(len, groups.values())),
        "extra_res_count": len(extras), "res_edge_count": graph.expanded_edge_count,
    }
    actual = unpack_canonical_edges(raw, snap, counts)
    seen = bytearray(len(actual))
    duplicates = 0
    mismatched = 0
    contracts = 0
    confidence: Counter[str] = Counter()

    def observe(order: int, tier: str) -> None:
        nonlocal duplicates, mismatched
        if not 0 <= order < len(actual):
            raise ValueError("Invalid resolver ordinal")
        duplicates += seen[order]
        seen[order] = 1
        mismatched += int(actual[order].confidence != tier)
        confidence[tier] += 1

    for row in rows:
        if row[2] == "api_contract":
            contracts += 1
        else:
            observe(row[9], row[3])
    for sources in groups.values():
        for item in sources:
            observe(item[7], item[2])
    for order, _ in extras:
        observe(order, actual[order].confidence)
    out.update(counts, contracts=contracts, missing_ordinals=seen.count(0),
               duplicate_ordinals=duplicates, mismatched_confidence=mismatched,
               confidence=dict(confidence))
    return out


def valid_rows(p: dict[str, Any]) -> bool:
    n = p["res_edge_count"]
    tiers = p["confidence"]
    return (
        p["edges"] == p["canonical_edges"] == p["edge_row_count"]
        and 0 < p["edges"] < 500_000 and n == p["expanded_edges"]
        and n == p["edges"] - p["contracts"] + p["cand_source_count"] + p["extra_res_count"]
        and sum(tiers.values()) == n
        and all(tiers.get(t, 0) > 0 for t in ("direct", "via-import", "name-match-only"))
        and p["missing_ordinals"] == p["duplicate_ordinals"] == p["mismatched_confidence"] == 0
        and not p["networkx"]
    )


def diagnostic_command(repo: Path, *, edges: bool) -> list[str]:
    code = (
        "import json,sys;from pathlib import Path;"
        f"sys.path.insert(0,{str(Path(__file__).parent.resolve())!r});"
        "from graph_checks import inspect_graph;"
        f"print(json.dumps(inspect_graph(Path({str(repo)!r}),edges={edges})))"
    )
    return [sys.executable, "-c", code]


def warm_valid(record: dict[str, Any]) -> bool:
    p = record.get("payload", {})
    return (
        record.get("status") == "PASS"
        and p.get("mode", {}).get("mode") == "persistent_restoration"
        and p.get("files") == 8883 and p.get("hydrated") == 0
        and p.get("networkx") is False and p.get("edge_rows_loaded") is False
        and p.get("stages") == {}
    )
