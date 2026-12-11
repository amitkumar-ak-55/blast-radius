"""Shared repository snapshots for verification and graph queries."""
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from blastradius.cache import (
    build_cache_entry, compute_file_hash, contained_cache_path, deserialize_file_facts,
    get_stale_files, load_cache, save_cache,
)
from blastradius.config_io import read_contained_config_bytes
from blastradius.graph import BlastGraph, build_graph
from blastradius.indexer import MAX_FILE_BYTES, SKIP_DIRS, FileFacts, index_repo, iter_source_files
from blastradius.indexer import parse_file, posix_rel
from blastradius.resolver import iter_ts_config_files, resolve_references

# In-memory cache keyed by resolved repo_root string.
# Value: (graph, file facts, source hashes, tsconfig/jsconfig hashes).
_graph_cache: dict[
    str, tuple[BlastGraph, dict[str, FileFacts], dict[str, str], dict[str, str]]
] = {}
_stale_files_cache: dict[str, list[dict[str, str]]] = {}
_disk_entries_cache: dict[str, dict[str, Any]] = {}


def _hash_indexable_file(fpath: Path) -> str:
    """Hash a file without reading oversized files; track their size instead."""
    size = fpath.stat().st_size
    if size > MAX_FILE_BYTES:
        return f"oversized:{size}"
    return compute_file_hash(fpath)


def _collect_current_hashes(repo_root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return ({posix_rel: sha256}, {posix_rel: Path}) for all indexable source files."""
    hashes: dict[str, str] = {}
    paths: dict[str, Path] = {}
    for fpath in iter_source_files(repo_root):
        rel = posix_rel(fpath, repo_root)
        try:
            hashes[rel] = _hash_indexable_file(fpath)
            paths[rel] = fpath
        except OSError as exc:
            print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
    return hashes, paths


def _collect_config_hashes(repo_root: Path) -> dict[str, str]:
    """Return deterministic SHA-256 hashes for repo-contained TS/JS config files
    plus the ownership / root / TS config files that drive resolution.

    Editing only one of these files (without touching source) must invalidate
    and rebuild the graph, so they all participate in the freshness fingerprint.
    """
    hashes: dict[str, str] = {}
    repo_root = repo_root.resolve()

    def _hash_file(p: Path) -> None:
        data, reason = read_contained_config_bytes(repo_root, p)
        if reason is not None or data is None:
            return
        try:
            rel = p.relative_to(repo_root).as_posix()
        except ValueError:
            return
        try:
            hashes[rel] = _hash_indexable_file(p)
        except OSError as exc:
            print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)

    for cfg_path in iter_ts_config_files(repo_root):
        _hash_file(cfg_path)

    # pyproject.toml drives pytest pythonpath (Python execution roots).
    _hash_file(repo_root / "pyproject.toml")
    # Dockerfile launch roots corroborate service ownership.
    _hash_file(repo_root / "Dockerfile")
    for sub in sorted(p for p in repo_root.iterdir() if p.is_dir() and p.name not in SKIP_DIRS):
        _hash_file(sub / "Dockerfile")

    # vite.config.* / next.config.* at repo root (copies inside the source tree
    # are hashed via current_hashes; these catch repo-root and app-root copies).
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

    current_hashes, path_map = _collect_current_hashes(repo_root)
    current_config_hashes = _collect_config_hashes(repo_root)

    if root_key in _graph_cache:
        mem_graph, mem_facts, mem_hashes, mem_config_hashes = _graph_cache[root_key]
        changed, deleted = get_stale_files(mem_hashes, current_hashes)
        config_changed = mem_config_hashes != current_config_hashes
        if not changed and not deleted and not config_changed:
            return (
                mem_graph,
                _collect_warnings(mem_facts) + list(mem_graph.warnings),
                list(_stale_files_cache.get(root_key, [])),
            )
        if not changed and not deleted:
            # Config-only change: facts are unchanged, so only re-resolve and rebuild.
            resolution = resolve_references(mem_facts, repo_root)
            graph = build_graph(resolution, mem_facts, repo_root=repo_root)
            _graph_cache[root_key] = (
                graph,
                mem_facts,
                dict(mem_hashes),
                current_config_hashes,
            )
            warnings = _collect_warnings(mem_facts) + list(graph.warnings)
            return graph, warnings, list(_stale_files_cache.get(root_key, []))
        base_facts = dict(mem_facts)
        prior_hashes = dict(mem_hashes)
        disk_entries = _disk_entries_cache.get(root_key, {})
    else:
        disk_entries = load_cache(repo_root)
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

    for posix_path, file_hash in current_hashes.items():
        if posix_path in changed:
            continue
        if posix_path in base_facts:
            facts = base_facts[posix_path]
            file_facts[posix_path] = facts
            effective_hashes[posix_path] = prior_hashes.get(posix_path, file_hash)
            if facts.parse_status == "parse_error_stale":
                stale_files.append(
                    {"error": _stale_error_message(facts, posix_path), "file": posix_path}
                )
            cached_entry = disk_entries.get(posix_path)
            if cached_entry is None:
                cached_entry = pack(effective_hashes[posix_path], facts)
            new_cache_entries[posix_path] = cached_entry
            continue
        entry = disk_entries.get(posix_path)
        if isinstance(entry, dict) and "facts" in entry:
            try:
                facts = deserialize_file_facts(entry["facts"])
                file_facts[posix_path] = facts
                effective_hashes[posix_path] = prior_hashes.get(posix_path, file_hash)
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
            facts = parse_file(fpath, repo_root)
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
            effective_hashes[posix_path] = current_hashes[posix_path]
            new_cache_entries[posix_path] = pack(
                current_hashes[posix_path], facts
            )

    stale_files.sort(key=lambda s: s["file"])
    if (changed or deleted) and not writer(repo_root, new_cache_entries):
        lkg_warnings.append("cache write failed; running with in-memory index")

    resolution = resolve_references(file_facts, repo_root)
    graph = build_graph(resolution, file_facts, repo_root)
    warnings = _collect_warnings(file_facts) + lkg_warnings + list(graph.warnings)
    _graph_cache[root_key] = (
        graph,
        file_facts,
        effective_hashes,
        current_config_hashes,
    )
    _stale_files_cache[root_key] = list(stale_files)
    _disk_entries_cache[root_key] = new_cache_entries
    return graph, warnings, stale_files


def _collect_warnings(file_facts: dict[str, FileFacts]) -> list[str]:
    """Collect all file-level indexing warnings deterministically."""
    warnings: list[str] = []
    for posix_path in sorted(file_facts):
        warnings.extend(file_facts[posix_path].warnings)
    return warnings


