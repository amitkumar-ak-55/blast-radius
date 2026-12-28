"""Integer-interned graph snapshot serialization for fast warm BlastGraph loading."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from blastradius.cache_codec import compact_dataclass, decode_compact_endpoint
from blastradius.identity import DeclarationIndex
from blastradius.indexer import EnvKeyRef, StateAccess
from blastradius.lazy_graph_view import (
    IndexedSnapView,
    LazyCandidateSources,
    build_file_dependency_index,
    edge_row_to_pair,
    ensure_snap_edges_loaded,
    node_row_to_dict,
)
from blastradius.sqlite_errors import CORRUPT_DECODE_EXCS, CacheCorruptionError

if TYPE_CHECKING:
    import networkx as nx
    from blastradius.graph import BlastGraph


def serialize_prebuilt_graph(graph: BlastGraph) -> dict[str, Any]:
    """Serialize BlastGraph nodes, edges, and contract indexes with integer node IDs."""
    if graph._nx_graph is None and graph._lazy_snap is not None:
        ensure_snap_edges_loaded(graph._lazy_snap)
        return graph._lazy_snap
    node_ids: list[str] = []
    id_to_idx: dict[str, int] = {}
    node_rows: list[list[Any]] = []
    _node_defaults: tuple[Any, ...] = ("", [], {}, "", [])
    for nid, data in graph._graph.nodes(data=True):
        idx = len(node_ids)
        id_to_idx[nid] = idx
        node_ids.append(nid)
        nrow: list[Any] = [
            data.get("display_name", nid),
            data.get("file", ""),
            int(data.get("line_start", 0)),
            int(data.get("line_end", 0)),
            data.get("kind", "function"),
            data.get("signature", ""),
            data.get("docstring", ""),
            list(data.get("decorators") or []),
            dict(data.get("parameter_annotations") or {}),
            data.get("return_annotation", ""),
            list(data.get("base_classes") or []),
        ]
        trim = len(nrow)
        while trim > 6 and nrow[trim - 1] == _node_defaults[trim - 7]:
            trim -= 1
        node_rows.append(nrow[:trim])

    file_to_idx: dict[str, int] = {}
    file_table: list[str] = []

    def _fidx(fp: str) -> int:
        idx = file_to_idx.get(fp)
        if idx is None:
            idx = len(file_table)
            file_to_idx[fp] = idx
            file_table.append(fp)
        return idx

    edge_rows: list[list[Any]] = []
    for src, dst, data in graph._graph.edges(data=True):
        s_idx = id_to_idx[src]
        d_idx = id_to_idx[dst]
        sf = str(data.get("source_file", ""))
        tf = str(data.get("target_file", ""))
        sf_val: int | str = "" if sf == node_rows[s_idx][1] else _fidx(sf)
        tf_val: int | str = "" if tf == node_rows[d_idx][1] else _fidx(tf)
        row: list[Any] = [
            s_idx,
            d_idx,
            data.get("edge_type", "call"),
            data.get("confidence", "direct"),
            int(data.get("source_line", data.get("line", 0))),
            sf_val,
            tf_val,
            data.get("snippet", ""),
            bool(data.get("is_mock", False)),
            int(data.get("_order", 0)),
        ]
        edge_rows.append(row)

    cand_sources = {
        group: [
            [
                id_to_idx[src],
                d.get("edge_type", "call"),
                d.get("confidence", "name-match-only"),
                int(d.get("source_line", d.get("line", 0))),
                _fidx(str(d.get("source_file", ""))),
                d.get("snippet", ""),
                bool(d.get("is_mock", False)),
                int(d.get("_order", 0)),
            ]
            for src, d in items
            if src in id_to_idx
        ]
        for group, items in graph._candidate_sources.items()
    }
    cand_groups = [
        [id_to_idx[nid], list(groups)]
        for nid, groups in graph._candidate_groups.items()
        if nid in id_to_idx
    ]
    env_by_key = {
        k: [[e.key, e.file, e.line, e.enclosing_function, e.access_kind, e.snippet] for e in refs]
        for k, refs in graph._env_by_key.items()
    }
    state_by_key = [
        [
            k[0],
            k[1],
            [
                [s.symbol_name, s.file, s.line, s.enclosing_function, s.access_kind, s.snippet]
                for s in refs
            ],
        ]
        for k, refs in graph._state_by_key.items()
    ]
    endpoints_by_norm_path = {
        p: [[compact_dataclass(ep), mounted] for ep, mounted in items]
        for p, items in graph._endpoints_by_norm_path.items()
    }
    accepted_http_contracts = {
        p: [
            [compact_dataclass(c_ep), compact_dataclass(s_ep), mounted]
            for c_ep, s_ep, mounted in items
        ]
        for p, items in graph._accepted_http_contracts.items()
    }
    dependency_file_index = build_file_dependency_index(
        node_ids, node_rows, edge_rows, cand_sources, file_table
    )
    return {
        "file_table": file_table,
        "node_ids": node_ids,
        "node_rows": node_rows,
        "edge_rows": edge_rows,
        "decl_counts": {k: v for k, v in graph._decl_counts.items() if v != 1},
        "identity_collisions": graph.identity_collisions,
        "module_keys": graph._identity.module_keys,
        "candidate_sources": cand_sources,
        "candidate_groups": cand_groups,
        "env_by_key": env_by_key,
        "state_by_key": state_by_key,
        "endpoints_by_norm_path": endpoints_by_norm_path,
        "accepted_http_contracts": accepted_http_contracts,
        "dependency_file_index": dependency_file_index,
        "dependency_file_index_version": 1,
    }


def materialize_nx_graph(nx_graph: nx.MultiDiGraph, snap: dict[str, Any]) -> None:
    """Materialize NetworkX nodes and edges from a prebuilt snapshot on demand."""
    try:
        node_ids: list[str] = snap["node_ids"]
        node_rows: list[list[Any]] = snap["node_rows"]
        bulk_nodes: list[tuple[str, dict[str, Any]]] = [
            (nid, node_row_to_dict(nid, row))
            for nid, row in zip(node_ids, node_rows, strict=True)
        ]
        nx_graph.add_nodes_from(bulk_nodes)
        ensure_snap_edges_loaded(snap)
        ftbl: list[str] | None = snap.get("file_table")
        bulk_edges = [
            edge_row_to_pair(erow, node_ids, node_rows, ftbl)
            for erow in snap["edge_rows"]
        ]
        nx_graph.add_edges_from(bulk_edges)
    except CORRUPT_DECODE_EXCS as exc:
        raise CacheCorruptionError(f"corrupt graph snapshot during materialize: {exc}") from exc


def populate_symbol_indexes(graph: BlastGraph) -> None:
    """Build symbol lookup indexes on a restored BlastGraph when first needed."""
    if graph._snap_indexes_built or graph._lazy_snap is None:
        return
    snap = graph._lazy_snap
    try:
        node_ids: list[str] = snap["node_ids"]
        node_rows: list[list[Any]] = snap["node_rows"]
        if len(node_ids) != len(node_rows) or any(len(r) < 5 for r in node_rows):
            raise CacheCorruptionError("corrupt node rows in snapshot")
    except CORRUPT_DECODE_EXCS as exc:
        raise CacheCorruptionError(f"corrupt symbol index snapshot: {exc}") from exc
    identity = graph._identity
    lazy_refs: dict[str, tuple[str, str]] = {}
    disp_idx = graph._display_index
    by_qn = identity.by_qname
    by_fqn = identity.by_file_qname
    bare_idx = graph._bare_name_index
    f2s = graph._file_to_symbols
    for nid, row in zip(node_ids, node_rows, strict=True):
        disp = row[0]
        file_path = row[1]
        kind = row[4]
        db = disp_idx.get(disp)
        if db is None:
            disp_idx[disp] = [nid]
        else:
            db.append(nid)
        if kind not in ("jsx_prop_slot", "db_table_slot") and not nid.startswith("TABLE:"):
            lazy_refs[nid] = (file_path, disp)
            qb = by_qn.get(disp)
            if qb is None:
                by_qn[disp] = [nid]
            else:
                qb.append(nid)
            if kind != "module":
                fq = (file_path, disp)
                if fq not in by_fqn:
                    by_fqn[fq] = nid
                bare = disp.rsplit(".", 1)[-1]
                bb = bare_idx.get(bare)
                if bb is None:
                    bare_idx[bare] = [nid]
                else:
                    bb.append(nid)
                fb = f2s.get(file_path)
                if fb is None:
                    f2s[file_path] = [nid]
                else:
                    fb.append(nid)
    identity._lazy_ref_nodes = lazy_refs
    graph._snap_indexes_built = True


def restore_graph_from_snapshot(graph: BlastGraph, snap: dict[str, Any]) -> None:
    """Populate a BlastGraph from a serialized snapshot without touching FileFacts."""
    try:
        node_ids: list[str] = snap["node_ids"]
        node_rows: list[list[Any]] = snap["node_rows"]
        if (
            not isinstance(node_ids, list)
            or not isinstance(node_rows, list)
            or len(node_ids) != len(node_rows)
            or any(not isinstance(r, list) or len(r) < 6 for r in node_rows)
        ):
            raise CacheCorruptionError("corrupt node table in snapshot")
        identity = DeclarationIndex({})
        identity.module_keys = {str(k): str(v) for k, v in snap.get("module_keys", {}).items()}
        identity.collisions = {
            str(k): [str(f) for f in v] for k, v in snap.get("identity_collisions", {}).items()
        }

        graph._decl_counts = {str(k): int(v) for k, v in snap.get("decl_counts", {}).items()}
        graph.identity_collisions = dict(identity.collisions)

        k2n = {nid: nid for nid in node_ids}
        graph._key_to_node = k2n
        graph._node_to_key = k2n
        node_idx = {nid: idx for idx, nid in enumerate(node_ids)}
        graph._identity = identity
        graph._lazy_snap = snap
        graph._snap_view = IndexedSnapView(snap, node_idx)
        graph._snap_indexes_built = False
        graph._candidate_sources = LazyCandidateSources(node_ids, snap)
        raw_counts = snap.get("canonical_edge_counts")
        if isinstance(raw_counts, dict):
            graph._canonical_edge_counts = {
                str(key): int(value) for key, value in raw_counts.items()
            }
        graph._candidate_groups = {
            node_ids[int(idx)]: [str(g) for g in groups]
            for idx, groups in snap.get("candidate_groups", [])
        }
        graph._env_by_key = {
            str(k): [
                EnvKeyRef(str(e[0]), str(e[1]), int(e[2]), str(e[3]), str(e[4]), str(e[5]))
                for e in refs
            ]
            for k, refs in snap.get("env_by_key", {}).items()
        }
        graph._state_by_key = {
            (str(item[0]), str(item[1])): [
                StateAccess(str(s[0]), str(s[1]), int(s[2]), str(s[3]), str(s[4]), str(s[5]))
                for s in item[2]
            ]
            for item in snap.get("state_by_key", [])
        }
        graph._endpoints_by_norm_path = {
            str(p): [(decode_compact_endpoint(ep), bool(mounted)) for ep, mounted in items]
            for p, items in snap.get("endpoints_by_norm_path", {}).items()
        }
        graph._accepted_http_contracts = {
            str(p): [
                (
                    decode_compact_endpoint(c_ep),
                    decode_compact_endpoint(s_ep),
                    bool(mounted),
                )
                for c_ep, s_ep, mounted in items
            ]
            for p, items in snap.get("accepted_http_contracts", {}).items()
        }
    except CORRUPT_DECODE_EXCS as exc:
        raise CacheCorruptionError(f"corrupt graph snapshot: {exc}") from exc
