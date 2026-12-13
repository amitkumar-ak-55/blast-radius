"""Fact delta indexing and LKG preservation helpers for ``snapshot_service``."""

from __future__ import annotations

import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.cache import build_cache_entry, deserialize_file_facts
from blastradius.indexer import FileFacts, parse_file
from blastradius.sqlite_cache import LazyFileFactsMap, compute_facts_flags


@dataclass
class SyncDeltaResult:
    """Result of reconciling unchanged cached facts and parsing changed files."""

    unchanged_hashes: dict[str, str]
    unchanged_warnings: dict[str, list[str]]
    unchanged_contracts: set[str]
    unchanged_flags: dict[str, int]
    preloaded_facts: dict[str, FileFacts]
    effective_hashes: dict[str, str]
    changed_to_save: dict[str, tuple[str, FileFacts]]
    new_cache_entries: dict[str, Any]
    stale_files: list[dict[str, str]]
    lkg_warnings: list[str]


def stale_error_message(facts: FileFacts, posix_path: str) -> str:
    """Return a concise diagnostic message for a parse_error_stale FileFacts."""
    return facts.parse_error or (
        facts.warnings[0] if facts.warnings else f"syntax error in {posix_path}"
    )


def _prior_valid_facts(
    posix_path: str,
    base_facts: Mapping[str, FileFacts],
    disk_entries: dict[str, Any],
    prior_hashes: dict[str, str],
) -> tuple[FileFacts | None, str | None]:
    prior_hash = prior_hashes.get(posix_path)
    if posix_path in base_facts and prior_hash:
        pf = base_facts[posix_path]
        if pf.parse_status == "ok":
            return pf, prior_hash
    entry = disk_entries.get(posix_path)
    if isinstance(entry, dict) and "facts" in entry and isinstance(entry.get("hash"), str):
        try:
            pf = deserialize_file_facts(entry["facts"])
            if pf.parse_status == "ok":
                return pf, str(entry["hash"])
        except (KeyError, TypeError, ValueError):
            return None, None
    return None, None


def sync_file_facts(
    repo_root: Path,
    current_hashes: dict[str, str],
    prior_hashes: dict[str, str],
    changed: set[str],
    base_facts: Mapping[str, FileFacts],
    disk_stale: dict[str, str],
    disk_entries: dict[str, Any],
    path_map: dict[str, Path],
    raw_sources: dict[str, bytes],
    *,
    use_sqlite: bool,
    pack: Callable[[str, FileFacts], dict[str, Any]],
) -> SyncDeltaResult:
    """Reconcile unchanged lazy metadata and parse only changed files."""
    unchanged_hashes: dict[str, str] = {}
    unchanged_warnings: dict[str, list[str]] = {}
    unchanged_contracts: set[str] = set()
    unchanged_flags: dict[str, int] = {}
    preloaded_facts: dict[str, FileFacts] = {}
    effective_hashes: dict[str, str] = {}
    changed_to_save: dict[str, tuple[str, FileFacts]] = {}
    new_cache_entries: dict[str, Any] = {}
    stale_files: list[dict[str, str]] = []
    lkg_warnings: list[str] = []

    for posix_path, file_hash in current_hashes.items():
        if posix_path in changed:
            continue
        eff_hash = prior_hashes.get(posix_path, file_hash)
        effective_hashes[posix_path] = eff_hash
        if isinstance(base_facts, LazyFileFactsMap):
            unchanged_hashes[posix_path] = eff_hash
            if posix_path in base_facts._loaded:
                facts = base_facts._loaded[posix_path]
                preloaded_facts[posix_path] = facts
                if facts.warnings:
                    unchanged_warnings[posix_path] = list(facts.warnings)
                unchanged_flags[posix_path] = compute_facts_flags(posix_path, facts)
                if facts.contract_endpoints:
                    unchanged_contracts.add(posix_path)
                if facts.parse_status == "parse_error_stale":
                    stale_files.append(
                        {"error": stale_error_message(facts, posix_path), "file": posix_path}
                    )
            else:
                if posix_path in base_facts._warnings:
                    unchanged_warnings[posix_path] = list(base_facts._warnings[posix_path])
                if posix_path in base_facts._file_flags:
                    unchanged_flags[posix_path] = base_facts._file_flags[posix_path]
                if (
                    base_facts._contract_files is not None
                    and posix_path in base_facts._contract_files
                ):
                    unchanged_contracts.add(posix_path)
            if posix_path in disk_stale:
                stale_files.append({"error": disk_stale[posix_path], "file": posix_path})
        elif posix_path in base_facts:
            facts = base_facts[posix_path]
            preloaded_facts[posix_path] = facts
            unchanged_hashes[posix_path] = eff_hash
            if facts.warnings:
                unchanged_warnings[posix_path] = list(facts.warnings)
            unchanged_flags[posix_path] = compute_facts_flags(posix_path, facts)
            if facts.contract_endpoints:
                unchanged_contracts.add(posix_path)
            if facts.parse_status == "parse_error_stale":
                stale_files.append(
                    {"error": stale_error_message(facts, posix_path), "file": posix_path}
                )
            if not use_sqlite:
                new_cache_entries[posix_path] = (
                    disk_entries.get(posix_path) or pack(eff_hash, facts)
                )
        else:
            changed.add(posix_path)

    if changed:
        print(f"[blastradius] indexing {len(changed)} file(s)...", file=sys.stderr)
        for posix_path in sorted(changed):
            if (fpath := path_map.get(posix_path)) is None:
                continue
            facts = parse_file(fpath, repo_root, raw_bytes=raw_sources.get(posix_path))
            if facts.parse_status == "parse_error_stale":
                prior_facts, prior_hash = _prior_valid_facts(
                    posix_path, base_facts, disk_entries, prior_hashes
                )
                err_msg = stale_error_message(facts, posix_path)
                if prior_facts is not None and prior_hash is not None:
                    preloaded_facts[posix_path] = prior_facts
                    effective_hashes[posix_path] = prior_hash
                    unchanged_hashes[posix_path] = prior_hash
                    if prior_facts.warnings:
                        unchanged_warnings[posix_path] = list(prior_facts.warnings)
                    unchanged_flags[posix_path] = compute_facts_flags(posix_path, prior_facts)
                    changed_to_save[posix_path] = (prior_hash, prior_facts)
                    if not use_sqlite:
                        new_cache_entries[posix_path] = pack(prior_hash, prior_facts)
                    stale_files.append({"error": err_msg, "file": posix_path})
                    lkg_warnings.append(
                        f"LKG cache preserved for {posix_path} due to parse error: {err_msg}"
                    )
                    continue
                stale_files.append({"error": err_msg, "file": posix_path})
            cur_hash = current_hashes[posix_path]
            preloaded_facts[posix_path] = facts
            effective_hashes[posix_path] = cur_hash
            unchanged_hashes[posix_path] = cur_hash
            if facts.warnings:
                unchanged_warnings[posix_path] = list(facts.warnings)
            unchanged_flags[posix_path] = compute_facts_flags(posix_path, facts)
            if facts.contract_endpoints:
                unchanged_contracts.add(posix_path)
            changed_to_save[posix_path] = (cur_hash, facts)
            if pack is not build_cache_entry:
                pack(cur_hash, facts)
            if not use_sqlite:
                new_cache_entries[posix_path] = pack(cur_hash, facts)

    stale_files.sort(key=lambda s: s["file"])
    return SyncDeltaResult(
        unchanged_hashes=unchanged_hashes,
        unchanged_warnings=unchanged_warnings,
        unchanged_contracts=unchanged_contracts,
        unchanged_flags=unchanged_flags,
        preloaded_facts=preloaded_facts,
        effective_hashes=effective_hashes,
        changed_to_save=changed_to_save,
        new_cache_entries=new_cache_entries,
        stale_files=stale_files,
        lkg_warnings=lkg_warnings,
    )
