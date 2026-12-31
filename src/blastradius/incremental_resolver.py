"""Scoped incremental reference resolution for small dirty edits."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from blastradius.extractors.db_resolver import resolve_db_contracts
from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
from blastradius.extractors.nextjs_resolver import resolve_nextjs_react
from blastradius.graph_snapshot_update import update_prebuilt_graph
from blastradius.identity import DeclarationIndex
from blastradius.incremental_helpers import (
    collect_recompute_files,
    filter_deleted_fastapi,
    filter_deleted_nextjs,
    update_reexport_importers as _update_reexport_importers,
    update_unresolved_imports as _update_unresolved_imports,
)
from blastradius.incremental_scope import (
    ALL_TS_EXTENSIONS,
    DISQUALIFYING_FLAGS,
    OverlayFactsMap,
    changed_bare_names,
    expand_import_targets,
    is_special_file,
    prune_stale_reexports,
    resolve_domain_flags,
    update_ownership,
    updated_candidate_targets,
)
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.python_roots import build_contexts, context_for_file
from blastradius.resolver import (
    ResolvedEdge,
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
    FLAG_ENV,
    FLAG_FASTAPI,
    FLAG_NEXTJS,
    FLAG_STRUCTURED,
    FLAG_SYS_PATH,
    FLAG_TS_HTTP,
    LazyFileFactsMap,
    compute_facts_flags,
)
from blastradius.performance_trace import TRACE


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
    known_config_files: set[str] | None = None,
) -> tuple[ResolutionResult, OwnershipIndex, dict[str, Any] | None] | None:
    """Resolve only the dirty scope without materializing untouched FileFacts."""
    from blastradius.file_hashing import _is_config_rel

    changed = {
        f for f in changed
        if f.endswith(".py") or f.endswith(ALL_TS_EXTENSIONS) or f.endswith(".prisma")
        or _is_config_rel(f)
    }
    deleted = {
        f for f in deleted
        if f.endswith(".py") or f.endswith(ALL_TS_EXTENSIONS) or f.endswith(".prisma")
        or _is_config_rel(f)
    }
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
    has_py = any(f.endswith(".py") for f in changed_set)
    has_ts = any(f.endswith(ALL_TS_EXTENSIONS) for f in changed_set)
    if not all(f.endswith(".py") or f.endswith(ALL_TS_EXTENSIONS) for f in changed_set):
        return None
    non_struct_disq = DISQUALIFYING_FLAGS & ~FLAG_STRUCTURED
    for f in changed_set:
        old_fl = old_flags.get(f, 0)
        if is_special_file(f) or (old_fl & non_struct_disq):
            return None
        new_fl = compute_facts_flags(f, file_facts[f]) if f not in deleted else 0
        if new_fl & non_struct_disq:
            return None
        if (old_fl & FLAG_STRUCTURED) or (new_fl & FLAG_STRUCTURED):
            if f in deleted:
                return None
            prior_st = sorted(
                (
                    s
                    for k, s in prior_res.structured_types_by_key.items()
                    if f'"{f}"' in k or k.startswith(f"{f}::")
                ),
                key=lambda s: s.type_symbol,
            )
            curr_st = sorted(
                file_facts[f].structured_types,
                key=lambda s: s.type_symbol,
            )
            if prior_st != curr_st:
                return None
        if f in deleted or f not in old_flags:
            parent_dir = f.rsplit("/", 1)[0] if "/" in f else ""
            if parent_dir and f"{parent_dir}/__init__.py" in current_hashes:
                return None

    with TRACE.stage("changed_file_resolution"):
        bare_names = changed_bare_names(prior_res, changed_set, deleted, file_facts)
    with TRACE.stage("affected_scope_discovery"):
        recompute_files = collect_recompute_files(
            prior_res, changed, changed_set, deleted, bare_names, current_hashes, file_facts
        )
    need_fastapi, need_nextjs, need_db = resolve_domain_flags(
        changed_set,
        deleted,
        has_py,
        has_ts,
        prior_res,
        old_flags,
        file_facts,
        recompute_files=recompute_files,
    )
    from blastradius.incremental_helpers import collect_py_scoped_roots

    known_all = (
        (set(current_hashes) | known_config_files)
        if known_config_files is not None
        else None
    )
    py_scoped_roots, has_src_pkg, all_mod_index = collect_py_scoped_roots(
        repo_root, file_facts, current_hashes, known_files=known_all
    )

    ts_configs = _load_ts_path_config(repo_root, known_files=known_all)
    if isinstance(file_facts, (LazyFileFactsMap, OverlayFactsMap)):
        # Closure distributes over seed union. Visit shared package trees only once.
        seeds = set(recompute_files)
        if need_fastapi:
            seeds.update(
                p for p in file_facts.files_with_flag(FLAG_CONTRACTS | FLAG_FASTAPI | FLAG_ENV)
                if p in current_hashes and p.endswith(".py")
            )
        if need_db:
            seeds.update(file_facts.files_with_flag(FLAG_DB) & set(current_hashes))
        with TRACE.stage("candidate_generation_and_dependency_expansion"):
            needed = expand_import_targets(
                seeds, file_facts, current_hashes, all_mod_index, ts_configs, py_scoped_roots
            )
        if has_src_pkg:
            needed.add("src/__init__.py")
        needed |= file_facts.files_with_flag(FLAG_SYS_PATH) & set(current_hashes)
        if need_nextjs:
            ts_seeds = {
                p for p in file_facts.files_with_flag(FLAG_NEXTJS | FLAG_CONTRACTS | FLAG_TS_HTTP)
                if p in current_hashes and p.endswith(ALL_TS_EXTENSIONS)
            }
            needed |= expand_import_targets(
                ts_seeds, file_facts, current_hashes, all_mod_index, ts_configs
            )
    else:
        needed = set(current_hashes)

    if hasattr(file_facts, "prefetch"):
        file_facts.prefetch(p for p in needed if p in current_hashes)
    scoped_facts = {p: file_facts[p] for p in sorted(needed) if p in current_hashes}
    with TRACE.stage("index_rebuilding"):
        module_index, qualified_index, _bare = _build_indexes(scoped_facts)
    for mod, f_path in all_mod_index.items():
        module_index.setdefault(mod, f_path)
    del _bare
    qualified_suffix_index = (
        _build_qualified_suffix_index(qualified_index)
        if any(scoped_facts[p].string_refs for p in recompute_files if p in scoped_facts)
        else {}
    )
    candidate_targets = updated_candidate_targets(
        prior_res.candidate_targets, changed_set, deleted, file_facts
    )
    contexts = build_contexts(repo_root, scoped_facts, known_files=known_all)
    with TRACE.stage("import_binding"):
        import_map, new_reexports, warnings = _build_import_map(
            scoped_facts, module_index, qualified_index,
            repo_root=repo_root, contexts=contexts, ts_configs=ts_configs,
        )
    for ctx in contexts.values():
        warnings.extend(ctx.warnings)
    reexport_aliases = prune_stale_reexports(
        prior_res.reexport_aliases, new_reexports, recompute_files, deleted, has_src_pkg
    )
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
    for edge in new_core:
        if (tf := edge.target_file) and tf not in scoped_facts and tf in current_hashes:
            scoped_facts[tf] = file_facts[tf]
    edges = [
        e
        for e in prior_res.edges[: prior_res.core_edge_end]
        if e.source_file not in recompute_files and e.source_file not in deleted
        and e.target_file not in deleted
    ]
    edges.extend(new_core)
    edges.sort(key=lambda e: e.source_file)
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
        fa_edges, resolved_routes, pydantic_models, pydantic_by_file = filter_deleted_fastapi(
            prior_res, deleted
        )
        edges.extend(fa_edges)
    fp_range = (fp_start, len(edges))

    nj_start = len(edges)
    if need_nextjs:
        ts_mod_cache: dict[tuple[str, str], str | None] = {}

        def _cached_ts_file(
            f: str,
            spec: str,
            _cache: dict[tuple[str, str], str | None] = ts_mod_cache,
        ) -> str | None:
            key = (f, spec)
            if key not in _cache:
                _cache[key] = _resolve_ts_module_file(f, spec, scoped_facts, ts_configs)
            return _cache[key]

        nj_res = resolve_nextjs_react(
            file_facts=scoped_facts,
            import_map=import_map,
            resolve_symbol=_sym_res,
            resolve_ts_file=_cached_ts_file,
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
        (
            nj_edges, jsx_slots, comp_props, comp_by_file, extra_cli,
            b_viols, sup_sites, rw_ev, traced,
        ) = filter_deleted_nextjs(prior_res, deleted)
        edges.extend(nj_edges)
    nj_range = (nj_start, len(edges))

    db_start = len(edges)
    if need_db:
        db_res = resolve_db_contracts(
            scoped_facts, import_map, module_index, qualified_index, reexport_aliases, _sym_res
        )
        edges.extend(db_res.edges)
        db_contracts = db_res.records
    else:
        edges.extend(
            e for e in prior_res.edges[slice(*prior_res.db_edge_range)]
            if e.source_file not in deleted and e.target_file not in deleted
        )
        db_contracts = tuple(r for r in prior_res.db_contracts if r.file not in deleted)
    db_range = (db_start, len(edges))
    identity = DeclarationIndex(scoped_facts)

    # Structured declarations are a repository-wide contract.  A changed
    # schema, removed declaration, or uncertain binding must use the
    # authoritative full resolver.  A consumer-only edit is safe to resolve
    # incrementally, but its old structured-use edge must not be left in the
    # tail: its source line and binding may have changed.
    structured_tail = prior_res.edges[prior_res.db_edge_range[1] :]
    structured_recompute = set(recompute_files)

    def _structured_key(target_file: str, target_name: str) -> str:
        key = identity.key_for(target_file, target_name)
        if key is not None:
            return key
        for candidate, info in prior_res.structured_types_by_key.items():
            if info.type_symbol != target_name or not candidate.startswith("decl:"):
                continue
            try:
                payload = json.loads(candidate[5:])
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(payload, list) and len(payload) > 1 and payload[1] == target_file:
                return candidate
        return ""

    new_structured_edges: list[Any] = []
    for source_file in sorted(structured_recompute):
        facts = scoped_facts.get(source_file)
        if facts is None:
            return None
        source_imports = import_map.get(source_file, {})
        mod_prefix = module_path_for_file(source_file)
        for usage in facts.structured_usages:
            if usage.usage_kind != "unpack_or_serialize":
                continue
            resolved = _resolve_symbol_ref(
                usage.target_expr,
                source_imports,
                qualified_index,
                reexport_aliases,
                module_index,
                mod_prefix,
                source_file=source_file,
                file_facts=scoped_facts,
            )
            if resolved is None:
                continue
            target_name, target_file, confidence = resolved
            target_key = _structured_key(target_file, target_name)
            if target_key and target_key not in prior_res.structured_types_by_key:
                if target_name not in prior_res.structured_types:
                    continue
            if not target_key:
                # A newly rebound target cannot be proven equivalent from the
                # scoped state.  Preserve the existing conservative fallback.
                if target_name not in prior_res.structured_types:
                    return None
                continue
            source_name = (
                f"{mod_prefix}.{usage.enclosing_function}"
                if usage.enclosing_function else mod_prefix
            )
            new_structured_edges.append(
                ResolvedEdge(
                    source_file=source_file,
                    source_name=source_name,
                    source_line=usage.line,
                    target_file=target_file,
                    target_name=target_name,
                    target_key=target_key,
                    edge_type="structured_use",
                    confidence=confidence,
                    source_key=identity.key_for(source_file, source_name) or "",
                )
            )

    retained_structured = [
        e for e in structured_tail
        if e.source_file not in structured_recompute
        and e.source_file not in deleted
        and e.target_file not in deleted
    ]
    structured_edges = retained_structured + new_structured_edges
    structured_edges.sort(key=lambda e: (
        e.source_file, e.source_line, e.target_file, e.target_name, e.edge_type
    ))
    edges.extend(structured_edges)

    key_edge_slices: list[Any] = list(new_core)
    if need_fastapi:
        key_edge_slices.extend(edges[fp_range[0] : fp_range[1]])
    if need_nextjs:
        key_edge_slices.extend(edges[nj_range[0] : nj_range[1]])
    if need_db:
        key_edge_slices.extend(edges[db_range[0] : db_range[1]])
    for edge in key_edge_slices:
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
        structured_types_by_key=dict(prior_res.structured_types_by_key),
        warnings=list(dict.fromkeys(warnings)),
        suppressed_client_sites=sup_sites, client_rewrite_evidence=rw_ev,
        traced_http_calls=traced, has_traced_http_calls=True, nextjs_edge_range=nj_range,
        core_edge_end=core_edge_end, fastapi_edge_range=fp_range, db_edge_range=db_range,
        unresolved_imports=_update_unresolved_imports(
            getattr(prior_res, "unresolved_imports", {}),
            recompute_files, deleted, scoped_facts, import_map,
        ),
        reexport_importers=_update_reexport_importers(
            getattr(prior_res, "reexport_importers", {}),
            recompute_files,
            deleted,
            scoped_facts,
            import_map,
            module_index,
            ts_configs=ts_configs,
        ),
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
                if isinstance(file_facts, (LazyFileFactsMap, OverlayFactsMap))
                else set(current_hashes)
            )
            c_facts = [file_facts[p] for p in sorted(c_paths & set(current_hashes))]
        with TRACE.stage("snapshot_reconstruction"):
            updated_prebuilt = update_prebuilt_graph(
                prior_prebuilt,
                {f: file_facts[f] for f in sorted(changed_set - deleted)},
                deleted,
                new_res,
                contract_facts=c_facts,
                ownership_index=new_own,
            )
    return new_res, new_own, updated_prebuilt
