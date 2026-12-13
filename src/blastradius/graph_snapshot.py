"""Integer-interned graph snapshot serialization for fast warm BlastGraph loading."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from blastradius.cache_codec import compact_dataclass, decode_compact_endpoint
from blastradius.identity import DeclarationIndex, DeclRef
from blastradius.indexer import EnvKeyRef, StateAccess, language_for_file

if TYPE_CHECKING:
    from blastradius.graph import BlastGraph


def serialize_prebuilt_graph(graph: BlastGraph) -> dict[str, Any]:
    """Serialize BlastGraph nodes, edges, and contract indexes with integer node IDs."""
    node_ids: list[str] = []
    id_to_idx: dict[str, int] = {}
    node_rows: list[list[Any]] = []
    for nid, data in graph._graph.nodes(data=True):
        idx = len(node_ids)
        id_to_idx[nid] = idx
        node_ids.append(nid)
        node_rows.append([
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
        ])

    edge_rows: list[list[Any]] = []
    for src, dst, data in graph._graph.edges(data=True):
        row: list[Any] = [
            id_to_idx[src],
            id_to_idx[dst],
            data.get("edge_type", "call"),
            data.get("confidence", "direct"),
            int(data.get("source_line", data.get("line", 0))),
            data.get("source_file", ""),
            data.get("target_file", ""),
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
                d.get("source_file", ""),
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
            [compact_dataclass(s_ep), compact_dataclass(c_ep), mounted]
            for s_ep, c_ep, mounted in items
        ]
        for p, items in graph._accepted_http_contracts.items()
    }
    return {
        "node_ids": node_ids,
        "node_rows": node_rows,
        "edge_rows": edge_rows,
        "decl_counts": graph._decl_counts,
        "identity_collisions": graph.identity_collisions,
        "module_keys": graph._identity.module_keys,
        "candidate_sources": cand_sources,
        "candidate_groups": cand_groups,
        "env_by_key": env_by_key,
        "state_by_key": state_by_key,
        "endpoints_by_norm_path": endpoints_by_norm_path,
        "accepted_http_contracts": accepted_http_contracts,
    }


def restore_graph_from_snapshot(graph: BlastGraph, snap: dict[str, Any]) -> None:
    """Populate a BlastGraph from a serialized snapshot without touching FileFacts."""
    node_ids: list[str] = snap["node_ids"]
    node_rows: list[list[Any]] = snap["node_rows"]

    identity = DeclarationIndex({})
    identity.module_keys = {str(k): str(v) for k, v in snap.get("module_keys", {}).items()}
    identity.collisions = {
        str(k): [str(f) for f in v] for k, v in snap.get("identity_collisions", {}).items()
    }

    graph._decl_counts = {str(k): int(v) for k, v in snap.get("decl_counts", {}).items()}
    graph.identity_collisions = dict(identity.collisions)

    bulk_nodes: list[tuple[str, dict[str, Any]]] = []
    for nid, row in zip(node_ids, node_rows, strict=True):
        disp = str(row[0])
        file_path = str(row[1])
        kind = str(row[4])
        attrs: dict[str, Any] = {
            "display_name": disp,
            "key": nid,
            "file": file_path,
            "line_start": int(row[2]),
            "line_end": int(row[3]),
            "kind": kind,
            "signature": str(row[5]),
            "docstring": str(row[6]),
            "decorators": row[7],
            "parameter_annotations": row[8],
            "return_annotation": str(row[9]),
            "base_classes": row[10],
        }
        bulk_nodes.append((nid, attrs))
        graph._key_to_node[nid] = nid
        graph._node_to_key[nid] = nid
        graph._display_index.setdefault(disp, []).append(nid)
        if kind not in ("jsx_prop_slot", "db_table_slot") and not nid.startswith("TABLE:"):
            lang = language_for_file(file_path) if file_path else "python"
            identity._refs[nid] = DeclRef(
                key=nid, language=lang, file=file_path, qualified_name=disp
            )
            identity.by_qname.setdefault(disp, []).append(nid)
            if kind != "module":
                identity.by_file_qname.setdefault((file_path, disp), nid)
                bare = disp.rsplit(".", 1)[-1]
                graph._bare_name_index.setdefault(bare, []).append(nid)
                graph._file_to_symbols.setdefault(file_path, []).append(nid)
    graph._identity = identity
    graph._graph.add_nodes_from(bulk_nodes)

    bulk_edges: list[tuple[str, str, dict[str, Any]]] = []
    for erow in snap["edge_rows"]:
        src_id = node_ids[int(erow[0])]
        dst_id = node_ids[int(erow[1])]
        e_attrs: dict[str, Any] = {
            "edge_type": str(erow[2]),
            "confidence": str(erow[3]),
            "source_line": int(erow[4]),
            "source_file": str(erow[5]),
            "target_file": str(erow[6]),
            "snippet": str(erow[7]),
            "is_mock": bool(erow[8]),
            "source_key": src_id,
            "target_key": dst_id,
            "_order": int(erow[9]),
        }
        bulk_edges.append((src_id, dst_id, e_attrs))
    graph._graph.add_edges_from(bulk_edges)

    graph._candidate_sources = {
        str(group): [
            (
                node_ids[int(item[0])],
                {
                    "edge_type": str(item[1]),
                    "confidence": str(item[2]),
                    "source_line": int(item[3]),
                    "source_file": str(item[4]),
                    "snippet": str(item[5]),
                    "is_mock": bool(item[6]),
                    "source_key": node_ids[int(item[0])],
                    "_order": int(item[7]),
                },
            )
            for item in items
        ]
        for group, items in snap.get("candidate_sources", {}).items()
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
                decode_compact_endpoint(s_ep),
                decode_compact_endpoint(c_ep),
                bool(mounted),
            )
            for s_ep, c_ep, mounted in items
        ]
        for p, items in snap.get("accepted_http_contracts", {}).items()
    }
