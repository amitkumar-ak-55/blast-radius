"""Python module-alias and TS namespace-alias collection for contract checking."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.resolver import _resolve_relative_import, _resolve_ts_module_file


def build_mod_to_file(all_files: Iterable[str]) -> dict[str, str]:
    """Map dotted module paths (and unambiguous non-package source-root aliases) to paths."""
    file_set = set(all_files)
    exact: dict[str, str] = {}
    src_alias: dict[str, str] = {}
    root_candidates: dict[str, list[str]] = {}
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
            if short_mp:
                root_candidates.setdefault(short_mp, []).append(f)
    merged = {
        k: files[0]
        for k, files in root_candidates.items()
        if len(files) == 1
    }
    merged.update(src_alias)
    merged.update(exact)
    return merged


def collect_py_module_aliases(
    facts_map: Mapping[str, FileFacts],
    extra_target_files: set[str] | None = None,
    candidate_files: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Map ``cfile -> {mod_chain: file}`` for ``import mod`` & ``from pkg import mod``."""
    fact_keys = set(facts_map)
    mod_to_file = build_mod_to_file((extra_target_files or set()) | fact_keys)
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
                    if (tgt := mod_to_file.get(orig)) is not None:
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
                    if (tgt := mod_to_file.get(sub_mod)) is not None:
                        mod_map[alias or orig] = tgt
    return {k: v for k, v in out.items() if v}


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
