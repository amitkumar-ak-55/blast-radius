"""Canonical Python/TS symbol, module, and namespace alias collection for contracts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from blastradius.contract_module_aliases import (
    build_py_module_lookup,
    build_scoped_mod_to_file,
    is_external_or_stdlib_py_module,
    resolve_py_fallback,
    resolve_py_mod_for_file,
)
from blastradius.contract_scope_index import iter_scoped_edge_tuples
from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.resolver import _resolve_relative_import, _resolve_ts_module_file


def _follow_reexport_qn(start_qn: str, reexport_map: Mapping[str, str]) -> str:
    cur = start_qn
    seen: set[str] = {cur}
    for _ in range(8):
        nxt = reexport_map.get(cur)
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        cur = nxt
    return cur


def _split_qn_file(qn: str, mod_to_file: Mapping[str, str]) -> tuple[str, str] | None:
    if "." not in qn:
        return None
    mod, sym = qn.rsplit(".", 1)
    if (tgt := mod_to_file.get(mod)) is not None:
        return (tgt, sym)
    return None


def _trace_py_target(
    start_file: str,
    orig: str,
    facts_map: Mapping[str, FileFacts],
    mod_to_file: Mapping[str, str],
    reexport_map: Mapping[str, str],
    scoped_maps: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[str, str]:
    """Follow Python package/module re-exports conservatively to defining file."""
    cur_file, cur_sym = start_file, orig
    seen: set[tuple[str, str]] = {(cur_file, cur_sym)}
    for _ in range(6):
        mp = module_path_for_file(cur_file)
        qn = _follow_reexport_qn(f"{mp}.{cur_sym}", reexport_map)
        if qn == f"{mp}.{cur_sym}" and mp.startswith("src."):
            qn_short = _follow_reexport_qn(f"{mp[4:]}.{cur_sym}", reexport_map)
            if qn_short != f"{mp[4:]}.{cur_sym}":
                qn = qn_short
        if qn != f"{mp}.{cur_sym}" and qn != f"{mp[4:]}.{cur_sym}":
            hit = _split_qn_file(qn, mod_to_file)
            if hit is not None and hit not in seen:
                seen.add(hit)
                cur_file, cur_sym = hit
                continue
        cf = facts_map.get(cur_file)
        if cf is None:
            break
        # If this file defines cur_sym itself, stop here.
        if any(d.name == cur_sym or d.name.endswith(f".{cur_sym}") for d in cf.definitions):
            break
        moved = False
        for imp in cf.imports:
            if not imp.is_from:
                continue
            rmod = (
                (_resolve_relative_import(cur_file, imp.module) or imp.module)
                if imp.module.startswith(".")
                else imp.module
            )
            for nm, al in imp.names:
                if nm == "*" or (al or nm) != cur_sym:
                    continue
                if (
                    nxt_file := resolve_py_mod_for_file(
                        cur_file, rmod, mod_to_file, scoped_maps or {}
                    )
                ) is not None and (nxt_file, nm) not in seen:
                    seen.add((nxt_file, nm))
                    cur_file, cur_sym = nxt_file, nm
                    moved = True
                    break
            if moved:
                break
        if not moved:
            break
    return cur_file, cur_sym


def _trace_ts_target(
    start_file: str,
    orig: str,
    facts_map: Mapping[str, FileFacts],
    ts_configs: list[Any],
    reexport_map: Mapping[str, str],
    *,
    ts_mod_cache: dict[tuple[str, str], str | None] | None = None,
) -> tuple[str, str]:
    """Follow TS barrel re-exports (named & star) to the defining file when present."""
    cur_file, cur_sym = start_file, orig
    mod_cache = ts_mod_cache if ts_mod_cache is not None else {}

    def _res_ts(sf: str, mod: str) -> str | None:
        sf_dir = sf.rsplit("/", 1)[0] if "/" in sf else ""
        ck = (sf_dir, mod)
        if ck not in mod_cache:
            mod_cache[ck] = _resolve_ts_module_file(sf, mod, facts_map, ts_configs)
        return mod_cache[ck]

    # Multi-hop BFS across named & star barrel re-exports so multi-branch `export *`
    # chains find the actual defining module without stopping on unrelated branches.
    def _bfs_star(start: str, sym: str) -> tuple[str, str] | None:
        from collections import deque

        q: deque[tuple[str, str, int]] = deque([(start, sym, 0)])
        vis: set[tuple[str, str]] = {(start, sym)}
        while q:
            cf_path, s_name, depth = q.popleft()
            if depth >= 6:
                continue
            cf_obj = facts_map.get(cf_path)
            if cf_obj is None:
                continue
            if s_name == "default" and cf_obj.default_export is not None:
                return cf_path, cf_obj.default_export
            if s_name != "default" and any(d.name == s_name for d in cf_obj.definitions):
                return cf_path, s_name
            for rx in cf_obj.reexports:
                tgt = _res_ts(cf_path, rx.module)
                if tgt is None or tgt not in facts_map:
                    continue
                for nm, al in rx.names:
                    if nm == "*" and al is None:
                        if (tgt, s_name) not in vis:
                            vis.add((tgt, s_name))
                            q.append((tgt, s_name, depth + 1))
                    elif nm != "*" and (al or nm) == s_name:
                        if (tgt, nm) not in vis:
                            vis.add((tgt, nm))
                            q.append((tgt, nm, depth + 1))
        return None

    resolved = _bfs_star(cur_file, cur_sym)
    if resolved is not None:
        cur_file, cur_sym = resolved
    if cur_file in facts_map and cur_sym == "default":
        cur_sym = facts_map[cur_file].default_export or "default"
    return cur_file, cur_sym


def _is_bare_external_ts_specifier(
    from_file: str,
    specifier: str,
    ts_configs: list[Any],
) -> bool:
    """Return True when ``specifier`` is an external package (not relative or ts-alias)."""
    spec = specifier.strip().replace("\\", "/")
    if not spec or spec.startswith((".", "/")):
        return False
    for cfg_dir, ts_base_url, ts_paths in ts_configs:
        if cfg_dir and not from_file.startswith(f"{cfg_dir}/"):
            continue
        if ts_base_url:
            return False
        for pat in ts_paths:
            if "*" in pat:
                prefix, suffix = pat.split("*", 1)
                if spec.startswith(prefix) and spec.endswith(suffix):
                    return False
            elif spec == pat:
                return False
    return True


def collect_import_aliases(
    facts_map: Mapping[str, FileFacts],
    res: Any,
    extra_target_files: set[str] | None = None,
    candidate_files: set[str] | None = None,
    ts_configs: list[Any] | None = None,
    precomputed_lookup: tuple[
        dict[str, str],
        dict[str, dict[str, str]],
        tuple[set[str], set[str], set[str]],
    ] | None = None,
) -> dict[str, dict[str, tuple[str, str]]]:
    """Collect local symbol -> ``(producer_file, orig_symbol)`` mappings."""
    fact_keys = set(facts_map)
    scan_files = (
        sorted(candidate_files & fact_keys) if candidate_files is not None else sorted(fact_keys)
    )
    if not scan_files:
        return {}
    aliases: dict[str, dict[str, tuple[str, str]]] = {}
    import_targets: dict[tuple[str, str], tuple[int, str]] = {}
    edge_target_by_orig: dict[tuple[str, str], tuple[int, str]] = {}
    candidate_orders: dict[tuple[str, str], int] = {}
    for order, sf, tf, tname, cgroup in iter_scoped_edge_tuples(res, candidate_files):
        if cgroup:
            candidate_orders[sf, cgroup] = order
            continue
        if tf and "." in tname:
            parts = tname.split(".")
            for offset in range(1, len(parts)):
                import_targets[sf, ".".join(parts[offset:])] = (order, tf)
        if tf and sf != tf:
            orig = tname.rsplit(".", 1)[-1]
            if orig:
                edge_target_by_orig[sf, orig] = (order, tf)
    raw_cand_targets = getattr(res, "candidate_targets", {})
    groups: dict[str, dict[str, list[str]]] = {}

    def _get_group(grp: str) -> dict[str, list[str]]:
        cached = groups.get(grp)
        if cached is not None:
            return cached
        suffixes: dict[str, list[str]] = {}
        for name, file in raw_cand_targets.get(grp, ()):
            parts = name.split(".")
            for offset in range(1, len(parts)):
                suffix = ".".join(parts[offset:])
                prior = suffixes.setdefault(suffix, [])
                if file in prior:
                    prior.remove(file)
                prior.append(file)
                del prior[:-2]
        groups[grp] = suffixes
        return suffixes

    if precomputed_lookup is not None:
        mod_to_file, scoped_maps, py_lookup = precomputed_lookup
    else:
        all_files = (extra_target_files or set()) | fact_keys
        mod_to_file, scoped_maps = build_scoped_mod_to_file(all_files)
        py_lookup = build_py_module_lookup(mod_to_file, scoped_maps)
    reexport_map: Mapping[str, str] = getattr(res, "reexport_aliases", {}) or {}
    cfgs = ts_configs if ts_configs is not None else []
    if hasattr(facts_map, "prefetch"):
        facts_map.prefetch(scan_files)
    ts_mod_cache: dict[tuple[str, str], str | None] = {}
    ts_trace_cache: dict[tuple[str, str], tuple[str, str]] = {}

    for cfile in scan_files:
        cfacts = facts_map[cfile]
        for imp in cfacts.imports:
            if cfacts.language == "python":
                if not imp.is_from:
                    continue
                rmod = (
                    (_resolve_relative_import(cfile, imp.module) or imp.module)
                    if imp.module.startswith(".")
                    else imp.module
                )
                tgt_by_mod = resolve_py_mod_for_file(cfile, rmod, mod_to_file, scoped_maps)
                is_rel = imp.module.startswith(".")
                if tgt_by_mod is None and is_external_or_stdlib_py_module(
                    is_rel, rmod, mod_to_file, scoped_maps, lookup=py_lookup
                ):
                    continue
                for orig, alias in imp.names:
                    if orig == "*":
                        continue
                    loc = alias or orig
                    # Resolve via reexport_aliases or __init__ chain before accepting tgt_by_mod.
                    if tgt_by_mod is not None:
                        sub_mod = f"{rmod}.{orig}" if rmod else orig
                        init_defines = tgt_by_mod in facts_map and any(
                            d.name == orig or d.name.endswith(f".{orig}")
                            for d in facts_map[tgt_by_mod].definitions
                        )
                        if (
                            not init_defines
                            and resolve_py_mod_for_file(
                                cfile, sub_mod, mod_to_file, scoped_maps
                            )
                            is not None
                            and reexport_map.get(
                                f"{module_path_for_file(tgt_by_mod)}.{orig}"
                            )
                            is None
                        ):
                            # `from pkg import submod` is a submodule import.
                            continue
                        tfile, tsym = _trace_py_target(
                            tgt_by_mod, orig, facts_map, mod_to_file, reexport_map, scoped_maps
                        )
                        aliases.setdefault(cfile, {})[loc] = (tfile, tsym)
                        continue
                    cand_hit = resolve_py_fallback(
                        cfile, rmod, orig, loc, import_targets, edge_target_by_orig,
                        candidate_orders, _get_group, mod_to_file, facts_map, scoped_maps,
                        is_relative=is_rel, lookup=py_lookup,
                    )
                    if cand_hit is not None:
                        aliases.setdefault(cfile, {})[loc] = cand_hit
            else:
                cdir = cfile.rsplit("/", 1)[0] if "/" in cfile else ""
                mkey = (cdir, imp.module)
                if mkey not in ts_mod_cache:
                    ts_mod_cache[mkey] = _resolve_ts_module_file(
                        cfile, imp.module, facts_map, cfgs
                    )
                ts_tgt = ts_mod_cache[mkey]
                if ts_tgt is None and _is_bare_external_ts_specifier(cfile, imp.module, cfgs):
                    continue
                for orig, alias in imp.names:
                    if orig == "*":
                        continue
                    loc = alias or orig
                    if ts_tgt is not None:
                        tkey = (ts_tgt, orig)
                        if tkey not in ts_trace_cache:
                            ts_trace_cache[tkey] = _trace_ts_target(
                                ts_tgt, orig, facts_map, cfgs, reexport_map,
                                ts_mod_cache=ts_mod_cache,
                            )
                        aliases.setdefault(cfile, {})[loc] = ts_trace_cache[tkey]
                        continue
                    match = import_targets.get((cfile, orig), (-1, ""))
                    eff_orig = orig
                    edge_hit = edge_target_by_orig.get((cfile, orig), (-1, ""))
                    if edge_hit[0] > match[0]:
                        match = edge_hit
                    if orig == "default":
                        def_hit = edge_target_by_orig.get((cfile, loc), (-1, ""))
                        if def_hit[0] > match[0]:
                            match = def_hit
                            eff_orig = loc
                    group = f"typescript:{eff_orig.rsplit('.', 1)[-1]}"
                    candidate_order = candidate_orders.get((cfile, group), -1)
                    tgts = _get_group(group).get(eff_orig, [])
                    if tgts and candidate_order > match[0]:
                        match = (candidate_order, tgts[-1])
                    if match[1]:
                        if orig == "default" and match[1] in facts_map:
                            eff_orig = facts_map[match[1]].default_export or eff_orig
                        aliases.setdefault(cfile, {})[loc] = (match[1], eff_orig)
    return aliases
