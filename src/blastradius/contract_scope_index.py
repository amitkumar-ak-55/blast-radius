"""Scope candidate consumer files for dirty contract checks without full-map scans."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def _ensure_res_meta(res: Any) -> dict[str, Any] | None:
    if res is None:
        return None
    if not getattr(res, "edges", ()):
        raw_loader = getattr(res, "_lazy_raw_edges_loader", None)
        if callable(raw_loader):
            from blastradius.performance_trace import TRACE

            with TRACE.stage("edge_loading_for_contract_scope"):
                bundle: dict[str, Any] = raw_loader()
            return bundle
    return None


def _groups_for_targets(res: Any, target_files: set[str]) -> set[str]:
    groups: set[str] = set()
    for group, targets in getattr(res, "candidate_targets", {}).items():
        if any(file in target_files for _name, file in targets):
            groups.add(group)
    return groups


def _build_rev_indexes(res: Any) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Build target_file->sources and candidate_group->sources maps in a single pass."""
    direct_rev: dict[str, set[str]] = {}
    group_rev: dict[str, set[str]] = {}
    if res is None:
        return direct_rev, group_rev
    raw_prebuilt = getattr(res, "_prebuilt_graph", None)
    if isinstance(raw_prebuilt, dict):
        cached_prebuilt_rev = raw_prebuilt.get("_rev_indexes")
        if isinstance(cached_prebuilt_rev, tuple):
            return cached_prebuilt_rev
        file_index = raw_prebuilt.get("dependency_file_index")
        if isinstance(file_index, dict):
            from blastradius.lazy_graph_view import expand_file_dependency_index

            decoded = expand_file_dependency_index(
                file_index,
                [str(path) for path in raw_prebuilt.get("dependency_node_file_table", [])],
                raw_prebuilt.get("node_rows", []),
            )
            if decoded is not None:
                res_rev = (
                    {
                        str(k): {str(v) for v in values}
                        for k, values in decoded["direct"].items()
                    },
                    {
                        str(k): {str(v) for v in values}
                        for k, values in decoded["candidate"].items()
                    },
                )
                raw_prebuilt["_rev_indexes"] = res_rev
                return res_rev
    bundle = _ensure_res_meta(res)
    if bundle is not None:
        cached_rev = bundle.get("_rev_indexes")
        if isinstance(cached_rev, tuple):
            return cached_rev
        node_rows: list[list[Any]] = bundle["node_rows"]
        file_table: list[str] = bundle["file_table"]
        for erow in bundle["edge_rows"]:
            if int(erow[9]) < 0 or str(erow[2]) == "api_contract":
                continue
            s_idx, d_idx = int(erow[0]), int(erow[1])
            sf = str(node_rows[s_idx][1]) if erow[5] == "" else str(file_table[int(erow[5])])
            tf = str(node_rows[d_idx][1]) if erow[6] == "" else str(file_table[int(erow[6])])
            if tf:
                direct_rev.setdefault(tf, set()).add(sf)
        for group, items in bundle["candidate_sources"].items():
            gset = group_rev.setdefault(str(group), set())
            for item in items:
                sf = str(file_table[int(item[4])]) if isinstance(item[4], int) else str(item[4])
                gset.add(sf)
        for _ord, packed in bundle["extra_res_edges"]:
            if isinstance(packed, list) and len(packed) >= 4:
                sf = str(packed[0])
                tf = str(packed[3])
                cg = str(packed[11]) if len(packed) > 11 else ""
                if tf:
                    direct_rev.setdefault(tf, set()).add(sf)
                if cg:
                    group_rev.setdefault(cg, set()).add(sf)
        bundle["_rev_indexes"] = (direct_rev, group_rev)
        from blastradius.performance_trace import TRACE

        TRACE.add_counts(
            contract_scope_edge_rows=len(bundle["edge_rows"]),
            contract_scope_candidate_rows=sum(
                len(items) for items in bundle["candidate_sources"].values()
            ),
        )
        return direct_rev, group_rev

    for edge in getattr(res, "edges", ()):
        if edge.target_file:
            direct_rev.setdefault(edge.target_file, set()).add(edge.source_file)
        if edge.candidate_group:
            group_rev.setdefault(edge.candidate_group, set()).add(edge.source_file)
    return direct_rev, group_rev


def _py_import_dependents(
    curr_facts: Mapping[str, Any],
    relevant: set[str],
    known_files: set[str],
) -> set[str]:
    """Find Python files whose imports target ``relevant`` when facts are in memory."""
    from blastradius.contract_module_aliases import (
        build_scoped_mod_to_file,
        resolve_py_mod_for_file,
    )
    from blastradius.indexer import module_path_for_file
    from blastradius.resolver import _resolve_relative_import

    py_targets = {f for f in relevant if f.endswith(".py")}
    if not py_targets:
        return set()
    mod_to_file, scoped_maps = build_scoped_mod_to_file(known_files | py_targets)
    exact_target_mods = {module_path_for_file(tf) for tf in py_targets}
    out: set[str] = set()
    for rel in sorted(known_files):
        if not rel.endswith(".py") or rel in relevant:
            continue
        facts = curr_facts.get(rel)
        if facts is None:
            continue
        for imp in facts.imports:
            rmod = (
                (_resolve_relative_import(rel, imp.module) or imp.module)
                if imp.module.startswith(".")
                else imp.module
            )
            hit_f = resolve_py_mod_for_file(rel, rmod, mod_to_file, scoped_maps)
            if hit_f in py_targets or rmod in exact_target_mods:
                out.add(rel)
                break
            if any(
                (
                    resolve_py_mod_for_file(rel, f"{rmod}.{nm}", mod_to_file, scoped_maps)
                    in py_targets
                )
                or f"{rmod}.{nm}" in exact_target_mods
                for nm, _ in imp.names
                if nm != "*"
            ):
                out.add(rel)
                break
    return out


def collect_contract_candidate_files(
    targets: Iterable[str],
    base_sources: Mapping[str, str],
    curr_res: Any,
    base_res: Any,
    known_files: set[str],
    curr_facts: Mapping[str, Any] | None = None,
) -> set[str]:
    """Return repository paths whose FileFacts may reference a changed target."""
    relevant = set(targets) | set(base_sources)
    if not relevant:
        return set()
    candidates: set[str] = set(relevant)
    curr_idx = _build_rev_indexes(curr_res)
    base_idx = curr_idx if base_res is curr_res else _build_rev_indexes(base_res)
    idx_pairs = [(curr_res, curr_idx)]
    if base_res is not curr_res:
        idx_pairs.append((base_res, base_idx))

    for res_obj, (d_rev, g_rev) in idx_pairs:
        for tf in relevant:
            candidates.update(d_rev.get(tf, ()))
        for grp in _groups_for_targets(res_obj, relevant):
            candidates.update(g_rev.get(grp, ()))

    if curr_facts is not None:
        from blastradius.incremental_scope import OverlayFactsMap
        from blastradius.lazy_facts import LazyFileFactsMap

        if isinstance(curr_facts, LazyFileFactsMap):
            pass
        elif isinstance(curr_facts, OverlayFactsMap) and isinstance(
            getattr(curr_facts, "_base", None), LazyFileFactsMap
        ):
            if curr_facts._overrides:
                candidates |= _py_import_dependents(
                    curr_facts._overrides, relevant, set(curr_facts._overrides)
                )
        else:
            candidates |= _py_import_dependents(curr_facts, relevant, known_files)

    # TS/d.ts/tsx edits can flow through barrel files (.ts/.tsx) into consumers
    # 2-3 hops away from the edited module. Follow only direct target_file edges
    # during multi-hop barrel traversal to avoid generic name-match-only fanout.
    if any(f.endswith((".ts", ".tsx", ".d.ts", ".jsx", ".js")) for f in relevant):
        hop_nodes = {f for f in candidates if f.endswith((".ts", ".tsx", ".jsx", ".js"))}
        for _ in range(5):
            if not hop_nodes:
                break
            next_nodes: set[str] = set()
            for _res_obj, (d_rev, _g_rev) in idx_pairs:
                for hn in hop_nodes:
                    for dep in d_rev.get(hn, ()):
                        if dep.endswith((".ts", ".tsx", ".jsx", ".js")) and dep not in candidates:
                            candidates.add(dep)
                            next_nodes.add(dep)
            hop_nodes = next_nodes
    return candidates & (known_files | relevant)


def iter_scoped_edge_tuples(
    res: Any,
    candidate_files: set[str] | None,
) -> list[tuple[int, str, str, str, str]]:
    """Return ordered ``(order, source_file, target_file, target_name, candidate_group)``."""
    edges = getattr(res, "edges", ())
    if not edges:
        shards_meta = getattr(res, "_clean_edge_shards_meta", None)
        if (
            candidate_files is not None
            and isinstance(shards_meta, tuple)
            and len(shards_meta) == 4
        ):
            import zlib
            from blastradius.sqlite_cache import load_sqlite_edge_shards

            repo_root, f_digest, c_digest, asc = shards_meta
            buckets = {zlib.crc32(sf.encode("utf-8")) & 63 for sf in candidate_files}
            shard_items = load_sqlite_edge_shards(
                repo_root, f_digest, c_digest, buckets, allow_sidecars=asc
            )
            if shard_items is not None:
                srows: list[tuple[int, str, str, str, str]] = [
                    (int(it[0]), str(it[1]), str(it[2]), str(it[3]), str(it[4]))
                    for it in shard_items
                    if str(it[1]) in candidate_files
                ]
                srows.sort(key=lambda r: r[0])
                return srows
        raw_loader = getattr(res, "_lazy_raw_edges_loader", None)
        if callable(raw_loader):
            bundle = raw_loader()
            node_rows: list[list[Any]] = bundle["node_rows"]
            file_table: list[str] = bundle["file_table"]
            rows: list[tuple[int, str, str, str, str]] = []
            for erow in bundle["edge_rows"]:
                order = int(erow[9])
                if order < 0 or str(erow[2]) == "api_contract":
                    continue
                s_idx, d_idx = int(erow[0]), int(erow[1])
                sf = str(node_rows[s_idx][1]) if erow[5] == "" else str(file_table[int(erow[5])])
                if candidate_files is not None and sf not in candidate_files:
                    continue
                tf = str(node_rows[d_idx][1]) if erow[6] == "" else str(file_table[int(erow[6])])
                rows.append((order, sf, tf, str(node_rows[d_idx][0]), ""))
            for group, items in bundle["candidate_sources"].items():
                g_str = str(group)
                for item in items:
                    sf = (
                        str(file_table[int(item[4])])
                        if isinstance(item[4], int) else str(item[4])
                    )
                    if candidate_files is not None and sf not in candidate_files:
                        continue
                    rows.append((int(item[7]), sf, "", "", g_str))
            for order_raw, packed in bundle["extra_res_edges"]:
                if isinstance(packed, list) and len(packed) >= 5:
                    sf = str(packed[0])
                    if candidate_files is not None and sf not in candidate_files:
                        continue
                    cg = str(packed[11]) if len(packed) > 11 else ""
                    rows.append((int(order_raw), sf, str(packed[3]), str(packed[4]), cg))
            rows.sort(key=lambda r: r[0])
            return rows
    out: list[tuple[int, str, str, str, str]] = []
    for order, edge in enumerate(edges):
        if candidate_files is not None and edge.source_file not in candidate_files:
            continue
        out.append(
            (order, edge.source_file, edge.target_file, edge.target_name, edge.candidate_group)
        )
    return out
