"""Compact binary snapshot serialization for ResolutionResult and OwnershipIndex."""

from __future__ import annotations

from typing import Any

from blastradius.cache_codec import compact_dataclass, decode_compact_endpoint
from blastradius.canonical_edges import decode_db_contracts, decode_traced_http_calls
from blastradius.extractors.models import (
    NextRewrite,
    deserialize_component_prop_spec,
    deserialize_pydantic_model,
    deserialize_structured_type,
)
from blastradius.resolver import ResolutionResult, ResolvedEdge
from blastradius.service_ownership import OwnershipIndex
from blastradius.sqlite_errors import CORRUPT_DECODE_EXCS, CacheCorruptionError

RESOLVED_MAGIC = b"BRRS"


def _pack_edge(e: ResolvedEdge) -> list[Any]:
    row: list[Any] = [
        e.source_file,
        e.source_name,
        e.source_line,
        e.target_file,
        e.target_name,
        e.edge_type,
        e.confidence,
        e.snippet,
        e.is_mock,
        e.source_key,
        e.target_key,
        e.candidate_group,
    ]
    defaults = ("", False, "", "", "")
    trim = len(row)
    while trim > 7 and row[trim - 1] == defaults[trim - 8]:
        trim -= 1
    return row[:trim]


def _unpack_edge(row: list[Any], strings: list[str] | None = None) -> ResolvedEdge:
    if not isinstance(row, list) or len(row) < 7:
        raise CacheCorruptionError("truncated packed edge row")
    padded = list(row) + ["", False, "", "", ""][len(row) - 7 :]
    if strings is not None:
        for pos in (0, 1, 3, 4, 5, 6, 9, 10, 11):
            val = padded[pos]
            if isinstance(val, int):
                if val < 0 or val >= len(strings):
                    raise CacheCorruptionError("edge string table index out of range")
                padded[pos] = strings[val]
    return ResolvedEdge(
        source_file=str(padded[0]),
        source_name=str(padded[1]),
        source_line=int(padded[2]),
        target_file=str(padded[3]),
        target_name=str(padded[4]),
        edge_type=str(padded[5]),
        confidence=str(padded[6]),
        snippet=str(padded[7]),
        is_mock=bool(padded[8]),
        source_key=str(padded[9]),
        target_key=str(padded[10]),
        candidate_group=str(padded[11]),
    )


def serialize_resolved_snapshot(
    facts_digest: str,
    config_digest: str,
    resolution: ResolutionResult,
    ownership: OwnershipIndex,
    *,
    include_edges: bool = True,
) -> dict[str, Any]:
    """Serialize a full ResolutionResult and OwnershipIndex compactly for ``resolved.bin``."""
    return {
        "facts_digest": facts_digest,
        "config_digest": config_digest,
        "edges": [_pack_edge(e) for e in resolution.edges] if include_edges else [],
        "reexport_aliases": resolution.reexport_aliases,
        "candidate_targets": (
            {k: [[n, f] for n, f in v] for k, v in resolution.candidate_targets.items()}
            if include_edges
            else {}
        ),
        "resolved_routes": [
            [k[0], k[1], k[2], [compact_dataclass(ep) for ep in eps]]
            for k, eps in sorted(resolution.resolved_routes.items())
        ],
        "pydantic_models": {
            k: compact_dataclass(v) for k, v in resolution.pydantic_models.items()
        },
        "pydantic_models_by_key": {
            k: (
                v.model_symbol
                if v.model_symbol in resolution.pydantic_models
                else compact_dataclass(v)
            )
            for k, v in resolution.pydantic_models_by_key.items()
        },
        "jsx_prop_slots": resolution.jsx_prop_slots,
        "component_props": {
            k: compact_dataclass(v) for k, v in resolution.component_props.items()
        },
        "component_props_by_key": {
            k: (
                v.component_symbol
                if v.component_symbol in resolution.component_props
                else compact_dataclass(v)
            )
            for k, v in resolution.component_props_by_key.items()
        },
        "extra_client_endpoints": [
            compact_dataclass(ep) for ep in resolution.extra_client_endpoints
        ],
        "boundary_violations": [
            [v.client_file, v.server_file, list(v.import_chain), v.severity, v.reason]
            for v in resolution.boundary_violations
        ],
        "db_contracts": [compact_dataclass(r) for r in resolution.db_contracts],
        "structured_types": {
            k: compact_dataclass(v) for k, v in resolution.structured_types.items()
        },
        "structured_types_by_key": {
            k: compact_dataclass(v) for k, v in resolution.structured_types_by_key.items()
        },
        "warnings": list(resolution.warnings),
        "suppressed_client_sites": [
            [f, ln] for f, ln in sorted(resolution.suppressed_client_sites)
        ],
        "client_rewrite_evidence": [
            [k[0], k[1], k[2], k[3], dict(v)]
            for k, v in sorted(resolution.client_rewrite_evidence.items())
        ],
        "traced_http_calls": [
            [t.file, t.line, t.method, t.path, t.status, t.reason, t.receiver, t.symbol]
            for t in resolution.traced_http_calls
        ],
        "has_traced_http_calls": resolution.has_traced_http_calls,
        "nextjs_edge_range": resolution.nextjs_edge_range,
        "core_edge_end": resolution.core_edge_end,
        "fastapi_edge_range": resolution.fastapi_edge_range,
        "db_edge_range": resolution.db_edge_range,
        "unresolved_imports": (
            {k: list(v) for k, v in resolution.unresolved_imports.items()}
            if include_edges
            else {}
        ),
        "reexport_importers": (
            {k: list(v) for k, v in resolution.reexport_importers.items()}
            if include_edges
            else {}
        ),
        "ownership": {
            "file_service": ownership.file_service,
            "service_roots": sorted(ownership.service_roots),
            "frontend_service_hint": ownership.frontend_service_hint,
            "frontend_rewrites": {
                k: [[rw.source, rw.destination, rw.file, rw.line, svc] for rw, svc in v]
                for k, v in ownership.frontend_rewrites.items()
            },
            "frontend_root_of_file": ownership.frontend_root_of_file,
        },
    }


def deserialize_resolved_snapshot(
    data: dict[str, Any],
    facts_digest: str,
    config_digest: str,
    *,
    skip_edges: bool = False,
    pre_edges: list[ResolvedEdge] | None = None,
) -> tuple[ResolutionResult, OwnershipIndex] | None:
    """Reconstruct ``(ResolutionResult, OwnershipIndex)`` if digests match cleanly."""
    try:
        return _deserialize_resolved_snapshot_inner(
            data, facts_digest, config_digest, skip_edges=skip_edges, pre_edges=pre_edges
        )
    except CORRUPT_DECODE_EXCS as exc:
        raise CacheCorruptionError(f"corrupt resolved snapshot: {exc}") from exc


def _deserialize_resolved_snapshot_inner(
    data: dict[str, Any],
    facts_digest: str,
    config_digest: str,
    *,
    skip_edges: bool = False,
    pre_edges: list[ResolvedEdge] | None = None,
) -> tuple[ResolutionResult, OwnershipIndex] | None:
    if data.get("facts_digest") != facts_digest or data.get("config_digest") != config_digest:
        return None
    own_raw = data["ownership"]
    ownership = OwnershipIndex()
    ownership.file_service = {str(k): str(v) for k, v in own_raw["file_service"].items()}
    ownership.service_roots = frozenset(str(s) for s in own_raw["service_roots"])
    ownership.frontend_service_hint = {
        str(k): str(v) for k, v in own_raw["frontend_service_hint"].items()
    }
    ownership.frontend_rewrites = {
        str(k): tuple(
            (NextRewrite(str(r[0]), str(r[1]), str(r[2]), int(r[3])), str(r[4])) for r in v
        )
        for k, v in own_raw["frontend_rewrites"].items()
    }
    ownership.frontend_root_of_file = {
        str(k): str(v) for k, v in own_raw["frontend_root_of_file"].items()
    }
    if skip_edges:
        pm_map = {}
        cp_map = {}
    else:
        pm_map = {k: deserialize_pydantic_model(v) for k, v in data["pydantic_models"].items()}
        cp_map = {
            k: deserialize_component_prop_spec(v) for k, v in data["component_props"].items()
        }
    edge_strings = data.get("edge_strings")
    str_tbl = [str(s) for s in edge_strings] if isinstance(edge_strings, list) else None
    bv_rows = data["boundary_violations"]
    if bv_rows:
        from blastradius.extractors.nextjs_resolver import BoundaryViolation

        bvs = tuple(
            BoundaryViolation(
                str(b[0]), str(b[1]), tuple(str(x) for x in b[2]), str(b[3]), str(b[4])
            )
            for b in bv_rows
        )
    else:
        bvs = ()
    def _decode_by_key(raw: dict[str, Any], cached: dict[str, Any], sym_k: str, fn: Any) -> Any:
        return {
            k: cached[v]
            if isinstance(v, str) and v in cached
            else (cached[v[sym_k]] if isinstance(v, dict) and v.get(sym_k) in cached else fn(v))
            for k, v in raw.items()
        }

    res = ResolutionResult(
        edges=[] if skip_edges else (
            pre_edges if pre_edges is not None
            else [_unpack_edge(row, str_tbl) for row in data.get("edges", [])]
        ),
        reexport_aliases={str(k): str(v) for k, v in data["reexport_aliases"].items()},
        candidate_targets={} if skip_edges else {
            str(k): [(str(n), str(f)) for n, f in v]
            for k, v in data.get("candidate_targets", {}).items()
        },
        resolved_routes={
            (str(r[0]), int(r[1]), str(r[2])): [decode_compact_endpoint(ep) for ep in r[3]]
            for r in data["resolved_routes"]
        },
        pydantic_models=pm_map,
        pydantic_models_by_key=(
            {}
            if skip_edges
            else _decode_by_key(
                data["pydantic_models_by_key"], pm_map, "model_symbol", deserialize_pydantic_model
            )
        ),
        jsx_prop_slots={str(k): str(v) for k, v in data["jsx_prop_slots"].items()},
        component_props=cp_map,
        component_props_by_key=(
            {}
            if skip_edges
            else _decode_by_key(
                data["component_props_by_key"],
                cp_map,
                "component_symbol",
                deserialize_component_prop_spec,
            )
        ),
        extra_client_endpoints=tuple(
            decode_compact_endpoint(ep) for ep in data["extra_client_endpoints"]
        ),
        boundary_violations=bvs,
        db_contracts=decode_db_contracts(data["db_contracts"]),
        structured_types={
            k: deserialize_structured_type(v) for k, v in data["structured_types"].items()
        },
        structured_types_by_key={
            k: deserialize_structured_type(v) for k, v in data["structured_types_by_key"].items()
        },
        warnings=[str(w) for w in data["warnings"]],
        suppressed_client_sites=frozenset(
            (str(f), int(ln)) for f, ln in data["suppressed_client_sites"]
        ),
        client_rewrite_evidence={
            (str(r[0]), int(r[1]), str(r[2]), str(r[3])): dict(r[4])
            for r in data["client_rewrite_evidence"]
        },
        traced_http_calls=decode_traced_http_calls(data["traced_http_calls"]),
        has_traced_http_calls=bool(data.get("has_traced_http_calls", True)),
        nextjs_edge_range=(
            (int(data["nextjs_edge_range"][0]), int(data["nextjs_edge_range"][1]))
            if data.get("nextjs_edge_range") is not None else None
        ),
        core_edge_end=(
            int(data["core_edge_end"]) if data.get("core_edge_end") is not None else None
        ),
        fastapi_edge_range=(
            (int(data["fastapi_edge_range"][0]), int(data["fastapi_edge_range"][1]))
            if data.get("fastapi_edge_range") is not None else None
        ),
        db_edge_range=(
            (int(data["db_edge_range"][0]), int(data["db_edge_range"][1]))
            if data.get("db_edge_range") is not None else None
        ),
        unresolved_imports={
            str(k): tuple(str(x) for x in v)
            for k, v in data.get("unresolved_imports", {}).items()
        },
        reexport_importers={
            str(k): tuple(str(x) for x in v)
            for k, v in data.get("reexport_importers", {}).items()
        },
    )
    if skip_edges:
        object.__setattr__(
            res,
            "_lazy_pm_data",
            (
                data["pydantic_models"],
                data["pydantic_models_by_key"],
                data["component_props"],
                data["component_props_by_key"],
            ),
        )
    return res, ownership
