"""Shared repository snapshots for verification and graph queries."""
import hashlib
import os
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from threading import RLock
from typing import Any

from blastradius.cache import (
    _CACHE_FILE_NAME,
    build_cache_entry,
    compute_file_hash,
    contained_cache_path,
    deserialize_file_facts,
    get_stale_files,
    load_cache,
    load_resolved_snapshot,
    save_cache,
    save_resolved_snapshot,
)
from blastradius.config_io import read_contained_config_bytes
from blastradius.graph import BlastGraph, build_graph
from blastradius.indexer import MAX_FILE_BYTES, SKIP_DIRS, FileFacts, index_repo, iter_source_files
from blastradius.indexer import _is_link_or_junction, parse_file, posix_rel
from blastradius.resolver import iter_ts_config_files, resolve_references
from blastradius.service_ownership import _find_app_configs

# In-memory cache keyed by resolved repo_root string.
# Value: (graph, file facts, source hashes, tsconfig/jsconfig hashes).
_GRAPH_CACHE_MAX_REPOS = 4
_CACHE_LOCK = RLock()
_graph_cache: dict[
    str, tuple[BlastGraph, dict[str, FileFacts], dict[str, str], dict[str, str]]
] = {}
_stat_cache: dict[str, tuple[int, dict[str, tuple[int, int, str]]]] = {}
_stale_files_cache: dict[str, list[dict[str, str]]] = {}
_disk_entries_cache: dict[str, dict[str, Any]] = {}
_RACY_STAT_WINDOW_NS = 1_000_000_000


def _remember_repo_state(
    root_key: str,
    state: tuple[BlastGraph, dict[str, FileFacts], dict[str, str], dict[str, str]],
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
) -> tuple[BlastGraph, dict[str, FileFacts], dict[str, str], dict[str, str]] | None:
    """Return the in-memory snapshot for repo_root, if this process has one."""
    with _CACHE_LOCK:
        return _graph_cache.get(str(repo_root.resolve()))



def _hash_indexable_file(fpath: Path) -> str:
    """Hash a file without reading oversized files; track their size instead."""
    size = fpath.stat().st_size
    if size > MAX_FILE_BYTES:
        return f"oversized:{size}"
    return compute_file_hash(fpath)


def _collect_current_file_states(
    repo_root: Path,
    *,
    prior_stats: dict[str, tuple[int, int, str]] | None = None,
    racy_cutoff_ns: int = 0,
    bytes_out: dict[str, bytes] | None = None,
) -> tuple[dict[str, str], dict[str, Path], dict[str, tuple[int, int, str]]]:
    """Collect exact content hashes and paths for every indexable source file."""
    hashes: dict[str, str] = {}
    paths: dict[str, Path] = {}
    stats: dict[str, tuple[int, int, str]] = {}
    repo_root_resolved = repo_root.resolve()
    for fpath in iter_source_files(repo_root):
        rel = posix_rel(fpath, repo_root)
        try:
            resolved_path = fpath.resolve()
            if not resolved_path.is_relative_to(repo_root_resolved):
                print(
                    f"[blastradius] warning: skipping file outside repo_root: {rel}",
                    file=sys.stderr,
                )
                continue
            st = resolved_path.stat()
            mtime_ns = int(st.st_mtime_ns)
            size = int(st.st_size)
            if size > MAX_FILE_BYTES:
                file_hash = f"oversized:{size}"
            else:
                raw = resolved_path.read_bytes()
                file_hash = hashlib.sha256(raw).hexdigest()
                if bytes_out is not None:
                    bytes_out[rel] = raw
            hashes[rel] = file_hash
            paths[rel] = fpath
            stats[rel] = (mtime_ns, size, file_hash)
        except OSError as exc:
            print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
    return hashes, paths, stats


def _collect_current_hashes(repo_root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return ({posix_rel: sha256}, {posix_rel: Path}) for all indexable source files."""
    hashes, paths, _ = _collect_current_file_states(repo_root)
    return hashes, paths


def _digest_pairs(pairs: Iterable[tuple[str, str]]) -> str:
    """Return deterministic SHA-256 over sorted ``(key, value)`` string pairs."""
    h = hashlib.sha256()
    for key, val in sorted(pairs):
        h.update(key.encode("utf-8"))
        h.update(b"\x00")
        h.update(val.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _collect_config_hashes(repo_root: Path) -> dict[str, str]:
    """Return deterministic SHA-256 hashes for repo-contained TS/JS config files
    plus the ownership / root / TS config files that drive resolution.

    Editing only one of these files (without touching source) must invalidate
    and rebuild the graph, so they all participate in the freshness fingerprint.
    """
    hashes: dict[str, str] = {}
    repo_root = repo_root.resolve()
    seen: set[str] = set()

    def _hash_file(p: Path) -> None:
        data, reason = read_contained_config_bytes(repo_root, p)
        if reason is not None or data is None:
            return
        try:
            rel = p.relative_to(repo_root).as_posix()
        except ValueError:
            return
        if rel in seen:
            return
        seen.add(rel)
        hashes[rel] = hashlib.sha256(data).hexdigest()

    for cfg_path in iter_ts_config_files(repo_root):
        _hash_file(cfg_path)

    for app_cfg in _find_app_configs(repo_root):
        _hash_file(app_cfg)

    # pyproject.toml drives pytest pythonpath (Python execution roots).
    _hash_file(repo_root / "pyproject.toml")
    # Dockerfile launch roots corroborate service ownership.
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS
                             and not _is_link_or_junction(Path(dirpath) / d))
        for filename in sorted(filenames):
            if filename == "Dockerfile" or filename.startswith("Dockerfile."):
                _hash_file(Path(dirpath) / filename)

    # vite.config.* / next.config.* at repo root (also catches root configs directly).
    for pattern in ("vite.config.", "next.config."):
        for p in sorted(p for p in repo_root.iterdir() if p.is_file()):
            if p.name.startswith(pattern):
                _hash_file(p)

    return hashes


def _stale_error_message(facts: FileFacts, posix_path: str) -> str:
    """Return a concise diagnostic message for a parse_error_stale FileFacts."""
    return facts.parse_error or (
        facts.warnings[0] if facts.warnings else f"syntax error in {posix_path}"
    )


def _prior_valid_facts(
    posix_path: str,
    base_facts: dict[str, FileFacts],
    disk_entries: dict[str, Any],
    prior_hashes: dict[str, str],
) -> tuple[FileFacts | None, str | None]:
    """Return prior valid LKG FileFacts and hash for posix_path if available."""
    prior_hash = prior_hashes.get(posix_path)
    if posix_path in base_facts:
        pf = base_facts[posix_path]
        if pf.parse_status == "ok" and prior_hash:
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


def ensure_graph_state(
    repo_root: Path, *, persist_cache: bool = True, writer: Callable[..., bool] = save_cache,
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
    current_config_hashes = _collect_config_hashes(repo_root)
    config_digest = _digest_pairs(current_config_hashes.items())
    raw_sources: dict[str, bytes] = {}

    if root_key in _graph_cache:
        with _CACHE_LOCK:
            mem_graph, mem_facts, mem_hashes, mem_config_hashes = _graph_cache[root_key]
            mem_check_ns, mem_stats = _stat_cache.get(root_key, (0, {}))
        current_hashes, path_map, cur_stats = _collect_current_file_states(
            repo_root,
            prior_stats=mem_stats,
            racy_cutoff_ns=mem_check_ns - _RACY_STAT_WINDOW_NS,
            bytes_out=raw_sources,
        )
        changed, deleted = get_stale_files(mem_hashes, current_hashes)
        config_changed = mem_config_hashes != current_config_hashes
        if not changed and not deleted and not config_changed:
            with _CACHE_LOCK:
                _stat_cache[root_key] = (now_ns, cur_stats)
                stale = list(_stale_files_cache.get(root_key, []))
            return (
                mem_graph,
                _collect_warnings(mem_facts) + list(mem_graph.warnings),
                stale,
            )
        if not changed and not deleted:
            # Config-only change: facts are unchanged, so only re-resolve and rebuild.
            resolution = resolve_references(mem_facts, repo_root)
            graph = build_graph(resolution, mem_facts, repo_root=repo_root)
            facts_digest = _digest_pairs(mem_hashes.items())
            save_resolved_snapshot(
                repo_root, facts_digest, config_digest, resolution, graph._ownership_index
            )
            _remember_repo_state(
                root_key,
                (graph, mem_facts, dict(mem_hashes), current_config_hashes),
            )
            with _CACHE_LOCK:
                _stat_cache[root_key] = (now_ns, cur_stats)
                stale = list(_stale_files_cache.get(root_key, []))
            warnings = _collect_warnings(mem_facts) + list(graph.warnings)
            return graph, warnings, stale
        base_facts = dict(mem_facts)
        prior_hashes = dict(mem_hashes)
        with _CACHE_LOCK:
            disk_entries = _disk_entries_cache.get(root_key, {})
    else:
        disk_entries = load_cache(repo_root)
        cache_path = contained_cache_path(repo_root, _CACHE_FILE_NAME)
        try:
            cache_mtime_ns = int(cache_path.stat().st_mtime_ns) if cache_path.is_file() else 0
        except OSError:
            cache_mtime_ns = 0
        disk_stats = {
            p: (int(entry["mtime_ns"]), int(entry["size"]), str(entry["hash"]))
            for p, entry in disk_entries.items()
            if isinstance(entry, dict)
            and isinstance(entry.get("hash"), str)
            and isinstance(entry.get("mtime_ns"), int)
            and isinstance(entry.get("size"), int)
        }
        current_hashes, path_map, cur_stats = _collect_current_file_states(
            repo_root,
            prior_stats=disk_stats,
            racy_cutoff_ns=cache_mtime_ns - _RACY_STAT_WINDOW_NS,
            bytes_out=raw_sources,
        )
        prior_hashes = {
            p: entry["hash"]
            for p, entry in disk_entries.items()
            if isinstance(entry, dict) and isinstance(entry.get("hash"), str)
        }
        changed, deleted = get_stale_files(prior_hashes, current_hashes)
        base_facts = {}

    file_facts: dict[str, FileFacts] = {}
    effective_hashes: dict[str, str] = {}
    new_cache_entries: dict[str, Any] = {}
    stale_files: list[dict[str, str]] = []
    lkg_warnings: list[str] = []

    def _attach_stat(entry: dict[str, Any], posix_path: str, file_hash: str) -> dict[str, Any]:
        if (st_info := cur_stats.get(posix_path)) is not None and st_info[2] == file_hash:
            entry["mtime_ns"] = st_info[0]
            entry["size"] = st_info[1]
        return entry

    for posix_path, file_hash in current_hashes.items():
        if posix_path in changed:
            continue
        if posix_path in base_facts:
            facts = base_facts[posix_path]
            file_facts[posix_path] = facts
            eff_hash = prior_hashes.get(posix_path, file_hash)
            effective_hashes[posix_path] = eff_hash
            if facts.parse_status == "parse_error_stale":
                stale_files.append(
                    {"error": _stale_error_message(facts, posix_path), "file": posix_path}
                )
            cached_entry = disk_entries.get(posix_path)
            if cached_entry is None:
                cached_entry = _attach_stat(pack(eff_hash, facts), posix_path, eff_hash)
            new_cache_entries[posix_path] = cached_entry
            continue
        entry = disk_entries.get(posix_path)
        if isinstance(entry, dict) and "facts" in entry:
            try:
                facts = deserialize_file_facts(entry["facts"])
                file_facts[posix_path] = facts
                eff_hash = prior_hashes.get(posix_path, file_hash)
                effective_hashes[posix_path] = eff_hash
                if facts.parse_status == "parse_error_stale":
                    stale_files.append(
                        {"error": _stale_error_message(facts, posix_path), "file": posix_path}
                    )
                new_cache_entries[posix_path] = entry
                continue
            except (KeyError, TypeError, ValueError) as exc:
                print(
                    f"[blastradius] warning: invalid cached facts for {posix_path}, "
                    f"re-indexing: {exc}",
                    file=sys.stderr,
                )
        changed.add(posix_path)

    if changed:
        print(f"[blastradius] indexing {len(changed)} file(s)...", file=sys.stderr)
        for posix_path in sorted(changed):
            fpath = path_map.get(posix_path)
            if fpath is None:
                continue
            facts = parse_file(fpath, repo_root, raw_bytes=raw_sources.get(posix_path))
            if facts.parse_status == "parse_error_stale":
                prior_facts, prior_hash = _prior_valid_facts(
                    posix_path, base_facts, disk_entries, prior_hashes
                )
                err_msg = _stale_error_message(facts, posix_path)
                if prior_facts is not None and prior_hash is not None:
                    file_facts[posix_path] = prior_facts
                    effective_hashes[posix_path] = prior_hash
                    new_cache_entries[posix_path] = pack(prior_hash, prior_facts)
                    stale_files.append({"error": err_msg, "file": posix_path})
                    lkg_warnings.append(
                        f"LKG cache preserved for {posix_path} due to parse error: {err_msg}"
                    )
                    continue
                stale_files.append({"error": err_msg, "file": posix_path})
            file_facts[posix_path] = facts
            cur_hash = current_hashes[posix_path]
            effective_hashes[posix_path] = cur_hash
            new_cache_entries[posix_path] = _attach_stat(
                pack(cur_hash, facts), posix_path, cur_hash
            )

    stale_files.sort(key=lambda s: s["file"])
    cache_write_ok = True
    if changed or deleted:
        cache_write_ok = writer(repo_root, new_cache_entries)
        if not cache_write_ok:
            lkg_warnings.append("cache write failed; running with in-memory index")

    facts_digest = _digest_pairs(effective_hashes.items())
    loaded = load_resolved_snapshot(repo_root, facts_digest, config_digest)
    if loaded is not None:
        resolution, ownership = loaded
        graph = build_graph(resolution, file_facts, repo_root, ownership_index=ownership)
    else:
        resolution = resolve_references(file_facts, repo_root)
        graph = build_graph(resolution, file_facts, repo_root)
        if cache_write_ok:
            save_resolved_snapshot(
                repo_root, facts_digest, config_digest, resolution, graph._ownership_index
            )
    warnings = _collect_warnings(file_facts) + lkg_warnings + list(graph.warnings)
    _remember_repo_state(
        root_key,
        (graph, file_facts, effective_hashes, current_config_hashes),
    )
    with _CACHE_LOCK:
        _stat_cache[root_key] = (now_ns, cur_stats)
        _stale_files_cache[root_key] = list(stale_files)
        _disk_entries_cache[root_key] = new_cache_entries
    return graph, warnings, stale_files


def _collect_warnings(file_facts: dict[str, FileFacts]) -> list[str]:
    """Collect all file-level indexing warnings deterministically."""
    warnings: list[str] = []
    for posix_path in sorted(file_facts):
        warnings.extend(file_facts[posix_path].warnings)
    return warnings


