"""Unified canonical edge packing and unpacking for SQLite snapshot storage."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from blastradius.sqlite_errors import CacheCorruptionError

if TYPE_CHECKING:
    from blastradius.resolver import ResolutionResult, ResolvedEdge


def _intern_file(path: str, file_table: list[str], file_to_idx: dict[str, int]) -> int:
    idx = file_to_idx.get(path)
    if idx is None:
        idx = len(file_table)
        file_to_idx[path] = idx
        file_table.append(path)
    return idx


def _normalize_prebuilt_edges(
    prebuilt: dict[str, Any],
) -> tuple[list[str], list[list[Any]], dict[str, list[list[Any]]]]:
    """Ensure ``edge_rows`` and ``candidate_sources`` use interned ``file_table`` indices."""
    file_table: list[str] = [str(f) for f in prebuilt.get("file_table", [])]
    file_to_idx = {f: i for i, f in enumerate(file_table)}
    node_rows: list[list[Any]] = prebuilt["node_rows"]

    norm_rows: list[list[Any]] = []
    for erow in prebuilt.get("edge_rows", []):
        r = list(erow)
        s_idx = int(r[0])
        d_idx = int(r[1])
        if isinstance(r[5], str) and r[5] != "":
            sf = r[5]
            r[5] = "" if sf == node_rows[s_idx][1] else _intern_file(sf, file_table, file_to_idx)
        if isinstance(r[6], str) and r[6] != "":
            tf = r[6]
            r[6] = "" if tf == node_rows[d_idx][1] else _intern_file(tf, file_table, file_to_idx)
        norm_rows.append(r)

    norm_cands: dict[str, list[list[Any]]] = {}
    for group, items in prebuilt.get("candidate_sources", {}).items():
        out_items: list[list[Any]] = []
        for item in items:
            c = list(item)
            if isinstance(c[4], str):
                c[4] = _intern_file(c[4], file_table, file_to_idx)
            out_items.append(c)
        norm_cands[str(group)] = out_items

    return file_table, norm_rows, norm_cands


def pack_canonical_edges(
    resolution: ResolutionResult,
    prebuilt: dict[str, Any],
    pack_edge_fn: Any,
) -> tuple[dict[str, Any], dict[str, int]]:
    """Pack one unified canonical edge payload backing both graph and resolver."""
    file_table, edge_rows, candidate_sources = _normalize_prebuilt_edges(prebuilt)
    node_ids: list[str] = prebuilt["node_ids"]
    node_rows: list[list[Any]] = prebuilt["node_rows"]
    total_res = len(resolution.edges)

    covered: set[int] = set()
    for erow in edge_rows:
        order = int(erow[9])
        if 0 <= order < total_res and str(erow[2]) != "api_contract":
            s_idx, d_idx = int(erow[0]), int(erow[1])
            edge = resolution.edges[order]
            sf = str(node_rows[s_idx][1]) if erow[5] == "" else file_table[int(erow[5])]
            tf = str(node_rows[d_idx][1]) if erow[6] == "" else file_table[int(erow[6])]
            if (
                edge.source_name == str(node_rows[s_idx][0])
                and edge.target_name == str(node_rows[d_idx][0])
                and edge.source_file == sf
                and edge.target_file == tf
                and (not edge.source_key or edge.source_key == node_ids[s_idx])
                and (not edge.target_key or edge.target_key == node_ids[d_idx])
            ):
                covered.add(order)
    for group, items in candidate_sources.items():
        for item in items:
            order = int(item[7])
            if 0 <= order < total_res:
                edge = resolution.edges[order]
                s_idx = int(item[0])
                sf = file_table[int(item[4])] if isinstance(item[4], int) else str(item[4])
                if (
                    edge.candidate_group == group
                    and edge.source_name == str(node_rows[s_idx][0])
                    and edge.source_file == sf
                    and (not edge.source_key or edge.source_key == node_ids[s_idx])
                ):
                    covered.add(order)

    extra_res_edges = [
        [idx, pack_edge_fn(edge)]
        for idx, edge in enumerate(resolution.edges)
        if idx not in covered
    ]
    cand_targets = {
        k: [[n, f] for n, f in v] for k, v in resolution.candidate_targets.items()
    }
    unres_imports = {k: list(v) for k, v in resolution.unresolved_imports.items()}
    reexp_imps = {k: list(v) for k, v in resolution.reexport_importers.items()}
    edge_payload: dict[str, Any] = {
        "file_table": file_table,
        "edge_rows": edge_rows,
        "candidate_sources": candidate_sources,
        "extra_res_edges": extra_res_edges,
        "candidate_targets": cand_targets,
        "unresolved_imports": unres_imports,
        "reexport_importers": reexp_imps,
    }
    counts = {
        "res_edge_count": total_res,
        "edge_row_count": len(edge_rows),
        "cand_source_count": sum(len(v) for v in candidate_sources.values()),
        "extra_res_count": len(extra_res_edges),
    }
    return edge_payload, counts


def unpack_canonical_edges(
    edge_payload: dict[str, Any],
    prebuilt: dict[str, Any],
    counts: dict[str, int] | None,
    *,
    build_res_edges: bool = True,
) -> list[ResolvedEdge]:
    """Validate and unpack canonical edge payload into ``prebuilt`` and ``ResolvedEdge``s."""
    from blastradius.resolved_codec import _unpack_edge
    from blastradius.resolver import ResolvedEdge

    for req in ("file_table", "edge_rows", "candidate_sources"):
        if req not in edge_payload:
            raise CacheCorruptionError(f"missing canonical edge key {req!r}")
    file_table = edge_payload["file_table"]
    edge_rows = edge_payload["edge_rows"]
    candidate_sources = edge_payload["candidate_sources"]
    extra_res_edges = edge_payload.get("extra_res_edges", [])
    if (
        not isinstance(file_table, list)
        or not isinstance(edge_rows, list)
        or not isinstance(candidate_sources, dict)
        or not isinstance(extra_res_edges, list)
    ):
        raise CacheCorruptionError("invalid canonical edge payload types")
    if any(not isinstance(erow, list) or len(erow) < 10 for erow in edge_rows):
        raise CacheCorruptionError("truncated canonical edge row")
    if any(
        not isinstance(v, list) or any(not isinstance(it, list) or len(it) < 8 for it in v)
        for v in candidate_sources.values()
    ):
        raise CacheCorruptionError("truncated canonical candidate row")

    if counts is not None:
        if not isinstance(counts, dict):
            raise CacheCorruptionError("invalid canonical edge counts")
        cand_count = sum(len(v) for v in candidate_sources.values())
        if (
            len(edge_rows) != int(counts.get("edge_row_count", -1))
            or cand_count != int(counts.get("cand_source_count", -1))
            or len(extra_res_edges) != int(counts.get("extra_res_count", -1))
        ):
            raise CacheCorruptionError("canonical edge count mismatch")

    node_ids: list[str] = prebuilt.get("node_ids", [])
    node_rows: list[list[Any]] = prebuilt.get("node_rows", [])
    if not isinstance(node_ids, list) or not isinstance(node_rows, list) or (
        len(node_ids) != len(node_rows)
    ):
        raise CacheCorruptionError("corrupt canonical prebuilt nodes")
    n_nodes, n_files = len(node_ids), len(file_table)
    for erow in edge_rows:
        s_idx, d_idx = int(erow[0]), int(erow[1])
        if not (0 <= s_idx < n_nodes and 0 <= d_idx < n_nodes):
            raise CacheCorruptionError("canonical edge node index out of range")
        if len(node_rows[s_idx]) < 6 or len(node_rows[d_idx]) < 6:
            raise CacheCorruptionError("corrupt canonical node row")
        if erow[5] != "" and (not isinstance(erow[5], int) or not (0 <= erow[5] < n_files)):
            raise CacheCorruptionError("canonical edge source file index out of range")
        if erow[6] != "" and (not isinstance(erow[6], int) or not (0 <= erow[6] < n_files)):
            raise CacheCorruptionError("canonical edge target file index out of range")
    for items in candidate_sources.values():
        for item in items:
            s_idx = int(item[0])
            if not (0 <= s_idx < n_nodes) or len(node_rows[s_idx]) < 6:
                raise CacheCorruptionError("canonical candidate node index out of range")
            if isinstance(item[4], int) and not (0 <= item[4] < n_files):
                raise CacheCorruptionError("canonical candidate file index out of range")

    prebuilt["file_table"] = file_table
    prebuilt["edge_rows"] = edge_rows
    prebuilt["candidate_sources"] = candidate_sources

    if not build_res_edges:
        return []

    res_count = int(counts["res_edge_count"]) if counts is not None else 0
    out: list[ResolvedEdge | None] = [None] * res_count

    for erow in edge_rows:
        order = int(erow[9])
        if order < 0 or str(erow[2]) == "api_contract":
            continue
        if order >= res_count:
            raise CacheCorruptionError("edge order index out of range")
        s_idx, d_idx = int(erow[0]), int(erow[1])
        sf = str(node_rows[s_idx][1]) if erow[5] == "" else str(file_table[int(erow[5])])
        tf = str(node_rows[d_idx][1]) if erow[6] == "" else str(file_table[int(erow[6])])
        out[order] = ResolvedEdge(
            source_file=sf,
            source_name=str(node_rows[s_idx][0]),
            source_line=int(erow[4]),
            target_file=tf,
            target_name=str(node_rows[d_idx][0]),
            edge_type=str(erow[2]),
            confidence=str(erow[3]),
            snippet=str(erow[7]),
            is_mock=bool(erow[8]),
            source_key=str(node_ids[s_idx]),
            target_key=str(node_ids[d_idx]),
            candidate_group="",
        )

    for group, items in candidate_sources.items():
        for item in items:
            order = int(item[7])
            if order < 0 or order >= res_count:
                raise CacheCorruptionError("candidate edge order index out of range")
            s_idx = int(item[0])
            sf = str(file_table[int(item[4])]) if isinstance(item[4], int) else str(item[4])
            out[order] = ResolvedEdge(
                source_file=sf,
                source_name=str(node_rows[s_idx][0]),
                source_line=int(item[3]),
                target_file="",
                target_name="",
                edge_type=str(item[1]),
                confidence=str(item[2]),
                snippet="",
                is_mock=bool(item[6]),
                source_key=str(node_ids[s_idx]),
                target_key="",
                candidate_group=str(group),
            )

    for item in extra_res_edges:
        if not isinstance(item, list) or len(item) < 2:
            raise CacheCorruptionError("truncated extra edge entry")
        order = int(item[0])
        if order < 0 or order >= res_count:
            raise CacheCorruptionError("extra edge order index out of range")
        out[order] = _unpack_edge(item[1])

    if any(edge is None for edge in out):
        raise CacheCorruptionError("incomplete canonical edge reconstruction")
    return [edge for edge in out if edge is not None]


def decode_db_contracts(raw_list: list[dict[str, Any]]) -> tuple[Any, ...]:
    """Decode compact ``DbContractRecord`` list."""
    from blastradius.extractors.db_resolver import DbContractRecord

    return tuple(
        DbContractRecord(
            table_name=str(r["table_name"]), role=str(r["role"]),
            file=str(r.get("file", "")), line=int(r.get("line", 0)),
            symbol=str(r.get("symbol", "")), confidence=str(r.get("confidence", "")),
            column_name=None if r.get("column_name") is None else str(r["column_name"]),
            access_kind=str(r.get("access_kind", "")),
        )
        for r in raw_list
    )


def decode_traced_http_calls(raw_list: list[list[Any]]) -> tuple[Any, ...]:
    """Decode compact ``TracedHttpCall`` tuple."""
    from typing import Literal, cast

    from blastradius.http_wrapper_trace import TracedHttpCall

    return tuple(
        TracedHttpCall(
            str(t[0]), int(t[1]), str(t[2]), str(t[3]),
            cast(Literal["resolved", "indeterminate"], str(t[4])),
            str(t[5]), str(t[6]), str(t[7]),
        )
        for t in raw_list
    )
