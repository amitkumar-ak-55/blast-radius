"""Python module-alias and TS namespace-alias collection for contract checking."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import sys
from typing import Any

from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.resolver import _resolve_relative_import, _resolve_ts_module_file

_STDLIB_MODULES: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset())


def build_scoped_mod_to_file(
    all_files: Iterable[str],
) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Build global and prefix-scoped dotted Python module maps."""
    file_set = set(all_files)
    exact: dict[str, str] = {}
    src_alias: dict[str, str] = {}
    root_candidates: dict[str, list[str]] = {}
    scoped_candidates: dict[str, dict[str, list[str]]] = {}
    for f in sorted(file_set):
        mp = module_path_for_file(f)
        exact[mp] = f
        if mp.startswith("src."):
            src_alias.setdefault(mp[4:], f)
        if not f.endswith(".py"):
            continue
        parts = f.split("/")
        for idx in range(1, len(parts)):
            prefix = "/".join(parts[:idx])
            if f"{prefix}/__init__.py" in file_set:
                break
            short_mp = module_path_for_file("/".join(parts[idx:]))
            if short_mp and ("." in short_mp or short_mp not in _STDLIB_MODULES):
                root_candidates.setdefault(short_mp, []).append(f)
                scoped_candidates.setdefault(prefix, {}).setdefault(short_mp, []).append(f)
    merged = {
        k: files[0]
        for k, files in root_candidates.items()
        if len(files) == 1
    }
    merged.update(src_alias)
    merged.update(exact)
    scoped: dict[str, dict[str, str]] = {
        prefix: {k: files[0] for k, files in cmap.items() if len(files) == 1}
        for prefix, cmap in scoped_candidates.items()
    }
    return merged, scoped


def resolve_py_mod_for_file(
    cfile: str,
    mod_name: str,
    global_map: Mapping[str, str],
    scoped_maps: Mapping[str, Mapping[str, str]],
) -> str | None:
    """Resolve ``mod_name`` preferring the nearest enclosing non-package root of ``cfile``."""
    parts = cfile.split("/")[:-1]
    for end in range(len(parts), 0, -1):
        prefix = "/".join(parts[:end])
        if (smap := scoped_maps.get(prefix)) is not None and (
            hit := smap.get(mod_name)
        ) is not None:
            return hit
    return global_map.get(mod_name)


def build_mod_to_file(all_files: Iterable[str]) -> dict[str, str]:
    """Map dotted module paths (and unambiguous non-package source-root aliases) to paths."""
    return build_scoped_mod_to_file(all_files)[0]


def collect_py_module_aliases(
    facts_map: Mapping[str, FileFacts],
    extra_target_files: set[str] | None = None,
    candidate_files: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map ``cfile -> {mod_chain: file}`` for ``import mod`` & ``from pkg import mod``."""
    fact_keys = set(facts_map)
    mod_to_file, scoped_maps = build_scoped_mod_to_file((extra_target_files or set()) | fact_keys)
    scan_files = (
        sorted(candidate_files & fact_keys) if candidate_files is not None else sorted(fact_keys)
    )
    out: dict[str, dict[str, str]] = {}
    for cfile in scan_files:
        cfacts = facts_map[cfile]
        if cfacts.language != "python":
            continue
        mod_map = out.setdefault(cfile, {})
        for imp in cfacts.imports:
            if not imp.is_from:
                for orig, alias in imp.names:
                    if (
                        tgt := resolve_py_mod_for_file(
                            cfile, orig, mod_to_file, scoped_maps
                        )
                    ) is not None:
                        mod_map[alias or orig] = tgt
            else:
                rmod = (
                    (_resolve_relative_import(cfile, imp.module) or imp.module)
                    if imp.module.startswith(".")
                    else imp.module
                )
                for orig, alias in imp.names:
                    if orig == "*":
                        continue
                    sub_mod = f"{rmod}.{orig}" if rmod else orig
                    if (
                        tgt := resolve_py_mod_for_file(
                            cfile, sub_mod, mod_to_file, scoped_maps
                        )
                    ) is not None:
                        mod_map[alias or orig] = tgt
    return {k: v for k, v in out.items() if v}


def build_py_module_lookup(
    mod_to_file: Mapping[str, str],
    scoped_maps: Mapping[str, Mapping[str, str]] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Precompute O(1) module subpath, top-level, and suffix sets for alias fallback."""
    tops: set[str] = set()
    subpaths: set[str] = set()
    suffixes: set[str] = set()
    for m in mod_to_file:
        parts = m.split(".")
        tops.add(parts[0])
        for i in range(len(parts)):
            suffixes.add(".".join(parts[i:]))
            for j in range(i + 1, len(parts) + 1):
                subpaths.add(".".join(parts[i:j]))
    for smap in (scoped_maps or {}).values():
        for m in smap:
            parts = m.split(".")
            tops.add(parts[0])
            for i in range(len(parts)):
                for j in range(i + 1, len(parts) + 1):
                    subpaths.add(".".join(parts[i:j]))
    return tops, subpaths, suffixes


def is_external_or_stdlib_py_module(
    is_relative: bool,
    mod_clean: str,
    mod_to_file: Mapping[str, str],
    scoped_maps: Mapping[str, Mapping[str, str]] | None = None,
    *,
    lookup: tuple[set[str], set[str], set[str]] | None = None,
) -> bool:
    """Return True when a non-relative Python import targets an external/stdlib module."""
    if is_relative or not mod_clean:
        return False
    tops, subpaths, _ = lookup if lookup is not None else build_py_module_lookup(
        mod_to_file, scoped_maps
    )
    top = mod_clean.split(".", 1)[0]
    if top in _STDLIB_MODULES and top not in tops:
        return True
    return mod_clean not in subpaths


def resolve_py_fallback(
    cfile: str,
    mod_clean: str,
    orig: str,
    loc: str,
    import_targets: dict[tuple[str, str], tuple[int, str]],
    edge_target_by_orig: dict[tuple[str, str], tuple[int, str]],
    candidate_orders: dict[tuple[str, str], int],
    get_group: Any,
    mod_to_file: dict[str, str],
    facts_map: Mapping[str, FileFacts],
    scoped_maps: Mapping[str, Mapping[str, str]] | None = None,
    *,
    is_relative: bool = False,
    lookup: tuple[set[str], set[str], set[str]] | None = None,
) -> tuple[str, str] | None:
    """Fallback Python symbol resolution from edges/candidates for repo-internal modules."""
    if is_external_or_stdlib_py_module(
        is_relative, mod_clean, mod_to_file, scoped_maps, lookup=lookup
    ):
        return None
    match = import_targets.get((cfile, orig), (-1, ""))
    edge_hit = edge_target_by_orig.get((cfile, orig), (-1, ""))
    if edge_hit[0] > match[0]:
        match = edge_hit
    suffixes = lookup[2] if lookup is not None else None
    has_mod_match = (
        mod_clean in suffixes
        if suffixes is not None
        else (mod_clean in mod_to_file or any(m.endswith(f".{mod_clean}") for m in mod_to_file))
    )
    if match[1] and mod_clean and has_mod_match:
        tm = module_path_for_file(match[1])
        short_tm = tm[4:] if tm.startswith("src.") else tm
        if not (
            tm == mod_clean or short_tm == mod_clean
            or tm.endswith(f".{mod_clean}") or tm.endswith(f".{mod_clean}.{orig}")
        ):
            match = (-1, "")
    group = f"python:{orig.rsplit('.', 1)[-1]}"
    candidate_order = candidate_orders.get((cfile, group), -1)
    tgts = get_group(group).get(orig, [])
    if tgts and candidate_order > match[0]:
        valid = [
            t for t in tgts
            if (tm := module_path_for_file(t)) == mod_clean
            or (tm[4:] if tm.startswith("src.") else tm) == mod_clean
            or tm.endswith(f".{mod_clean}")
            or tm.endswith(f".{mod_clean}.{orig}")
            or not mod_clean
        ]
        if valid:
            match = (candidate_order, valid[-1])
    if match[1]:
        return (match[1], orig)
    return None


def collect_ts_namespace_aliases(
    facts_map: Mapping[str, FileFacts],
    ts_configs: list[Any],
    candidate_files: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map ``cfile -> {namespace_ident: target_ts_file}`` for ``import * as Ns``."""
    fact_keys = set(facts_map)
    scan_files = (
        sorted(candidate_files & fact_keys) if candidate_files is not None else sorted(fact_keys)
    )
    out: dict[str, dict[str, str]] = {}
    for cfile in scan_files:
        cfacts = facts_map[cfile]
        if cfacts.language == "python":
            continue
        ns_map = out.setdefault(cfile, {})
        for imp in cfacts.imports:
            tgt = _resolve_ts_module_file(cfile, imp.module, facts_map, ts_configs)
            if tgt is None:
                continue
            for orig, alias in imp.names:
                if orig == "*" and alias:
                    ns_map[alias] = tgt
    return {k: v for k, v in out.items() if v}
