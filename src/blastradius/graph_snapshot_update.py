"""Incremental prebuilt graph snapshot updater for dirty edits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from blastradius.cache_codec import compact_dataclass
from blastradius.identity import DeclarationIndex, make_decl_key, synthetic_decl_key
from blastradius.indexer import FileFacts, language_for_file, module_path_for_file

if TYPE_CHECKING:
    from blastradius.resolver import ResolutionResult


def _pack_node_row(
    disp: str,
    file_path: str,
    line_start: int,
    line_end: int,
    kind: str,
    signature: str = "",
    docstring: str = "",
    decorators: list[str] | None = None,
    param_ann: dict[str, str] | None = None,
    return_ann: str = "",
    base_classes: list[str] | None = None,
) -> list[Any]:
    return [
        disp, file_path, line_start, line_end, kind, signature, docstring,
        list(decorators or []), dict(param_ann or {}), return_ann, list(base_classes or []),
    ]


def _update_http_contracts(
    contract_facts: list[FileFacts],
    new_res: ResolutionResult,
    ownership_index: Any,
    find_idx: Any,
    edge_rows: list[list[Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    from blastradius.graph import _normalize_contract_path, is_test_file
    from blastradius.mounted_routes import mounted_server_endpoints
    from blastradius.service_ownership import (
        FrontendCall, corroborated_service_for_request, match_http_service_ownership,
    )

    ep_map: dict[str, list[tuple[Any, bool]]] = {}
    cli_ovr = {(ep.file, ep.line, ep.symbol) for ep in new_res.extra_client_endpoints}
    sup = new_res.suppressed_client_sites
    for f_facts in contract_facts:
        for ep in f_facts.contract_endpoints:
            if ep.role == "server":
                continue
            if ep.role == "client" and ep.protocol == "http" and (
                (ep.file, ep.line, ep.symbol) in cli_ovr or (ep.file, ep.line) in sup
            ):
                continue
            norm_p, is_p = _normalize_contract_path(ep.path)
            ep_map.setdefault(norm_p, []).append((ep, is_p))
    for ep in new_res.extra_client_endpoints:
        norm_p, is_p = _normalize_contract_path(ep.path)
        ep_map.setdefault(norm_p, []).append((ep, is_p))
    for ep in mounted_server_endpoints(contract_facts, new_res.resolved_routes):
        norm_p, is_p = _normalize_contract_path(ep.path)
        ep_map.setdefault(norm_p, []).append((ep, is_p))
    endpoints_by_norm = {
        p: [[compact_dataclass(ep), m] for ep, m in items] for p, items in ep_map.items()
    }
    acc_map: dict[str, list[list[Any]]] = {}
    for norm_p, items in ep_map.items():
        non_t = [(ep, m) for ep, m in items if not is_test_file(ep.file)]
        srvs = [(ep, m) for ep, m in non_t if ep.role == "server"]
        clis = [(ep, m) for ep, m in non_t if ep.role == "client"]
        if not (srvs and clis):
            continue
        srv_lookup = {(s.file, s.line, s.symbol): (s, m) for s, m in srvs}
        for cli_ep, cli_m in clis:
            fr = ownership_index.frontend_root_of_file.get(cli_ep.file)
            ev = corroborated_service_for_request(fr, norm_p, ownership_index)
            cands = tuple(
                s for s, _ in srvs
                if not (s.method != cli_ep.method and s.method != "ANY" and cli_ep.method != "ANY")
            )
            dec = match_http_service_ownership(
                FrontendCall(norm_p, cli_ep.method, fr, ev), cands, ownership_index
            )
            if dec.warning and dec.warning not in new_res.warnings:
                new_res.warnings.append(dec.warning)
            if dec.status != "owned":
                continue
            for m_srv in dec.matched_endpoints:
                hit = srv_lookup.get((m_srv.file, m_srv.line, m_srv.symbol))
                if hit is None:
                    continue
                srv_ep, srv_m = hit
                s_idx = find_idx("", srv_ep.symbol, srv_ep.file)
                c_idx = find_idx("", cli_ep.symbol, cli_ep.file)
                if s_idx is not None and c_idx is not None:
                    acc_map.setdefault(norm_p, []).append(
                        [compact_dataclass(cli_ep), compact_dataclass(srv_ep), cli_m or srv_m]
                    )
                    edge_rows.append([
                        c_idx, s_idx, "api_contract",
                        "via-import" if (cli_m or srv_m) else "direct",
                        cli_ep.line, cli_ep.file, srv_ep.file, "", False, -1,
                    ])
    return endpoints_by_norm, acc_map


def update_prebuilt_graph(
    prior_snap: dict[str, Any],
    changed_facts: dict[str, FileFacts],
    deleted: set[str],
    new_res: ResolutionResult,
    contract_facts: list[FileFacts] | None = None,
    ownership_index: Any = None,
) -> dict[str, Any]:
    """Incrementally update a serialized graph snapshot without touching untouched FileFacts."""
    changed_all = set(changed_facts) | deleted
    file_table = [str(item) for item in prior_snap.get("file_table", [])]
    node_ids: list[str] = []
    node_rows: list[list[Any]] = []
    id_to_idx: dict[str, int] = {}
    disp_to_files: dict[str, set[str]] = {}
    disp_to_nids: dict[str, list[str]] = {}
    module_keys = {
        k: v for k, v in prior_snap.get("module_keys", {}).items() if k not in changed_all
    }
    for nid, row in zip(prior_snap["node_ids"], prior_snap["node_rows"], strict=True):
        f_path, kind = str(row[1]), str(row[4])
        if f_path in changed_all or kind in ("jsx_prop_slot", "db_table_slot"):
            continue
        idx = len(node_ids)
        id_to_idx[nid] = idx
        node_ids.append(nid)
        node_rows.append(list(row))
        disp = str(row[0])
        disp_to_files.setdefault(disp, set()).add(f_path)
        disp_to_nids.setdefault(disp, []).append(nid)

    def _add_node(nid: str, row: list[Any]) -> None:
        if nid in id_to_idx:
            return
        idx = len(node_ids)
        id_to_idx[nid] = idx
        node_ids.append(nid)
        node_rows.append(row)
        disp = str(row[0])
        disp_to_files.setdefault(disp, set()).add(str(row[1]))
        disp_to_nids.setdefault(disp, []).append(nid)

    for slot_qn, slot_file in sorted(new_res.jsx_prop_slots.items()):
        _add_node(
            synthetic_decl_key(slot_qn, slot_file),
            _pack_node_row(slot_qn, slot_file, 0, 0, "jsx_prop_slot", signature=slot_qn),
        )
    for table_name in sorted({rec.table_name for rec in new_res.db_contracts}):
        t_node = f"TABLE:{table_name}"
        _add_node(
            synthetic_decl_key(t_node),
            _pack_node_row(t_node, "", 0, 0, "db_table_slot", signature=t_node),
        )

    sub_identity = DeclarationIndex(changed_facts)
    for posix_file, facts in sorted(changed_facts.items()):
        mod_qname = module_path_for_file(posix_file)
        lang = facts.language or language_for_file(posix_file)
        mod_key = sub_identity.module_keys.get(posix_file) or make_decl_key(
            lang, posix_file, mod_qname, "module"
        )
        module_keys[posix_file] = mod_key
        _add_node(
            mod_key,
            _pack_node_row(
                mod_qname,
                posix_file,
                1,
                max(1, facts.line_count),
                "module",
                signature=f"module {mod_qname}",
            ),
        )
        for defn, key in sub_identity.keys_for_file(posix_file):
            _add_node(
                key,
                _pack_node_row(
                    defn.qualified_name, defn.file, defn.line_start, defn.line_end, defn.kind,
                    defn.signature, defn.docstring, defn.decorators,
                    defn.parameter_annotations, defn.return_annotation, defn.base_classes,
                ),
            )

    collisions = {qn: sorted(files) for qn, files in disp_to_files.items() if len(files) > 1}
    decl_counts = {qn: len(nids) for qn, nids in disp_to_nids.items()}

    def _find_idx(key: str, name: str, file_path: str) -> int | None:
        if key and key in id_to_idx:
            return id_to_idx[key]
        if not name:
            return None
        cands = disp_to_nids.get(name, [])
        for cand in cands:
            if str(node_rows[id_to_idx[cand]][1]) == file_path:
                return id_to_idx[cand]
        for cand in cands:
            if str(node_rows[id_to_idx[cand]][4]) == "db_table_slot":
                return id_to_idx[cand]
        return id_to_idx[cands[0]] if (not file_path and cands) else None

    cand_groups_map: dict[int, list[str]] = {}
    for group, targets in new_res.candidate_targets.items():
        for name, f_path in targets:
            idx_val = _find_idx("", name, f_path)
            if idx_val is not None:
                cand_groups_map.setdefault(idx_val, []).append(group)

    cand_sources: dict[str, list[list[Any]]] = {}
    edge_rows: list[list[Any]] = []
    for order, e in enumerate(new_res.edges):
        if (src_idx := _find_idx(e.source_key, e.source_name, e.source_file)) is None:
            continue
        if e.candidate_group:
            cand_sources.setdefault(e.candidate_group, []).append([
                src_idx, "call", "name-match-only", e.source_line,
                e.source_file, e.snippet, e.is_mock, order,
            ])
            continue
        if (dst_idx := _find_idx(e.target_key, e.target_name, e.target_file)) is None:
            continue
        edge_rows.append([
            src_idx, dst_idx, e.edge_type, e.confidence, e.source_line,
            e.source_file, e.target_file, e.snippet, e.is_mock, order,
        ])

    env_by_key: dict[str, list[list[Any]]] = {}
    for k, refs in prior_snap.get("env_by_key", {}).items():
        if kept := [r for r in refs if str(r[1]) not in changed_all]:
            env_by_key[k] = kept
    for f_facts in changed_facts.values():
        for er in f_facts.env_refs:
            env_by_key.setdefault(er.key, []).append(
                [er.key, er.file, er.line, er.enclosing_function, er.access_kind, er.snippet]
            )

    state_map: dict[tuple[str, str], list[list[Any]]] = {}
    for item in prior_snap.get("state_by_key", []):
        if kept := [r for r in item[2] if str(r[1]) not in changed_all]:
            state_map[(str(item[0]), str(item[1]))] = kept
    for posix_file, f_facts in changed_facts.items():
        top = {a.name for a in f_facts.assignments}
        for sa in f_facts.state_accesses:
            decl_f = posix_file if sa.symbol_name in top else ""
            state_map.setdefault((decl_f, sa.symbol_name), []).append(
                [
                    sa.symbol_name, sa.file, sa.line,
                    sa.enclosing_function, sa.access_kind, sa.snippet,
                ]
            )

    endpoints_by_norm = prior_snap.get("endpoints_by_norm_path", {})
    accepted_http = prior_snap.get("accepted_http_contracts", {})
    if contract_facts is not None and ownership_index is not None:
        endpoints_by_norm, accepted_http = _update_http_contracts(
            contract_facts, new_res, ownership_index, _find_idx, edge_rows
        )
    else:
        for _p, items in accepted_http.items():
            for c_ep, s_ep, mounted in items:
                s_idx = _find_idx("", str(s_ep["symbol"]), str(s_ep["file"]))
                c_idx = _find_idx("", str(c_ep["symbol"]), str(c_ep["file"]))
                if s_idx is not None and c_idx is not None:
                    edge_rows.append([
                        c_idx, s_idx, "api_contract",
                        "via-import" if mounted else "direct",
                        int(c_ep["line"]), str(c_ep["file"]), str(s_ep["file"]),
                        "", False, -1,
                    ])

    from blastradius.lazy_graph_view import build_file_dependency_index
    from blastradius.performance_trace import TRACE

    with TRACE.stage("dependency_file_index_rebuild"):
        dependency_file_index = build_file_dependency_index(
            node_ids, node_rows, edge_rows, cand_sources, file_table
        )
    TRACE.add_counts(dependency_index_edge_rows=len(edge_rows))
    return {
        "file_table": file_table,
        "node_ids": node_ids,
        "node_rows": node_rows,
        "edge_rows": edge_rows,
        "decl_counts": decl_counts,
        "identity_collisions": collisions,
        "module_keys": module_keys,
        "candidate_sources": cand_sources,
        "candidate_groups": [[idx, groups] for idx, groups in cand_groups_map.items()],
        "env_by_key": env_by_key,
        "state_by_key": [[k[0], k[1], v] for k, v in state_map.items()],
        "endpoints_by_norm_path": endpoints_by_norm,
        "accepted_http_contracts": accepted_http,
        "dependency_file_index": dependency_file_index,
        "dependency_file_index_version": 1,
    }
