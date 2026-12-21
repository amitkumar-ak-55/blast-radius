"""Scoped forward-only outgoing resolution updates for ``incremental_check``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from blastradius.extractors.fastapi_resolver import resolve_fastapi_pydantic
from blastradius.extractors.nextjs_resolver import resolve_nextjs_react
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.incremental_scope import (
    ALL_TS_EXTENSIONS,
    expand_import_targets,
    updated_candidate_targets,
)
from blastradius.lazy_facts import FLAG_CONTRACTS, FLAG_ENV, FLAG_FASTAPI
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


def reconcile_ts_outgoing_only(
    curr_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    changed: set[str],
    repo_root: Path,
) -> ResolutionResult:
    """Update TS outgoing HTTP traces and candidate_targets cleanly without full TS resolve."""
    all_keys = {p: "" for p in curr_facts}
    ts_configs = _load_ts_path_config(repo_root)
    needed = expand_import_targets(changed, curr_facts, all_keys, {}, ts_configs)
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

    nj = resolve_nextjs_react(
        file_facts=changed_ts,
        import_map=import_map,
        resolve_symbol=_sym_res,
        resolve_ts_file=lambda f, spec: _resolve_ts_module_file(f, spec, scoped_facts, ts_configs),
        repo_root=repo_root,
    )
    kept_traced = tuple(t for t in prior_res.traced_http_calls if t.file not in changed_ts)
    kept_extra = tuple(e for e in prior_res.extra_client_endpoints if e.file not in changed_ts)
    kept_sup = frozenset(
        (f, ln) for f, ln in prior_res.suppressed_client_sites if f not in changed_ts
    )
    kept_rw = {
        k: v for k, v in prior_res.client_rewrite_evidence.items() if k[0] not in changed_ts
    }
    updated = replace(
        prior_res,
        candidate_targets=cand_targets,
        reexport_aliases=reexp,
        traced_http_calls=kept_traced + nj.traced_http_calls,
        extra_client_endpoints=kept_extra + nj.extra_client_endpoints,
        suppressed_client_sites=kept_sup | nj.suppressed_client_sites,
        client_rewrite_evidence={**kept_rw, **nj.client_rewrite_evidence},
        has_traced_http_calls=True,
    )
    return _copy_raw_edges_loader(prior_res, updated)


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
        if ((rel.endswith(".py") and (fl & (FLAG_FASTAPI | FLAG_CONTRACTS))) or (fl & FLAG_ENV))
        and rel in curr_facts
    ]
    if hasattr(curr_facts, "prefetch"):
        curr_facts.prefetch(seed_keys)
    fp_files: dict[str, FileFacts] = {rel: curr_facts[rel] for rel in seed_keys}
    for rel in changed:
        if rel.endswith(".py") and rel in curr_facts:
            fp_files[rel] = curr_facts[rel]
    mod_idx = {module_path_for_file(p): p for p in sorted(curr_facts)}
    for rel in expand_import_targets(
        set(fp_files), curr_facts, {p: "" for p in curr_facts}, mod_idx
    ):
        if rel in curr_facts:
            fp_files[rel] = curr_facts[rel]
    module_index, qualified_index, _ = _build_indexes(fp_files)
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
    all_keys = {p: "" for p in curr_facts}
    has_src_pkg = "src/__init__.py" in curr_facts
    all_mod_index: dict[str, str] = {}
    for p in sorted(curr_facts):
        mp = module_path_for_file(p)
        all_mod_index[mp] = p
        if not has_src_pkg and mp.startswith("src."):
            all_mod_index.setdefault(mp[4:], p)
    ts_configs = _load_ts_path_config(repo_root)
    needed = expand_import_targets(changed, curr_facts, all_keys, all_mod_index, ts_configs)
    if has_src_pkg:
        needed.add("src/__init__.py")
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
    kept_traced = tuple(t for t in prior_res.traced_http_calls if t.file not in changed_ts)
    kept_extra = tuple(e for e in prior_res.extra_client_endpoints if e.file not in changed_ts)
    kept_sup = frozenset(
        (f, ln) for f, ln in prior_res.suppressed_client_sites if f not in changed_ts
    )
    kept_rw = {
        k: v for k, v in prior_res.client_rewrite_evidence.items() if k[0] not in changed_ts
    }
    return replace(
        updated_res,
        traced_http_calls=kept_traced + nj.traced_http_calls,
        extra_client_endpoints=kept_extra + nj.extra_client_endpoints,
        suppressed_client_sites=kept_sup | nj.suppressed_client_sites,
        client_rewrite_evidence={**kept_rw, **nj.client_rewrite_evidence},
        has_traced_http_calls=True,
    )
