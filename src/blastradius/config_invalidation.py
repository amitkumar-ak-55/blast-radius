"""Scoped config (Dockerfile, tsconfig) and Next.js proxy invalidation helpers."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from blastradius.extractors.nextjs_proxy import parse_app_router_catchall
from blastradius.extractors.nextjs_resolver import resolve_nextjs_react
from blastradius.graph_snapshot_update import update_prebuilt_graph
from blastradius.identity import DeclarationIndex
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.incremental_helpers import collect_recompute_files, collect_reexport_importers
from blastradius.incremental_scope import (
    ALL_TS_EXTENSIONS,
    prune_stale_reexports,
    updated_candidate_targets,
)
from blastradius.lazy_facts import FLAG_STRUCTURED, FLAG_SYS_PATH, LazyFileFactsMap
from blastradius.python_root_evidence import _discover_dockerfile_roots
from blastradius.resolver import (
    ResolutionResult,
    _build_import_map,
    _build_indexes,
    _build_qualified_suffix_index,
    _load_ts_path_config,
    _resolve_core_edges_for_files,
    _resolve_symbol_ref,
    _resolve_ts_module_file,
)
from blastradius.service_ownership import (
    OwnershipIndex,
    build_ownership_index,
    recorroborate_rewrites,
)


def _is_dockerfile_rel(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name == "Dockerfile" or name.startswith("Dockerfile.")


def _is_ts_config_rel(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name.startswith(("tsconfig", "jsconfig")) and name.endswith(".json")


def _try_dockerfile_only(
    *,
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    prior_res: ResolutionResult,
    prior_own: OwnershipIndex,
    prior_pb: dict[str, Any] | None,
    head_meta: dict[str, Any],
    build_graph_fn: Any,
) -> Any | None:
    if tuple(_discover_dockerfile_roots(repo_root)[1]) != tuple(
        head_meta.get("docker_workdirs", ())
    ):
        return None
    new_rw, new_hints = recorroborate_rewrites(
        prior_own.frontend_rewrites, prior_own.file_service, repo_root
    )
    if new_rw == dict(prior_own.frontend_rewrites) and new_hints == dict(
        prior_own.frontend_service_hint
    ):
        return build_graph_fn(
            prior_res, file_facts, repo_root, ownership_index=prior_own, prebuilt_graph=prior_pb
        )
    new_own = OwnershipIndex()
    new_own.file_service = dict(prior_own.file_service)
    new_own.service_roots = prior_own.service_roots
    new_own.frontend_root_of_file = dict(prior_own.frontend_root_of_file)
    new_own.frontend_rewrites = new_rw
    new_own.frontend_service_hint = new_hints
    if prior_pb is not None and isinstance(file_facts, LazyFileFactsMap):
        c_keys = sorted(file_facts.files_with_contracts())
        file_facts.prefetch(c_keys)
        c_facts = [file_facts[p] for p in c_keys if p in file_facts]
        upd_pb = update_prebuilt_graph(
            prior_pb, {}, set(), prior_res, contract_facts=c_facts, ownership_index=new_own
        )
        return build_graph_fn(
            prior_res, file_facts, repo_root, ownership_index=new_own, prebuilt_graph=upd_pb
        )
    return build_graph_fn(prior_res, file_facts, repo_root, ownership_index=new_own)


def _ts_recompute_scope(
    ts_files: set[str], cfg_changed: set[str], d_chg: set[str],
    prior_res: ResolutionResult, file_facts: Mapping[str, FileFacts],
    effective_hashes: dict[str, str],
) -> set[str]:
    if not cfg_changed:
        return collect_recompute_files(
            prior_res, d_chg, d_chg, set(), set(), effective_hashes, file_facts
        ) & ts_files
    dirs: set[str] = set()
    for cfg in cfg_changed:
        d = cfg.rsplit("/", 1)[0] if "/" in cfg else ""
        if not d:
            return set(ts_files)
        dirs.add(d)
    return {
        f for f in ts_files if any(f == d or f.startswith(f"{d}/") for d in dirs)
    } or set(ts_files)


def _refresh_ts_or_proxy(
    *,
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    effective_hashes: dict[str, str],
    disk_flags: dict[str, int],
    prior_res: ResolutionResult,
    prior_own: OwnershipIndex,
    prior_pb: dict[str, Any] | None,
    cfg_changed: set[str],
    d_chg: set[str],
    build_graph_fn: Any,
) -> Any | None:
    if (
        prior_res.core_edge_end is None
        or prior_res.fastapi_edge_range is None
        or prior_res.nextjs_edge_range is None
        or prior_res.db_edge_range is None
        or any(disk_flags.get(f, 0) & (FLAG_SYS_PATH | FLAG_STRUCTURED) for f in d_chg)
    ):
        return None
    ts_files = {p for p in effective_hashes if p.endswith(ALL_TS_EXTENSIONS)}
    if hasattr(file_facts, "prefetch"):
        file_facts.prefetch(sorted(ts_files))
    ts_facts = {p: file_facts[p] for p in sorted(ts_files) if p in file_facts}
    ts_configs = _load_ts_path_config(repo_root)
    recompute = _ts_recompute_scope(
        ts_files, cfg_changed, d_chg, prior_res, file_facts, effective_hashes
    )
    mod_idx, q_idx, _ = _build_indexes(ts_facts)
    q_suf = _build_qualified_suffix_index(q_idx)
    cand_targets = (
        updated_candidate_targets(prior_res.candidate_targets, d_chg, set(), file_facts)
        if d_chg
        else dict(prior_res.candidate_targets)
    )
    imp_map, new_reexp, warnings = _build_import_map(
        ts_facts, mod_idx, q_idx, repo_root=repo_root, ts_configs=ts_configs
    )
    reexp = prune_stale_reexports(prior_res.reexport_aliases, new_reexp, recompute, set(), False)
    cls_bases = {
        d.qualified_name: d.base_classes
        for ff in ts_facts.values()
        for d in ff.definitions
        if d.kind in ("class", "interface")
    }
    cls_files = {
        d.qualified_name: d.file
        for ff in ts_facts.values()
        for d in ff.definitions
        if d.kind in ("class", "interface")
    }
    new_core = _resolve_core_edges_for_files(
        ts_facts, recompute, module_index=mod_idx, qualified_index=q_idx,
        qualified_suffix_index=q_suf, candidate_targets=cand_targets,
        import_map=imp_map, reexport_aliases=reexp, class_bases=cls_bases,
        class_files=cls_files, ts_configs=ts_configs,
    )
    edges = [
        e for e in prior_res.edges[: prior_res.core_edge_end] if e.source_file not in recompute
    ]
    edges.extend(new_core)
    edges.sort(key=lambda e: e.source_file)
    core_end = len(edges)
    delta = core_end - prior_res.core_edge_end
    fa_start, fa_end = prior_res.fastapi_edge_range
    edges.extend(prior_res.edges[fa_start:fa_end])
    fp_range = (fa_start + delta, fa_end + delta)

    def _sym_res(expr: str, f: str) -> tuple[str, str, str] | None:
        return _resolve_symbol_ref(
            expr, imp_map.get(f, {}), q_idx, reexp, mod_idx, module_path_for_file(f),
            source_file=f, file_facts=ts_facts,
        )

    nj_start = len(edges)
    nj = resolve_nextjs_react(
        file_facts=ts_facts, import_map=imp_map, resolve_symbol=_sym_res,
        resolve_ts_file=lambda f, spec: _resolve_ts_module_file(f, spec, ts_facts, ts_configs),
        repo_root=repo_root,
    )
    edges.extend(nj.edges)
    nj_range = (nj_start, len(edges))
    db_start = len(edges)
    edges.extend(prior_res.edges[slice(*prior_res.db_edge_range)])
    db_range = (db_start, len(edges))
    edges.extend(prior_res.edges[prior_res.db_edge_range[1] :])

    identity = DeclarationIndex(ts_facts)
    for e in edges:
        if not e.source_key and e.source_file in ts_facts:
            e.source_key = identity.key_for(e.source_file, e.source_name) or ""
        if not e.target_key and e.target_file in ts_facts:
            e.target_key = identity.key_for(e.target_file, e.target_name) or ""
    comp_by_key = {
        (identity.key_for(f, s) or f"{f}::{s}"): sp
        for (f, s), sp in nj.component_props_by_file.items()
    }
    new_res = ResolutionResult(
        edges=edges, reexport_aliases=reexp, candidate_targets=cand_targets,
        resolved_routes=dict(prior_res.resolved_routes),
        pydantic_models=dict(prior_res.pydantic_models),
        jsx_prop_slots=nj.jsx_prop_slots, component_props=nj.component_props,
        extra_client_endpoints=nj.extra_client_endpoints,
        boundary_violations=nj.boundary_violations,
        db_contracts=prior_res.db_contracts,
        structured_types=dict(prior_res.structured_types),
        pydantic_models_by_key=dict(prior_res.pydantic_models_by_key),
        component_props_by_key=comp_by_key,
        structured_types_by_key=dict(prior_res.structured_types_by_key),
        warnings=[w for w in prior_res.warnings if w not in set(warnings)] + warnings,
        suppressed_client_sites=nj.suppressed_client_sites,
        client_rewrite_evidence=nj.client_rewrite_evidence,
        traced_http_calls=nj.traced_http_calls, has_traced_http_calls=True,
        core_edge_end=core_end, fastapi_edge_range=fp_range,
        nextjs_edge_range=nj_range, db_edge_range=db_range,
        unresolved_imports={**getattr(prior_res, "unresolved_imports", {})},
        reexport_importers=collect_reexport_importers(
            ts_facts, imp_map, mod_idx, ts_configs=ts_configs
        ),
    )
    rebuilt_own = build_ownership_index(ts_facts, repo_root)
    new_rw, new_hints = recorroborate_rewrites(
        rebuilt_own.frontend_rewrites, prior_own.file_service, repo_root
    )
    new_own = OwnershipIndex()
    new_own.file_service = dict(prior_own.file_service)
    new_own.service_roots = prior_own.service_roots
    new_own.frontend_root_of_file = {
        **{
            k: v
            for k, v in prior_own.frontend_root_of_file.items()
            if not k.endswith(ALL_TS_EXTENSIONS)
        },
        **rebuilt_own.frontend_root_of_file,
    }
    new_own.frontend_rewrites = new_rw
    new_own.frontend_service_hint = new_hints

    upd_pb: dict[str, Any] | None = None
    if prior_pb is not None:
        c_keys = (
            file_facts.files_with_contracts()
            if isinstance(file_facts, LazyFileFactsMap)
            else set(effective_hashes)
        )
        if isinstance(file_facts, LazyFileFactsMap):
            file_facts.prefetch(sorted(c_keys & set(effective_hashes)))
        c_facts = [file_facts[p] for p in sorted(c_keys & set(effective_hashes))]
        chg_facts = {f: file_facts[f] for f in sorted(d_chg)} if d_chg else {}
        upd_pb = update_prebuilt_graph(
            prior_pb, chg_facts, set(), new_res, contract_facts=c_facts, ownership_index=new_own
        )
    return build_graph_fn(
        new_res, file_facts, repo_root, ownership_index=new_own, prebuilt_graph=upd_pb
    )


def try_scoped_config_or_proxy_refresh(
    *,
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    effective_hashes: dict[str, str],
    disk_flags: dict[str, int],
    head_meta: dict[str, Any] | None,
    cur_cfg_hashes: dict[str, str] | None,
    prior_prebuilt: dict[str, Any] | None,
    load_resolved_fn: Any,
    build_graph_fn: Any,
) -> Any | None:
    """Re-resolve only the affected domain for Dockerfile, tsconfig, or catch-all proxy edits."""
    del prior_prebuilt
    if (
        head_meta is None
        or not isinstance(cur_cfg_hashes, dict)
        or not isinstance(head_meta.get("config_hashes"), dict)
        or not isinstance(head_meta.get("hashes"), dict)
        or not isinstance(head_meta.get("facts_digest"), str)
    ):
        return None
    hh: dict[str, str] = head_meta["hashes"]
    base_cfg: dict[str, str] = head_meta["config_hashes"]
    d_chg = {p for p in effective_hashes if hh.get(p) != effective_hashes[p]}
    d_del = set(hh) - set(effective_hashes)
    cfg_changed = {
        k for k in set(base_cfg) | set(cur_cfg_hashes) if base_cfg.get(k) != cur_cfg_hashes.get(k)
    }
    if d_del or len(d_chg) > 50:
        return None
    is_docker_only = (
        bool(cfg_changed) and not d_chg and all(_is_dockerfile_rel(k) for k in cfg_changed)
    )
    is_tsconfig_only = (
        bool(cfg_changed) and not d_chg and all(_is_ts_config_rel(k) for k in cfg_changed)
    )
    is_proxy_ts = (
        not cfg_changed
        and bool(d_chg)
        and all(f.endswith(ALL_TS_EXTENSIONS) for f in d_chg)
        and any(parse_app_router_catchall(f) is not None for f in d_chg)
    )
    if not (is_docker_only or is_tsconfig_only or is_proxy_ts):
        return None
    h_loaded = load_resolved_fn(
        repo_root, head_meta["facts_digest"], head_meta["config_digest"],
        baseline=True, return_prebuilt=True, skip_edges=is_docker_only,
    )
    if h_loaded is None:
        return None
    prior_res, prior_own, prior_pb = h_loaded
    if is_docker_only:
        return _try_dockerfile_only(
            repo_root=repo_root, file_facts=file_facts, prior_res=prior_res,
            prior_own=prior_own, prior_pb=prior_pb, head_meta=head_meta,
            build_graph_fn=build_graph_fn,
        )
    return _refresh_ts_or_proxy(
        repo_root=repo_root, file_facts=file_facts, effective_hashes=effective_hashes,
        disk_flags=disk_flags, prior_res=prior_res, prior_own=prior_own, prior_pb=prior_pb,
        cfg_changed=cfg_changed, d_chg=d_chg, build_graph_fn=build_graph_fn,
    )
