"""Scoped incremental reference resolution for small dirty edits."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from blastradius.extractors.db_resolver import resolve_db_contracts
from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
from blastradius.extractors.nextjs_resolver import resolve_nextjs_react
from blastradius.graph_snapshot_update import update_prebuilt_graph
from blastradius.identity import DeclarationIndex
from blastradius.incremental_scope import (
    DISQUALIFYING_FLAGS,
    changed_bare_names,
    expand_import_targets,
    is_special_file,
    resolve_domain_flags,
    update_ownership,
    updated_candidate_targets,
)
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.python_roots import build_contexts, context_for_file
from blastradius.resolver import (
    TS_EXTENSIONS,
    ResolutionResult,
    _build_import_map,
    _build_indexes,
    _build_qualified_suffix_index,
    _load_ts_path_config,
    _resolve_core_edges_for_files,
    _resolve_module_in_context,
    _resolve_relative_import,
    _resolve_symbol_ref,
    _resolve_ts_module_file,
)
from blastradius.service_ownership import OwnershipIndex
from blastradius.sqlite_cache import (
    FLAG_CONTRACTS,
    FLAG_DB,
    FLAG_FASTAPI,
    FLAG_NEXTJS,
    FLAG_SYS_PATH,
    LazyFileFactsMap,
    compute_facts_flags,
)


def resolve_incremental(
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    prior_ownership: OwnershipIndex,
    prior_prebuilt: dict[str, Any] | None,
    changed: set[str],
    deleted: set[str],
    current_hashes: dict[str, str],
    old_flags: dict[str, int],
    *,
    prior_config_matches: bool,
) -> tuple[ResolutionResult, OwnershipIndex, dict[str, Any] | None] | None:
    """Resolve only the dirty scope without materializing untouched FileFacts."""
    changed_set = changed | deleted
    if (
        not changed_set
        or len(changed_set) > 50
        or not prior_config_matches
        or prior_res.core_edge_end is None
        or prior_res.fastapi_edge_range is None
        or prior_res.nextjs_edge_range is None
        or prior_res.db_edge_range is None
    ):
        return None
    all_py = all(f.endswith(".py") for f in changed_set)
    all_ts = all(f.endswith((*TS_EXTENSIONS, ".d.ts")) for f in changed_set)
    if not (all_py or all_ts):
        return None
    for f in changed_set:
        if is_special_file(f) or (old_flags.get(f, 0) & DISQUALIFYING_FLAGS):
            return None
        if f not in deleted and (compute_facts_flags(f, file_facts[f]) & DISQUALIFYING_FLAGS):
            return None

    bare_names = changed_bare_names(prior_res, changed_set, deleted, file_facts)
    recompute_files = set(changed_set) - deleted
    unres = getattr(prior_res, "unresolved_imports", {})
    if unres:
        for bn in bare_names:
            for sf in unres.get(bn, ()):
                if sf in current_hashes:
                    recompute_files.add(sf)
        for cf in changed - deleted:
            mod_tail = module_path_for_file(cf).rsplit(".", 1)[-1]
            for sf in unres.get(mod_tail, ()):
                if sf in current_hashes:
                    recompute_files.add(sf)
    for e in prior_res.edges[: prior_res.core_edge_end]:
        if e.source_file not in current_hashes:
            continue
        if e.target_file in changed_set:
            recompute_files.add(e.source_file)
        elif e.candidate_group and e.candidate_group.partition(":")[2] in bare_names:
            recompute_files.add(e.source_file)

    need_fastapi, need_nextjs, need_db = resolve_domain_flags(
        changed_set, deleted, all_py, all_ts, prior_res, old_flags, file_facts
    )
    all_mod_index = {module_path_for_file(p): p for p in sorted(current_hashes)}
    needed = expand_import_targets(recompute_files, file_facts, current_hashes, all_mod_index)
    if isinstance(file_facts, LazyFileFactsMap):
        needed |= file_facts.files_with_flag(FLAG_SYS_PATH) & set(current_hashes)
        if need_fastapi:
            fa_seeds = (
                file_facts.files_with_flag(FLAG_CONTRACTS | FLAG_FASTAPI) & set(current_hashes)
            )
            needed |= expand_import_targets(fa_seeds, file_facts, current_hashes, all_mod_index)
        if need_db:
            needed |= file_facts.files_with_flag(FLAG_DB) & set(current_hashes)
        if need_nextjs:
            ts_seeds = {
                p for p in file_facts.files_with_flag(FLAG_NEXTJS | FLAG_CONTRACTS)
                if p in current_hashes and p.endswith((*TS_EXTENSIONS, ".d.ts"))
            }
            needed |= expand_import_targets(ts_seeds, file_facts, current_hashes, all_mod_index)
    else:
        needed = set(current_hashes)

    scoped_facts = {p: file_facts[p] for p in sorted(needed) if p in current_hashes}
    module_index, qualified_index, _bare = _build_indexes(scoped_facts)
    for mod, f_path in all_mod_index.items():
        module_index.setdefault(mod, f_path)
    qualified_suffix_index = _build_qualified_suffix_index(qualified_index)
    candidate_targets = updated_candidate_targets(
        prior_res.candidate_targets, changed_set, deleted, file_facts
    )
    contexts = build_contexts(repo_root, scoped_facts)
    ts_configs = _load_ts_path_config(repo_root)
    import_map, new_reexports, warnings = _build_import_map(
        scoped_facts, module_index, qualified_index,
        repo_root=repo_root, contexts=contexts, ts_configs=ts_configs,
    )
    reexport_aliases = {**prior_res.reexport_aliases, **new_reexports}
    class_bases: dict[str, list[str]] = {}
    class_files: dict[str, str] = {}
    for f_facts in scoped_facts.values():
        for defn in f_facts.definitions:
            if defn.kind in ("class", "interface"):
                class_bases[defn.qualified_name] = defn.base_classes
                class_files[defn.qualified_name] = defn.file

    new_core = _resolve_core_edges_for_files(
        scoped_facts, recompute_files,
        module_index=module_index, qualified_index=qualified_index,
        qualified_suffix_index=qualified_suffix_index, candidate_targets=candidate_targets,
        import_map=import_map, reexport_aliases=reexport_aliases,
        class_bases=class_bases, class_files=class_files, ts_configs=ts_configs,
    )
    edges = [
        replace(e)
        for e in prior_res.edges[: prior_res.core_edge_end]
        if e.source_file not in recompute_files and e.source_file not in deleted
    ]
    edges.extend(new_core)
    core_edge_end = len(edges)

    def _sym_res(expr: str, f: str) -> tuple[str, str, str] | None:
        return _resolve_symbol_ref(
            expr, import_map.get(f, {}), qualified_index, reexport_aliases,
            module_index, module_path_for_file(f), source_file=f, file_facts=scoped_facts,
        )

    fp_start = len(edges)
    if need_fastapi:
        fp_res = resolve_fastapi_pydantic(
            file_facts=scoped_facts, import_map=import_map, module_index=module_index,
            class_bases=class_bases, resolve_symbol=_sym_res,
            resolve_rel_mod=_resolve_relative_import,
            resolve_module=lambda f, mod: _resolve_module_in_context(
                context_for_file(f, contexts), mod, scoped_facts, module_index
            ),
        )
        edges.extend(fp_res.edges)
        resolved_routes = fp_res.resolved_routes
        pydantic_models = fp_res.pydantic_models
        pydantic_by_file = fp_res.pydantic_models_by_file
        warnings.extend(fp_res.warnings)
    else:
        edges.extend(replace(e) for e in prior_res.edges[slice(*prior_res.fastapi_edge_range)])
        resolved_routes = dict(prior_res.resolved_routes)
        pydantic_models = dict(prior_res.pydantic_models)
        pydantic_by_file = {}
    fp_range = (fp_start, len(edges))

    nj_start = len(edges)
    if need_nextjs:
        nj_res = resolve_nextjs_react(
            file_facts=scoped_facts,
            import_map=import_map,
            resolve_symbol=_sym_res,
            resolve_ts_file=lambda f, spec: _resolve_ts_module_file(
                f, spec, scoped_facts, ts_configs
            ),
            repo_root=repo_root,
        )
        edges.extend(nj_res.edges)
        jsx_slots = nj_res.jsx_prop_slots
        comp_props = nj_res.component_props
        comp_by_file = nj_res.component_props_by_file
        extra_cli = nj_res.extra_client_endpoints
        b_viols = nj_res.boundary_violations
        sup_sites = nj_res.suppressed_client_sites
        rw_ev = nj_res.client_rewrite_evidence
        traced = nj_res.traced_http_calls
    else:
        edges.extend(replace(e) for e in prior_res.edges[slice(*prior_res.nextjs_edge_range)])
        jsx_slots = dict(prior_res.jsx_prop_slots)
        comp_props = dict(prior_res.component_props)
        comp_by_file = {}
        extra_cli = prior_res.extra_client_endpoints
        b_viols = prior_res.boundary_violations
        sup_sites = prior_res.suppressed_client_sites
        rw_ev = prior_res.client_rewrite_evidence
        traced = prior_res.traced_http_calls
    nj_range = (nj_start, len(edges))

    db_start = len(edges)
    if need_db:
        db_res = resolve_db_contracts(
            scoped_facts, import_map, module_index, qualified_index, reexport_aliases, _sym_res
        )
        edges.extend(db_res.edges)
        db_contracts = db_res.records
    else:
        edges.extend(replace(e) for e in prior_res.edges[slice(*prior_res.db_edge_range)])
        db_contracts = prior_res.db_contracts
    db_range = (db_start, len(edges))

    edges.extend(
        replace(e)
        for e in prior_res.edges[prior_res.db_edge_range[1] :]
        if e.source_file not in recompute_files and e.source_file not in deleted
    )
    identity = DeclarationIndex(scoped_facts)
    for edge in edges:
        if not edge.source_key and edge.source_file in scoped_facts:
            edge.source_key = identity.key_for(edge.source_file, edge.source_name) or ""
        if not edge.target_key and edge.target_file in scoped_facts:
            edge.target_key = identity.key_for(edge.target_file, edge.target_name) or ""

    pydantic_by_key = (
        {(identity.key_for(f, s) or f"{f}::{s}"): pm for (f, s), pm in pydantic_by_file.items()}
        if need_fastapi else dict(prior_res.pydantic_models_by_key)
    )
    comp_by_key = (
        {(identity.key_for(f, s) or f"{f}::{s}"): sp for (f, s), sp in comp_by_file.items()}
        if need_nextjs else dict(prior_res.component_props_by_key)
    )
    new_res = ResolutionResult(
        edges=edges, reexport_aliases=reexport_aliases, candidate_targets=candidate_targets,
        resolved_routes=resolved_routes, pydantic_models=pydantic_models, jsx_prop_slots=jsx_slots,
        component_props=comp_props, extra_client_endpoints=extra_cli, boundary_violations=b_viols,
        db_contracts=db_contracts, structured_types=dict(prior_res.structured_types),
        pydantic_models_by_key=pydantic_by_key, component_props_by_key=comp_by_key,
        structured_types_by_key=dict(prior_res.structured_types_by_key), warnings=warnings,
        suppressed_client_sites=sup_sites, client_rewrite_evidence=rw_ev,
        traced_http_calls=traced, has_traced_http_calls=True, nextjs_edge_range=nj_range,
        core_edge_end=core_edge_end, fastapi_edge_range=fp_range, db_edge_range=db_range,
    )
    new_own = update_ownership(
        prior_ownership, scoped_facts, deleted, need_fastapi, need_nextjs, repo_root
    )
    updated_prebuilt: dict[str, Any] | None = None
    if prior_prebuilt is not None:
        c_facts: list[FileFacts] | None = None
        if need_fastapi or need_nextjs:
            c_paths = (
                file_facts.files_with_contracts()
                if isinstance(file_facts, LazyFileFactsMap)
                else set(current_hashes)
            )
            c_facts = [file_facts[p] for p in sorted(c_paths & set(current_hashes))]
        updated_prebuilt = update_prebuilt_graph(
            prior_prebuilt,
            {f: file_facts[f] for f in sorted(changed_set - deleted)},
            deleted,
            new_res,
            contract_facts=c_facts,
            ownership_index=new_own,
        )
    return new_res, new_own, updated_prebuilt
