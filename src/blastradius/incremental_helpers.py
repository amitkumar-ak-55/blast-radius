"""Focused graph-delta helpers for ``incremental_resolver`` to keep helpers < 350 lines."""

from __future__ import annotations

import sys
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.incremental_scope import OverlayFactsMap
from blastradius.lazy_facts import FLAG_REEXPORT, FLAG_SYS_PATH, LazyFileFactsMap
from blastradius.resolver import (
    ResolutionResult,
    _resolve_relative_import,
    _resolve_ts_module_file,
)


def collect_reexport_importers(
    file_facts: Mapping[str, FileFacts],
    import_map: Mapping[str, dict[str, tuple[str, str]]],
    module_index: Mapping[str, str],
    ts_configs: list[Any] | None = None,
    files: set[str] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Map ``syntactic_imported_file -> (importer, ...)`` when re-exports bypass a file."""
    acc: dict[str, set[str]] = {}
    cfgs = ts_configs if ts_configs is not None else []
    ts_mod_cache: dict[tuple[str, str], str | None] = {}
    scan = sorted(files) if files is not None else sorted(file_facts)
    for pf in scan:
        ffacts = file_facts.get(pf)
        if ffacts is None:
            continue
        imap = import_map.get(pf, {})
        pf_dir = pf.rsplit("/", 1)[0] if "/" in pf else ""
        for imp in ffacts.imports:
            if ffacts.language == "python":
                rmod = (
                    (_resolve_relative_import(pf, imp.module) or imp.module)
                    if imp.module.startswith(".")
                    else imp.module
                )
                syn_file = module_index.get(rmod) if rmod else None
            else:
                mkey = (pf_dir, imp.module)
                if mkey not in ts_mod_cache:
                    ts_mod_cache[mkey] = _resolve_ts_module_file(pf, imp.module, file_facts, cfgs)
                syn_file = ts_mod_cache[mkey]
            if syn_file is None or syn_file == pf:
                continue
            for nm, al in imp.names:
                if nm == "*":
                    acc.setdefault(syn_file, set()).add(pf)
                    continue
                entry = imap.get(al or nm)
                if entry is not None and entry[1] != syn_file:
                    acc.setdefault(syn_file, set()).add(pf)
    return {k: tuple(sorted(v)) for k, v in acc.items() if v}


def update_reexport_importers(
    prior: Mapping[str, tuple[str, ...]],
    recompute_files: set[str],
    deleted: set[str],
    scoped_facts: Mapping[str, FileFacts],
    import_map: Mapping[str, dict[str, tuple[str, str]]],
    module_index: Mapping[str, str],
    ts_configs: list[Any] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Incrementally update ``reexport_importers`` across ``recompute_files``."""
    drop = recompute_files | deleted
    acc: dict[str, set[str]] = {}
    for syn_file, imps in prior.items():
        if syn_file in deleted:
            continue
        if kept := [f for f in imps if f not in drop]:
            acc[syn_file] = set(kept)
    fresh = collect_reexport_importers(
        scoped_facts, import_map, module_index, ts_configs=ts_configs, files=recompute_files
    )
    for syn_file, imps in fresh.items():
        acc.setdefault(syn_file, set()).update(imps)
    return {k: tuple(sorted(v)) for k, v in acc.items() if v}


def collect_recompute_files(
    prior_res: ResolutionResult,
    changed: set[str],
    changed_set: set[str],
    deleted: set[str],
    bare_names: set[str],
    current_hashes: dict[str, str],
    file_facts: Mapping[str, FileFacts],
) -> set[str]:
    """Compute files whose core edges must be re-resolved incrementally."""
    recompute = set(changed_set) - deleted
    unres = getattr(prior_res, "unresolved_imports", {})
    if unres:
        for bn in bare_names:
            for sf in unres.get(bn, ()):
                if sf in current_hashes:
                    recompute.add(sf)
        for cf in changed - deleted:
            mod_tail = module_path_for_file(cf).rsplit(".", 1)[-1]
            for sf in unres.get(mod_tail, ()):
                if sf in current_hashes:
                    recompute.add(sf)
    core_edges = prior_res.edges[: prior_res.core_edge_end]
    for e in core_edges:
        if e.source_file not in current_hashes:
            continue
        if e.target_file in changed_set:
            recompute.add(e.source_file)
        elif e.candidate_group and e.candidate_group.partition(":")[2] in bare_names:
            recompute.add(e.source_file)

    reexp_set = (
        file_facts.files_with_flag(FLAG_REEXPORT)
        if isinstance(file_facts, (LazyFileFactsMap, OverlayFactsMap))
        else set()
    )
    reexp_imps = getattr(prior_res, "reexport_importers", {})
    by_target: dict[str, list[Any]] = {}
    for e in core_edges:
        if e.source_file in current_hashes and e.target_file:
            by_target.setdefault(e.target_file, []).append(e)
    imported_changed = {
        e.source_file
        for e in core_edges
        if e.edge_type == "import" and e.target_file in changed_set
    }
    work = sorted(recompute)
    while work:
        cur = work.pop()
        for sf in reexp_imps.get(cur, ()):
            if sf in current_hashes and sf not in recompute:
                recompute.add(sf)
                work.append(sf)
        for e in by_target.get(cur, ()):
            sf = e.source_file
            if sf not in recompute and (
                cur in reexp_set
                or (e.edge_type == "import" and cur in imported_changed)
                or cur.endswith((".ts", ".tsx"))
            ):
                recompute.add(sf)
                work.append(sf)
    return recompute


def filter_deleted_fastapi(
    prior_res: ResolutionResult, deleted: set[str]
) -> tuple[list[Any], dict[Any, Any], dict[str, Any], dict[Any, Any]]:
    """Copy prior FastAPI edges/state while stripping deleted files."""
    fa_range = prior_res.fastapi_edge_range
    kept_edges = (
        [
            replace(e)
            for e in prior_res.edges[fa_range[0] : fa_range[1]]
            if e.source_file not in deleted and e.target_file not in deleted
        ]
        if fa_range is not None
        else []
    )
    resolved_routes = {
        k: [ep for ep in v if ep.file not in deleted]
        for k, v in prior_res.resolved_routes.items()
        if k[0] not in deleted
    }
    return kept_edges, resolved_routes, dict(prior_res.pydantic_models), {}


def filter_deleted_nextjs(
    prior_res: ResolutionResult, deleted: set[str]
) -> tuple[Any, ...]:
    """Copy prior Next.js edges/state while stripping deleted files."""
    nx_range = prior_res.nextjs_edge_range
    kept_edges = (
        [
            replace(e)
            for e in prior_res.edges[nx_range[0] : nx_range[1]]
            if e.source_file not in deleted and e.target_file not in deleted
        ]
        if nx_range is not None
        else []
    )
    jsx_slots = {k: v for k, v in prior_res.jsx_prop_slots.items() if v not in deleted}
    comp_props = dict(prior_res.component_props)
    extra_cli = tuple(e for e in prior_res.extra_client_endpoints if e.file not in deleted)
    b_viols = tuple(
        v
        for v in prior_res.boundary_violations
        if v.client_file not in deleted and v.server_file not in deleted
    )
    sup_sites = frozenset(
        (f, ln) for f, ln in prior_res.suppressed_client_sites if f not in deleted
    )
    rw_ev = {k: v for k, v in prior_res.client_rewrite_evidence.items() if k[0] not in deleted}
    traced = tuple(t for t in prior_res.traced_http_calls if t.file not in deleted)
    return kept_edges, jsx_slots, comp_props, {}, extra_cli, b_viols, sup_sites, rw_ev, traced


def update_unresolved_imports(
    prior_unres: dict[str, tuple[str, ...]],
    recompute_files: set[str],
    deleted: set[str],
    scoped_facts: Mapping[str, FileFacts],
    import_map: dict[str, dict[str, tuple[str, str]]],
) -> dict[str, tuple[str, ...]]:
    """Incrementally maintain ``unresolved_imports`` across ``recompute_files``."""
    drop = recompute_files | deleted
    acc: dict[str, set[str]] = {}
    for k, files in prior_unres.items():
        if kept := [f for f in files if f not in drop]:
            acc[k] = set(kept)
    stdlib_names: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset())
    for pf in sorted(recompute_files):
        ffacts = scoped_facts.get(pf)
        if ffacts is None:
            continue
        imap = import_map.get(pf, {})
        for imp in ffacts.imports:
            if imp.module.split(".", 1)[0] in stdlib_names:
                continue
            mod_tail = imp.module.rsplit(".", 1)[-1].rsplit("/", 1)[-1]
            for nm, al in imp.names:
                if (al or nm) not in imap:
                    acc.setdefault(nm, set()).add(pf)
                    if mod_tail:
                        acc.setdefault(mod_tail, set()).add(pf)
    return {k: tuple(sorted(v)) for k, v in acc.items() if 1 <= len(v) <= 50}


def collect_py_scoped_roots(
    repo_root: Path,
    file_facts: Mapping[str, FileFacts],
    current_hashes: Mapping[str, str],
    *,
    known_files: Any = None,
) -> tuple[list[tuple[str, str]], bool, dict[str, str]]:
    """Collect Python root evidences (pyproject, Dockerfile, sys.path) and module index."""
    from blastradius.python_root_evidence import (
        _discover_dockerfile_roots,
        _discover_pyproject_roots,
        _iter_contained_files,
        resolve_sys_path_evidence,
    )

    has_src_pkg = "src/__init__.py" in current_hashes
    all_mod_index: dict[str, str] = {}
    for p in sorted(current_hashes):
        mp = module_path_for_file(p)
        all_mod_index[mp] = p
        if not has_src_pkg and mp.startswith("src."):
            all_mod_index.setdefault(mp[4:], p)

    root_resolved = repo_root.resolve()
    cfg_files = _iter_contained_files(
        root_resolved,
        frozenset({"pyproject.toml", "Dockerfile"}),
        prefixes=("Dockerfile.",),
        known_files=known_files,
    )
    py_evs, _, _ = _discover_pyproject_roots(
        root_resolved, files=[p for p in cfg_files if p.name == "pyproject.toml"]
    )
    dk_evs, _, _ = _discover_dockerfile_roots(
        root_resolved, files=[p for p in cfg_files if p.name != "pyproject.toml"]
    )
    sys_evs: list[Any] = []
    if isinstance(file_facts, (LazyFileFactsMap, OverlayFactsMap)):
        sys_files = sorted(file_facts.files_with_flag(FLAG_SYS_PATH) & set(current_hashes))
        if sys_files and hasattr(file_facts, "prefetch"):
            file_facts.prefetch(sys_files)
    else:
        sys_files = [
            p
            for p in sorted(current_hashes)
            if (ff := file_facts.get(p)) is not None and ff.sys_path_mutations
        ]
    if sys_files:
        root_resolved = repo_root.resolve()
        dir_cache: dict[str, str | None] = {}
        for pf in sys_files:
            ff = file_facts.get(pf)
            if ff is None or ff.language != "python" or ff.parse_status != "ok":
                continue
            if not ff.sys_path_mutations:
                continue
            evs, _, _ = resolve_sys_path_evidence(
                pf,
                ff.sys_path_mutations,
                root_resolved,
                dir_cache=dir_cache,
                root_resolved=root_resolved,
            )
            sys_evs.extend(evs)
    py_scoped_roots = [(e.root_rel, e.scope_dir) for e in (*py_evs, *dk_evs, *sys_evs)]
    return py_scoped_roots, has_src_pkg, all_mod_index
