"""Shared repository snapshots for verification and graph queries."""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from threading import RLock
from typing import Any

from blastradius.cache import (
    build_cache_entry,
    contained_cache_path,
    get_stale_files,
    load_resolved_snapshot,
    save_cache,
    save_resolved_snapshot,
)
from blastradius.file_hashing import (
    collect_config_hashes as _collect_config_hashes,
    collect_current_file_states as _collect_current_file_states,
    collect_current_hashes as _collect_current_hashes,
    hash_indexable_file as _hash_indexable_file,
)
from blastradius.fingerprints import digest_pairs as _digest_pairs
from blastradius.graph import BlastGraph, build_graph
from blastradius.graph_snapshot import serialize_prebuilt_graph
from blastradius.head_snapshot_cache import preserve_head_resolved_snapshot
from blastradius.incremental_resolver import resolve_incremental
from blastradius.indexer import FileFacts, index_repo
from blastradius.resolver import resolve_references
from blastradius.snapshot_sync import stale_error_message as _stale_error_message, sync_file_facts
from blastradius.sqlite_cache import (
    LazyFileFactsMap,
    compute_facts_flags,
    load_sqlite_index,
    save_sqlite_delta,
)

__all__ = [
    "_collect_config_hashes",
    "_collect_current_file_states",
    "_collect_current_hashes",
    "_hash_indexable_file",
    "cached_graph_state",
    "ensure_graph_state",
]

_GRAPH_CACHE_MAX_REPOS = 4
_CACHE_LOCK = RLock()
_graph_cache: dict[
    str, tuple[BlastGraph, Mapping[str, FileFacts], dict[str, str], dict[str, str]]
] = {}
_stat_cache: dict[str, tuple[int, dict[str, tuple[int, int, str]]]] = {}
_stale_files_cache: dict[str, list[dict[str, str]]] = {}
_disk_entries_cache: dict[str, dict[str, Any]] = {}


def _remember_repo_state(
    root_key: str,
    state: tuple[BlastGraph, Mapping[str, FileFacts], dict[str, str], dict[str, str]],
) -> None:
    """Store one repo snapshot and evict the least-recently-added repo past the cap."""
    with _CACHE_LOCK:
        _graph_cache.pop(root_key, None)
        _graph_cache[root_key] = state
        while len(_graph_cache) > _GRAPH_CACHE_MAX_REPOS:
            oldest = next(iter(_graph_cache))
            _graph_cache.pop(oldest, None)
            _stat_cache.pop(oldest, None)
            _stale_files_cache.pop(oldest, None)
            _disk_entries_cache.pop(oldest, None)


def cached_graph_state(
    repo_root: Path,
) -> tuple[BlastGraph, Mapping[str, FileFacts], dict[str, str], dict[str, str]] | None:
    """Return the in-memory snapshot for repo_root, if this process has one."""
    with _CACHE_LOCK:
        return _graph_cache.get(str(repo_root.resolve()))


def _collect_warnings(file_facts: Mapping[str, FileFacts]) -> list[str]:
    """Collect all file-level indexing warnings deterministically."""
    if isinstance(file_facts, LazyFileFactsMap):
        return file_facts.warnings_for_all()
    warnings: list[str] = []
    for posix_path in sorted(file_facts):
        warnings.extend(file_facts[posix_path].warnings)
    return warnings


def ensure_graph_state(
    repo_root: Path,
    *,
    persist_cache: bool = True,
    writer: Callable[..., bool] = save_cache,
    pack: Callable[[str, FileFacts], dict[str, Any]] = build_cache_entry,
) -> tuple[BlastGraph, list[str], list[dict[str, str]]]:
    """Return (BlastGraph, warnings, stale_files) preserving LKG facts on syntax errors."""
    repo_root = repo_root.resolve()
    if not persist_cache:
        fresh_facts = index_repo(repo_root)
        graph = build_graph(resolve_references(fresh_facts, repo_root), fresh_facts, repo_root)
        return graph, _collect_warnings(fresh_facts) + list(graph.warnings), [
            {"file": rel, "error": _stale_error_message(f, rel)}
            for rel, f in sorted(fresh_facts.items()) if f.parse_status == "parse_error_stale"
        ]
    contained_cache_path(repo_root)
    root_key = str(repo_root)
    now_ns = time.time_ns()
    raw_sources: dict[str, bytes] = {}
    prior_resolution = None
    prior_ownership = None
    prior_prebuilt = None
    prior_config_matches = True
    use_sqlite = writer is save_cache

    db_path: Path | None = None
    disk_warnings: dict[str, list[str]] = {}
    disk_contracts: set[str] = set()
    disk_stale: dict[str, str] = {}
    disk_flags: dict[str, int] = {}
    disk_entries: dict[str, Any] = {}

    if root_key in _graph_cache:
        with _CACHE_LOCK:
            mem_graph, mem_facts, mem_hashes, mem_config_hashes = _graph_cache[root_key]
            prior_resolution = mem_graph.resolution
            prior_ownership = mem_graph._ownership_index
            disk_entries = _disk_entries_cache.get(root_key, {})
        prelisted_cfg: list[Path] = []
        current_hashes, path_map, cur_stats = _collect_current_file_states(
            repo_root, bytes_out=raw_sources, known_hashes=mem_hashes,
            config_paths_out=prelisted_cfg,
        )
        current_config_hashes = _collect_config_hashes(
            repo_root, prelisted_configs=prelisted_cfg or None
        )
        config_digest = _digest_pairs(current_config_hashes.items())
        prior_config_matches = mem_config_hashes == current_config_hashes
        changed, deleted = get_stale_files(mem_hashes, current_hashes)
        if not changed and not deleted and prior_config_matches:
            preserve_head_resolved_snapshot(repo_root, mem_hashes, config_digest)
            with _CACHE_LOCK:
                _stat_cache[root_key] = (now_ns, cur_stats)
                stale = list(_stale_files_cache.get(root_key, []))
            return mem_graph, _collect_warnings(mem_facts) + list(mem_graph.warnings), stale
        if not changed and not deleted:
            mat_facts = (
                mem_facts.materialize_all()
                if isinstance(mem_facts, LazyFileFactsMap)
                else dict(mem_facts)
            )
            resolution = resolve_references(mat_facts, repo_root)
            graph = build_graph(resolution, mat_facts, repo_root=repo_root)
            save_resolved_snapshot(
                repo_root, _digest_pairs(mem_hashes.items()), config_digest,
                resolution, graph._ownership_index, prebuilt_graph=serialize_prebuilt_graph(graph),
            )
            _remember_repo_state(
                root_key, (graph, mem_facts, dict(mem_hashes), current_config_hashes)
            )
            with _CACHE_LOCK:
                _stat_cache[root_key] = (now_ns, cur_stats)
                stale = list(_stale_files_cache.get(root_key, []))
            return graph, _collect_warnings(mem_facts) + list(graph.warnings), stale
        base_facts: Mapping[str, FileFacts] = mem_facts
        prior_hashes = dict(mem_hashes)
        if isinstance(mem_facts, LazyFileFactsMap):
            disk_flags = dict(mem_facts._file_flags)
            db_path = mem_facts._db_path
        else:
            disk_flags = {p: compute_facts_flags(p, f) for p, f in mem_facts.items()}
    else:
        sq_idx = load_sqlite_index(repo_root) if use_sqlite else None
        if sq_idx is not None:
            prior_hashes, disk_warnings, disk_contracts, disk_stale, disk_flags, db_path = sq_idx
            base_facts = LazyFileFactsMap(
                prior_hashes, disk_warnings, db_path,
                contract_files=disk_contracts, file_flags=disk_flags, repo_root=repo_root,
            )
        else:
            prior_hashes = {}
            base_facts = {}
        prelisted_cfg = []
        current_hashes, path_map, cur_stats = _collect_current_file_states(
            repo_root, bytes_out=raw_sources, known_hashes=prior_hashes,
            config_paths_out=prelisted_cfg,
        )
        current_config_hashes = _collect_config_hashes(
            repo_root, prelisted_configs=prelisted_cfg or None
        )
        config_digest = _digest_pairs(current_config_hashes.items())
        changed, deleted = get_stale_files(prior_hashes, current_hashes)

    synced = sync_file_facts(
        repo_root, current_hashes, prior_hashes, changed, base_facts,
        disk_stale, disk_entries, path_map, raw_sources,
        use_sqlite=use_sqlite, pack=pack,
    )
    if isinstance(base_facts, LazyFileFactsMap):
        base_facts.close()

    cache_write_ok = True
    if changed or deleted:
        if use_sqlite:
            cache_write_ok = save_sqlite_delta(
                repo_root, changed_facts=synced.changed_to_save, deleted_paths=deleted
            )
            db_path = contained_cache_path(repo_root, "cache.sqlite")
        else:
            cache_write_ok = writer(repo_root, synced.new_cache_entries)
        if not cache_write_ok:
            synced.lkg_warnings.append("cache write failed; running with in-memory index")

    file_facts: Mapping[str, FileFacts] = (
        LazyFileFactsMap(
            synced.unchanged_hashes, synced.unchanged_warnings, db_path,
            preloaded=synced.preloaded_facts, contract_files=synced.unchanged_contracts,
            file_flags=synced.unchanged_flags, repo_root=repo_root,
        )
        if use_sqlite and db_path is not None and db_path.is_file()
        else synced.preloaded_facts
    )

    facts_digest = _digest_pairs(synced.effective_hashes.items())
    loaded = load_resolved_snapshot(
        repo_root, facts_digest, config_digest, return_prebuilt=True, skip_edges=True
    )
    if loaded is not None:
        resolution, ownership, prebuilt = loaded
        graph = build_graph(
            resolution, file_facts, repo_root, ownership_index=ownership, prebuilt_graph=prebuilt
        )
    else:
        if (changed or deleted) and (
            prior_resolution is None or prior_prebuilt is None or not prior_resolution.edges
        ):
            prior_loaded = load_resolved_snapshot(
                repo_root, _digest_pairs(prior_hashes.items()), config_digest, return_prebuilt=True
            )
            if prior_loaded is not None:
                prior_resolution, prior_ownership, prior_prebuilt = prior_loaded
        if prior_prebuilt is None and root_key in _graph_cache:
            prior_prebuilt = serialize_prebuilt_graph(_graph_cache[root_key][0])

        inc = (
            resolve_incremental(
                repo_root, file_facts, prior_resolution, prior_ownership, prior_prebuilt,
                changed, deleted, synced.effective_hashes, disk_flags,
                prior_config_matches=prior_config_matches,
            )
            if prior_resolution is not None and prior_ownership is not None
            else None
        )
        if inc is not None:
            resolution, ownership, updated_prebuilt = inc
            graph = build_graph(
                resolution, file_facts, repo_root,
                ownership_index=ownership, prebuilt_graph=updated_prebuilt,
            )
            if isinstance(file_facts, LazyFileFactsMap) and file_facts._corrupt_detected:
                mat_facts = file_facts.materialize_all()
                save_sqlite_delta(
                    repo_root,
                    changed_facts={
                        p: (synced.effective_hashes[p], mat_facts[p]) for p in mat_facts
                    },
                    reset_all=True,
                )
            if cache_write_ok:
                save_resolved_snapshot(
                    repo_root, facts_digest, config_digest, resolution, graph._ownership_index,
                    prebuilt_graph=updated_prebuilt or serialize_prebuilt_graph(graph),
                )
        else:
            mat_facts = (
                file_facts.materialize_all()
                if isinstance(file_facts, LazyFileFactsMap)
                else dict(file_facts)
            )
            corrupt = isinstance(file_facts, LazyFileFactsMap) and file_facts._corrupt_detected
            resolution = resolve_references(mat_facts, repo_root)
            graph = build_graph(resolution, mat_facts, repo_root)
            file_facts = (
                LazyFileFactsMap(
                    synced.unchanged_hashes, synced.unchanged_warnings, db_path,
                    preloaded=mat_facts, contract_files=synced.unchanged_contracts,
                    file_flags=synced.unchanged_flags, repo_root=repo_root,
                )
                if use_sqlite and db_path is not None and db_path.is_file()
                else mat_facts
            )
            if corrupt and use_sqlite and cache_write_ok:
                save_sqlite_delta(
                    repo_root,
                    changed_facts={
                        p: (synced.effective_hashes[p], mat_facts[p]) for p in mat_facts
                    },
                    reset_all=True,
                )
            if cache_write_ok:
                save_resolved_snapshot(
                    repo_root, facts_digest, config_digest, resolution, graph._ownership_index,
                    prebuilt_graph=serialize_prebuilt_graph(graph),
                )
    preserve_head_resolved_snapshot(repo_root, synced.effective_hashes, config_digest)
    warnings = _collect_warnings(file_facts) + synced.lkg_warnings + list(graph.warnings)
    _remember_repo_state(
        root_key, (graph, file_facts, synced.effective_hashes, current_config_hashes)
    )
    with _CACHE_LOCK:
        _stat_cache[root_key] = (now_ns, cur_stats)
        _stale_files_cache[root_key] = list(synced.stale_files)
        _disk_entries_cache[root_key] = synced.new_cache_entries
    return graph, warnings, synced.stale_files
