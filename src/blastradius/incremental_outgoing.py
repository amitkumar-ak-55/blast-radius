"""Scoped forward-only outgoing resolution updates for ``incremental_check``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
from blastradius.extractors.nextjs_resolver import NextJsResolution, resolve_nextjs_react
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.incremental_scope import (
    ALL_TS_EXTENSIONS,
    OverlayFactsMap,
    expand_import_targets,
    updated_candidate_targets,
)
from blastradius.lazy_facts import (
    FLAG_CONTRACTS,
    FLAG_ENV,
    FLAG_FASTAPI,
    FLAG_SYS_PATH,
    LazyFileFactsMap,
)
from blastradius.python_roots import build_contexts, context_for_file
from blastradius.resolver import (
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


def _copy_raw_edges_loader(
    src_res: ResolutionResult, dst_res: ResolutionResult
) -> ResolutionResult:
    raw_loader = getattr(src_res, "_lazy_raw_edges_loader", None)
    if not dst_res.edges and callable(raw_loader):
        object.__setattr__(dst_res, "_lazy_raw_edges_loader", raw_loader)
    return dst_res


def _http_impact(
    facts: Mapping[str, FileFacts], changed: set[str], prior: ResolutionResult,
    repo_root: Path,
) -> set[str]:
    """Follow reverse dependencies and static import bindings through re-exports."""
    from blastradius.contract_scope_index import _build_rev_indexes

    impact = set(changed)
    if not any(f.endswith(ALL_TS_EXTENSIONS) for f in changed):
        return impact
    reverse, _ = _build_rev_indexes(prior)
    # Include import-only aliases not represented by direct call edges.
    configs = _load_ts_path_config(repo_root)
    sources = {call.file for call in prior.traced_http_calls}
    sources.update(f for f in facts if f.endswith(("/route.ts", "/route.js")))
    reverse = {path: set(sites) for path, sites in reverse.items()}
    if hasattr(facts, "prefetch"):
        facts.prefetch(sorted(sources))
    for path in sources.intersection(facts):
        if facts[path].next_rewrites:
            impact.add(path)
        for item in (*facts[path].imports, *facts[path].reexports):
            target = _resolve_ts_module_file(path, item.module, facts, configs)
            if target:
                reverse.setdefault(target, set()).add(path)
    queue = list(changed)
    while queue:
        for caller in reverse.get(queue.pop(), ()):
            if caller not in impact and caller.endswith(ALL_TS_EXTENSIONS):
                impact.add(caller)
                queue.append(caller)
    return impact.intersection(facts)


def reconcile_ts_outgoing_only(
    curr_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    changed: set[str],
    repo_root: Path,
) -> ResolutionResult:
    """Refresh the TS wrapper surface, including callers outside the import closure."""
    all_keys = {p: "" for p in curr_facts}
    ts_configs = _load_ts_path_config(repo_root)
    impact = _http_impact(curr_facts, changed, prior_res, repo_root)
    needed = expand_import_targets(impact, curr_facts, all_keys, {}, ts_configs)
    if hasattr(curr_facts, "prefetch"):
        curr_facts.prefetch(sorted(needed))
    scoped_facts = {p: curr_facts[p] for p in sorted(needed) if p in curr_facts}
    module_index, qualified_index, _ = _build_indexes(scoped_facts)
    import_map, new_reexp, _ = _build_import_map(
        scoped_facts, module_index, qualified_index, repo_root=repo_root, ts_configs=ts_configs,
    )
    reexp = {**prior_res.reexport_aliases, **new_reexp}
    cand_targets = updated_candidate_targets(
        prior_res.candidate_targets, changed, set(), curr_facts
    )
    changed_ts = {f: scoped_facts[f] for f in scoped_facts if f.endswith(ALL_TS_EXTENSIONS)}
    if not changed_ts:
        res_upd = replace(prior_res, candidate_targets=cand_targets)
        return _copy_raw_edges_loader(prior_res, res_upd)

    def _sym_res(expr: str, f: str) -> tuple[str, str, str] | None:
        return _resolve_symbol_ref(
            expr, import_map.get(f, {}), qualified_index, reexp,
            module_index, module_path_for_file(f), source_file=f, file_facts=scoped_facts,
        )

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

    nj = resolve_nextjs_react(
        file_facts=changed_ts,
        import_map=import_map,
        resolve_symbol=_sym_res,
        resolve_ts_file=_cached_ts_file,
        repo_root=repo_root,
    )
    updated = replace(prior_res, candidate_targets=cand_targets, reexport_aliases=reexp)
    return _copy_raw_edges_loader(prior_res, _merge_http(updated, nj, impact))


def _merge_http(
    prior_res: ResolutionResult, nj: NextJsResolution, impact: set[str],
) -> ResolutionResult:
    """Replace caller evidence without treating context-only files as edits."""
    kept_traced = tuple(t for t in prior_res.traced_http_calls if t.file not in impact)
    kept_extra = tuple(e for e in prior_res.extra_client_endpoints if e.file not in impact)
    kept_sup = frozenset(
        (f, ln) for f, ln in prior_res.suppressed_client_sites if f not in impact
    )
    kept_rw = {
        k: v for k, v in prior_res.client_rewrite_evidence.items() if k[0] not in impact
    }
    return replace(
        prior_res,
        traced_http_calls=kept_traced + tuple(t for t in nj.traced_http_calls if t.file in impact),
        extra_client_endpoints=kept_extra + tuple(
            e for e in nj.extra_client_endpoints if e.file in impact
        ),
        suppressed_client_sites=kept_sup | frozenset(
            s for s in nj.suppressed_client_sites if s[0] in impact
        ),
        client_rewrite_evidence={
            **kept_rw, **{k: v for k, v in nj.client_rewrite_evidence.items() if k[0] in impact}
        },
        has_traced_http_calls=True,
    )


def reconcile_fastapi_only(
    curr_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    disk_flags: dict[str, int],
    changed: set[str],
    repo_root: Path,
) -> ResolutionResult:
    """Re-resolve FastAPI routes on flagged Python files while reusing cached TS/HTTP traces."""
    seed_keys = [
        rel
        for rel, fl in disk_flags.items()
        if (
            (rel.endswith(".py") and (fl & (FLAG_FASTAPI | FLAG_CONTRACTS | FLAG_SYS_PATH)))
            or (fl & FLAG_ENV)
        )
        and rel in curr_facts
    ]
    if hasattr(curr_facts, "prefetch"):
        curr_facts.prefetch(seed_keys)
    fp_files: dict[str, FileFacts] = {rel: curr_facts[rel] for rel in seed_keys}
    for rel in changed:
        if rel.endswith(".py") and rel in curr_facts:
            fp_files[rel] = curr_facts[rel]
    from blastradius.incremental_helpers import collect_py_scoped_roots

    all_keys = {p: "" for p in curr_facts}
    py_scoped_roots, has_src_pkg, all_mod_index = collect_py_scoped_roots(
        repo_root, curr_facts, all_keys
    )
    for rel in expand_import_targets(
        set(fp_files), curr_facts, all_keys, all_mod_index, py_scoped_roots=py_scoped_roots
    ):
        if rel in curr_facts:
            fp_files[rel] = curr_facts[rel]
    if has_src_pkg and "src/__init__.py" in curr_facts:
        fp_files["src/__init__.py"] = curr_facts["src/__init__.py"]
    module_index, qualified_index, _ = _build_indexes(fp_files)
    for m, f_path in all_mod_index.items():
        module_index.setdefault(m, f_path)
    class_bases = {
        defn.qualified_name: list(defn.base_classes)
        for facts in fp_files.values()
        for defn in facts.definitions
        if defn.base_classes
    }
    contexts = build_contexts(repo_root, fp_files)
    import_map, reexport_aliases, _ = _build_import_map(
        fp_files,
        module_index,
        qualified_index,
        repo_root=repo_root,
        contexts=contexts,
        ts_configs=[],
    )

    def _sym_res(expr: str, f: str) -> tuple[str, str, str] | None:
        return _resolve_symbol_ref(
            expr, import_map.get(f, {}), qualified_index, reexport_aliases,
            module_index, module_path_for_file(f), source_file=f, file_facts=fp_files,
        )

    fp_res = resolve_fastapi_pydantic(
        file_facts=fp_files,
        import_map=import_map,
        module_index=module_index,
        class_bases=class_bases,
        resolve_symbol=_sym_res,
        resolve_rel_mod=_resolve_relative_import,
        resolve_module=lambda f, mod: _resolve_module_in_context(
            context_for_file(f, contexts), mod, fp_files, module_index
        ),
    )
    cand_targets = updated_candidate_targets(
        prior_res.candidate_targets, changed, set(), curr_facts
    )
    updated = replace(
        prior_res,
        candidate_targets=cand_targets,
        resolved_routes=fp_res.resolved_routes,
        pydantic_models=fp_res.pydantic_models,
        pydantic_models_by_key={
            k: fp_res.pydantic_models.get(v.model_symbol, v)
            for k, v in prior_res.pydantic_models_by_key.items()
        },
    )
    return _copy_raw_edges_loader(prior_res, updated)


def update_outgoing_state_for_changed(
    curr_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    changed: set[str],
    repo_root: Path,
) -> ResolutionResult:
    """Re-resolve only ``changed``'s outgoing core edges and TS HTTP traces safely."""
    if not prior_res.edges and callable(getattr(prior_res, "_lazy_raw_edges_loader", None)):
        return reconcile_ts_outgoing_only(curr_facts, prior_res, changed, repo_root)
    from blastradius.incremental_helpers import collect_py_scoped_roots

    all_keys = {p: "" for p in curr_facts}
    py_scoped_roots, has_src_pkg, all_mod_index = collect_py_scoped_roots(
        repo_root, curr_facts, all_keys
    )
    ts_configs = _load_ts_path_config(repo_root)
    impact = _http_impact(curr_facts, changed, prior_res, repo_root)
    needed = expand_import_targets(
        impact, curr_facts, all_keys, all_mod_index, ts_configs, py_scoped_roots
    )
    if has_src_pkg:
        needed.add("src/__init__.py")
    if isinstance(curr_facts, (LazyFileFactsMap, OverlayFactsMap)):
        needed |= curr_facts.files_with_flag(FLAG_SYS_PATH) & set(all_keys)
    scoped_facts = {p: curr_facts[p] for p in sorted(needed) if p in curr_facts}

    module_index, qualified_index, _bare = _build_indexes(scoped_facts)
    for m, f_path in all_mod_index.items():
        module_index.setdefault(m, f_path)
    q_suffix = _build_qualified_suffix_index(qualified_index)
    contexts = build_contexts(repo_root, scoped_facts)
    import_map, new_reexp, _ = _build_import_map(
        scoped_facts, module_index, qualified_index,
        repo_root=repo_root, contexts=contexts, ts_configs=ts_configs,
    )
    reexp = {**prior_res.reexport_aliases, **new_reexp}
    class_bases = {
        d.qualified_name: d.base_classes
        for f_facts in scoped_facts.values()
        for d in f_facts.definitions
        if d.kind in ("class", "interface")
    }
    class_files = {
        d.qualified_name: d.file
        for f_facts in scoped_facts.values()
        for d in f_facts.definitions
        if d.kind in ("class", "interface")
    }
    new_core = _resolve_core_edges_for_files(
        scoped_facts, changed,
        module_index=module_index, qualified_index=qualified_index,
        qualified_suffix_index=q_suffix, candidate_targets=prior_res.candidate_targets,
        import_map=import_map, reexport_aliases=reexp,
        class_bases=class_bases, class_files=class_files, ts_configs=ts_configs,
    )
    core_end = prior_res.core_edge_end if prior_res.core_edge_end is not None else len(
        prior_res.edges
    )
    kept_core = [replace(e) for e in prior_res.edges[:core_end] if e.source_file not in changed]
    kept_core.extend(new_core)
    kept_core.sort(key=lambda e: e.source_file)
    new_core_end = len(kept_core)
    tail_edges = [replace(e) for e in prior_res.edges[core_end:]]
    delta = new_core_end - core_end
    all_edges = kept_core + tail_edges

    def _shift(r: tuple[int, int] | None) -> tuple[int, int] | None:
        return (r[0] + delta, r[1] + delta) if r is not None else None

    updated_res = replace(
        prior_res,
        edges=all_edges,
        reexport_aliases=reexp,
        core_edge_end=new_core_end,
        fastapi_edge_range=_shift(prior_res.fastapi_edge_range),
        nextjs_edge_range=_shift(prior_res.nextjs_edge_range),
        db_edge_range=_shift(prior_res.db_edge_range),
    )

    changed_ts = {f: scoped_facts[f] for f in scoped_facts if f.endswith(ALL_TS_EXTENSIONS)}
    if not any(f.endswith(ALL_TS_EXTENSIONS) for f in changed) or not changed_ts:
        return updated_res

    def _sym_res(expr: str, f: str) -> tuple[str, str, str] | None:
        return _resolve_symbol_ref(
            expr, import_map.get(f, {}), qualified_index, reexp,
            module_index, module_path_for_file(f), source_file=f, file_facts=scoped_facts,
        )

    nj = resolve_nextjs_react(
        file_facts=changed_ts,
        import_map=import_map,
        resolve_symbol=_sym_res,
        resolve_ts_file=lambda f, spec: _resolve_ts_module_file(
            f, spec, scoped_facts, ts_configs
        ),
        repo_root=repo_root,
    )
    return _merge_http(updated_res, nj, impact)
