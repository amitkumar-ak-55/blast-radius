"""Shared repository snapshots for verification and graph queries."""
from __future__ import annotations

import importlib
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from threading import RLock
from typing import Any, cast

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
from blastradius.head_snapshot_cache import (
    load_disk_index_and_hash as _load_disk_index_and_hash,
    preserve_head_resolved_snapshot,
)
from blastradius.indexer import FileFacts
from blastradius.snapshot_sync import (
    stale_error_message as _stale_error_message,
    sync_file_facts,
    try_build_from_prebuilt_or_inc as _try_prebuilt_or_inc,
)
from blastradius.sqlite_cache import (
    LazyFileFactsMap,
    compute_facts_flags,
    load_sqlite_head_meta,
    load_sqlite_index_status,
    save_sqlite_delta,
)
from blastradius.sqlite_errors import sqlite_stat_sig as _sqlite_stat_sig
from blastradius.performance_trace import TRACE

__all__ = [
    "_collect_config_hashes", "_collect_current_file_states", "_collect_current_hashes",
    "_hash_indexable_file", "cached_graph_state", "ensure_graph_state",
    "invalidate_cached_graph_state", "last_cache_behavior",
]

_GRAPH_CACHE_MAX_REPOS = 4
_CACHE_LOCK = RLock()
_graph_cache: dict[
    str, tuple[BlastGraph, Mapping[str, FileFacts], dict[str, str], dict[str, str]]
] = {}
_stat_cache: dict[str, tuple[int, dict[str, tuple[int, int, str]]]] = {}
_db_sig_cache: dict[str, tuple[int, int] | None] = {}
_stale_files_cache: dict[str, list[dict[str, str]]] = {}
_disk_entries_cache: dict[str, dict[str, Any]] = {}


_ALL_CACHES = (_graph_cache, _stat_cache, _db_sig_cache, _stale_files_cache, _disk_entries_cache)

# Cache-behavior record from the most recent ``ensure_graph_state`` call. Populated
# by ``ensure_graph_state`` so the CLI can report genuine cache reuse instead of
# merely testing for the existence of a SQLite file.
_LAST_CACHE_BEHAVIOR: dict[str, Any] = {}


def _record_cache_behavior(mode: str, **extra: Any) -> None:
    """Record the cache mode taken by the most recent graph build."""
    _LAST_CACHE_BEHAVIOR.clear()
    _LAST_CACHE_BEHAVIOR["mode"] = mode
    _LAST_CACHE_BEHAVIOR.update(extra)


def last_cache_behavior() -> dict[str, Any]:
    """Return the cache-behavior record from the most recent ``ensure_graph_state`` call.

    Modes:
    - ``cold_build``: no compatible persistent state; full index built from scratch.
    - ``persistent_restoration``: compatible SQLite state restored, no source changes.
    - ``in_memory_reuse``: graph already held in this process; no source changes.
    - ``incremental_update``: only changed/deleted files were re-indexed.
    - ``incompatible_cache_rebuild``: existing cache schema/version incompatible; rebuilt.
    - ``corruption_recovery``: corrupt cache detected and rebuilt from scratch.
    - ``memory_only_fallback``: persistence unavailable or failed; in-memory index only.
    """
    return dict(_LAST_CACHE_BEHAVIOR)


def _active_stale_files(
    root_key: str,
    mem_facts: Mapping[str, FileFacts],
) -> list[dict[str, str]]:
    """Drop stale entries once disk matches valid LKG facts in memory."""
    stale = [
        s
        for s in _stale_files_cache.get(root_key, [])
        if (f := mem_facts.get(s["file"])) is None or f.parse_status == "parse_error_stale"
    ]
    _stale_files_cache[root_key] = stale
    return list(stale)


def invalidate_cached_graph_state(repo_root: Path) -> None:
    """Drop in-memory cached state for ``repo_root`` so next load reads fresh SQLite."""
    root_key = str(repo_root.resolve())
    with _CACHE_LOCK:
        state = _graph_cache.get(root_key)
        if state is not None and isinstance(state[1], LazyFileFactsMap):
            state[1].close()
        for d in _ALL_CACHES:
            d.pop(root_key, None)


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
            old_state = _graph_cache.get(oldest)
            if old_state is not None and isinstance(old_state[1], LazyFileFactsMap):
                old_state[1].close()
            for d in _ALL_CACHES:
                d.pop(oldest, None)


def cached_graph_state(
    repo_root: Path,
) -> tuple[BlastGraph, Mapping[str, FileFacts], dict[str, str], dict[str, str]] | None:
    """Return the in-memory snapshot for repo_root, if this process has one."""
    with _CACHE_LOCK:
        return _graph_cache.get(str(repo_root.resolve()))


_LAZY_EXPORTS: dict[str, str] = {
    "resolve_references": "blastradius.resolver",
    "resolve_incremental": "blastradius.incremental_resolver",
    "index_repo": "blastradius.indexer",
    "serialize_prebuilt_graph": "blastradius.graph_snapshot",
}


def _resolve_fn() -> Callable[..., Any]:
    existing = globals().get("resolve_references")
    if existing is not None:
        return cast(Callable[..., Any], existing)
    return cast(Callable[..., Any], __getattr__("resolve_references"))


def __getattr__(name: str) -> Any:
    if (mod_name := _LAZY_EXPORTS.get(name)) is not None:
        return getattr(importlib.import_module(mod_name), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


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
        from blastradius.indexer import index_repo

        fresh_facts = index_repo(repo_root)
        graph = build_graph(_resolve_fn()(fresh_facts, repo_root), fresh_facts, repo_root)
        _record_cache_behavior(
            "memory_only_fallback", persisted=False, files=len(fresh_facts)
        )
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
    disk_stale: dict[str, str] = {}
    disk_flags: dict[str, int] = {}
    disk_entries: dict[str, Any] = {}

    sqlite_locked = False
    mem_usable = root_key in _graph_cache
    if mem_usable and use_sqlite:
        cached_db = contained_cache_path(repo_root, "cache.sqlite")
        cached_facts = _graph_cache[root_key][1]
        if _sqlite_stat_sig(cached_db) != _db_sig_cache.get(root_key) or (
            isinstance(cached_facts, LazyFileFactsMap) and cached_facts._gen_stale
        ):
            invalidate_cached_graph_state(repo_root)
            mem_usable = False

    if mem_usable:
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
            preserve_head_resolved_snapshot(
                repo_root, mem_hashes, config_digest, config_hashes=current_config_hashes,
            )
            with _CACHE_LOCK:
                _stat_cache[root_key] = (now_ns, cur_stats)
                _db_sig_cache[root_key] = _sqlite_stat_sig(
                    contained_cache_path(repo_root, "cache.sqlite")
                )
                stale = _active_stale_files(root_key, mem_facts)
            _record_cache_behavior(
                "in_memory_reuse",
                persisted=True,
                changed_files=0,
                deleted_files=0,
                prior_files=len(mem_hashes),
                current_files=len(current_hashes),
            )
            return mem_graph, _collect_warnings(mem_facts) + list(mem_graph.warnings), stale
        if not changed and not deleted:
            mem_fd = _digest_pairs(mem_hashes.items())
            head_meta = load_sqlite_head_meta(repo_root)
            head_loaded = load_resolved_snapshot(
                repo_root, mem_fd, config_digest,
                baseline=True, return_prebuilt=True, skip_edges=True,
            )
            if isinstance(head_loaded, tuple) and len(head_loaded) == 3:
                res, own, pb = head_loaded
                graph = build_graph(
                    res, mem_facts, repo_root=repo_root, ownership_index=own, prebuilt_graph=pb
                )
            else:
                mat_facts = (
                    mem_facts.materialize_all()
                    if isinstance(mem_facts, LazyFileFactsMap) else dict(mem_facts)
                )
                resolution = _resolve_fn()(mat_facts, repo_root)
                graph = build_graph(resolution, mat_facts, repo_root=repo_root)
                # A valid clean HEAD is the durable baseline for configuration
                # mutations.  The rebuilt dirty graph is operation-local; persisting
                # it here would retain a second full graph whose only difference is
                # the configuration digest and would prevent fast clean restoration.
                if head_meta is None:
                    save_resolved_snapshot(
                        repo_root, mem_fd, config_digest, resolution, graph._ownership_index,
                        prebuilt_graph=__getattr__("serialize_prebuilt_graph")(graph),
                    )
            _remember_repo_state(
                root_key, (graph, mem_facts, dict(mem_hashes), current_config_hashes)
            )
            with _CACHE_LOCK:
                _stat_cache[root_key] = (now_ns, cur_stats)
                db_p = contained_cache_path(repo_root, "cache.sqlite")
                _db_sig_cache[root_key] = _sqlite_stat_sig(db_p)
                stale = _active_stale_files(root_key, mem_facts)
            _record_cache_behavior(
                "incremental_update",
                persisted=True,
                trigger="config_change",
                changed_files=0,
                deleted_files=0,
                prior_files=len(mem_hashes),
                current_files=len(current_hashes),
            )
            return graph, _collect_warnings(mem_facts) + list(graph.warnings), stale
        base_facts: Mapping[str, FileFacts] = mem_facts
        prior_hashes = dict(mem_hashes)
        if isinstance(mem_facts, LazyFileFactsMap):
            disk_flags = dict(mem_facts._file_flags)
            db_path = mem_facts._db_path
        else:
            disk_flags = {p: compute_facts_flags(p, f) for p, f in mem_facts.items()}
    else:
        (
            sqlite_locked, prior_hashes, disk_stale, disk_flags, db_path,
            base_facts, current_hashes, path_map, cur_stats,
            current_config_hashes, config_digest,
        ) = _load_disk_index_and_hash(
            repo_root, use_sqlite=use_sqlite, raw_sources=raw_sources,
            collect_states_fn=_collect_current_file_states,
            collect_cfg_fn=_collect_config_hashes,
            load_idx_fn=load_sqlite_index_status, digest_fn=_digest_pairs,
        )
        changed, deleted = get_stale_files(prior_hashes, current_hashes)

    synced = sync_file_facts(
        repo_root, current_hashes, prior_hashes, changed, base_facts,
        disk_stale, disk_entries, path_map, raw_sources,
        use_sqlite=use_sqlite, pack=pack,
    )
    if isinstance(base_facts, LazyFileFactsMap):
        base_facts.close()

    facts_digest = _digest_pairs(synced.effective_hashes.items())
    cache_write_ok = not sqlite_locked
    if sqlite_locked:
        synced.lkg_warnings.append("cache database is locked; running with in-memory index")
    elif changed or deleted:
        if use_sqlite:
            cache_write_ok = save_sqlite_delta(
                repo_root, changed_facts=synced.changed_to_save, deleted_paths=deleted,
                reset_all=(not prior_hashes), facts_digest=facts_digest,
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
        if use_sqlite and not sqlite_locked and db_path is not None and db_path.is_file()
        else synced.preloaded_facts
    )

    cached_entry = _graph_cache.get(root_key)
    built_graph, forced_corrupt = (
        (None, False) if sqlite_locked or not use_sqlite else _try_prebuilt_or_inc(
            repo_root=repo_root, file_facts=file_facts, prior_hashes=prior_hashes,
            effective_hashes=synced.effective_hashes, facts_digest=facts_digest,
            config_digest=config_digest, changed=changed, deleted=deleted,
            disk_flags=disk_flags, prior_resolution=prior_resolution,
            prior_ownership=prior_ownership, prior_prebuilt=prior_prebuilt,
            prior_config_matches=prior_config_matches, cache_write_ok=cache_write_ok,
            build_graph_fn=build_graph, load_resolved_fn=load_resolved_snapshot,
            save_resolved_fn=save_resolved_snapshot, digest_fn=_digest_pairs,
            resolve_inc_fn=__getattr__("resolve_incremental"),
            serialize_fn=__getattr__("serialize_prebuilt_graph"),
            cached_graph=cached_entry[0] if cached_entry is not None else None,
            save_delta_fn=save_sqlite_delta,
            current_config_hashes=current_config_hashes,
        )
    )
    full_rebuild = built_graph is None
    corrupt = forced_corrupt
    if built_graph is not None:
        graph = built_graph
    else:
        mat_facts = (
            file_facts.materialize_all() if isinstance(file_facts, LazyFileFactsMap)
            else dict(file_facts)
        )
        corrupt = corrupt or (
            isinstance(file_facts, LazyFileFactsMap) and file_facts._corrupt_detected
        )
        with TRACE.stage("full_resolution_fallback"):
            resolution = _resolve_fn()(mat_facts, repo_root, source_overrides=raw_sources or None)
        raw_sources.clear()
        with TRACE.stage("full_graph_rebuild"):
            graph = build_graph(resolution, mat_facts, repo_root)
        if corrupt and use_sqlite and cache_write_ok and not sqlite_locked:
            re_facts = {p: (synced.effective_hashes[p], mat_facts[p]) for p in mat_facts}
            save_sqlite_delta(
                repo_root, changed_facts=re_facts, reset_all=True, facts_digest=facts_digest
            )
        if use_sqlite and cache_write_ok and not sqlite_locked and db_path and db_path.is_file():
            all_w = {p: list(f.warnings) for p, f in mat_facts.items() if f.warnings}
            file_facts = LazyFileFactsMap(
                synced.effective_hashes, all_w, db_path, preloaded=None,
                contract_files=synced.unchanged_contracts,
                file_flags=synced.unchanged_flags, repo_root=repo_root,
            )
        else:
            file_facts = mat_facts
        if cache_write_ok and not sqlite_locked:
            head_meta = load_sqlite_head_meta(repo_root) if (changed or deleted) else None
            # A dirty resolved graph is derivable from persisted file facts and
            # the clean HEAD baseline.  Avoid retaining a second full main/edge
            # payload while the worktree is dirty; the in-memory graph remains
            # available to the current caller and a new process reconstructs it
            # from the exact HEAD snapshot plus the changed facts.
            if head_meta is None:
                save_resolved_snapshot(
                    repo_root, facts_digest, config_digest, resolution, graph._ownership_index,
                    prebuilt_graph=__getattr__("serialize_prebuilt_graph")(graph),
                )
    if cache_write_ok and not sqlite_locked:
        preserve_head_resolved_snapshot(
            repo_root, synced.effective_hashes, config_digest,
            config_hashes=current_config_hashes, facts_digest=facts_digest,
        )
    warnings = _collect_warnings(file_facts) + synced.lkg_warnings + list(graph.warnings)
    _remember_repo_state(
        root_key, (graph, file_facts, synced.effective_hashes, current_config_hashes)
    )
    if sqlite_locked:
        _cache_mode = "memory_only_fallback"
    elif corrupt:
        _cache_mode = "corruption_recovery"
    elif not prior_hashes:
        _cache_mode = "cold_build"
    elif changed or deleted:
        _cache_mode = "incremental_update"
    else:
        _cache_mode = "persistent_restoration"
    _record_cache_behavior(
        _cache_mode,
        persisted=cache_write_ok and not sqlite_locked,
        sqlite_used=use_sqlite,
        changed_files=len(changed),
        deleted_files=len(deleted),
        prior_files=len(prior_hashes),
        current_files=len(synced.effective_hashes),
        full_rebuild=full_rebuild,
    )
    with _CACHE_LOCK:
        _stat_cache[root_key] = (now_ns, cur_stats)
        _db_sig_cache[root_key] = _sqlite_stat_sig(contained_cache_path(repo_root, "cache.sqlite"))
        _stale_files_cache[root_key] = list(synced.stale_files)
        _disk_entries_cache[root_key] = synced.new_cache_entries
    return graph, warnings, synced.stale_files
