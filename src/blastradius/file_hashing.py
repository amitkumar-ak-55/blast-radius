"""Parallel SHA-256 content and config hashing for repository snapshots."""

from __future__ import annotations

import hashlib
import os
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blastradius.cache import compute_file_hash
from blastradius.config_io import read_contained_config_bytes
from blastradius.indexer import (
    MAX_FILE_BYTES,
    SKIP_DIRS,
    _is_link_or_junction,
    iter_source_files,
    posix_rel,
)
from blastradius.resolver import iter_ts_config_files
from blastradius.service_ownership import _find_app_configs


def hash_indexable_file(fpath: Path) -> str:
    """Hash a file without reading oversized files; track their size instead."""
    size = fpath.stat().st_size
    if size > MAX_FILE_BYTES:
        return f"oversized:{size}"
    return compute_file_hash(fpath)


def _hash_one_file(
    fpath: Path, repo_root: Path, repo_root_resolved: Path
) -> tuple[str, Path, int, int, str, bytes | None] | None:
    rel = posix_rel(fpath, repo_root)
    try:
        checked_path = fpath
        if _is_link_or_junction(fpath):
            checked_path = fpath.resolve()
            if not checked_path.is_relative_to(repo_root_resolved):
                print(
                    f"[blastradius] warning: skipping file outside repo_root: {rel}",
                    file=sys.stderr,
                )
                return None
        st = checked_path.stat()
        mtime_ns = int(st.st_mtime_ns)
        size = int(st.st_size)
        if size > MAX_FILE_BYTES:
            return (rel, fpath, mtime_ns, size, f"oversized:{size}", None)
        raw = checked_path.read_bytes()
        return (rel, fpath, mtime_ns, size, hashlib.sha256(raw).hexdigest(), raw)
    except OSError as exc:
        print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
        return None


def collect_current_file_states(
    repo_root: Path,
    *,
    bytes_out: dict[str, bytes] | None = None,
    known_hashes: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, Path], dict[str, tuple[int, int, str]]]:
    """Collect exact SHA-256 content hashes and paths in parallel."""
    hashes: dict[str, str] = {}
    paths: dict[str, Path] = {}
    stats: dict[str, tuple[int, int, str]] = {}
    repo_root_resolved = repo_root.resolve()
    source_files = iter_source_files(repo_root)
    if len(source_files) >= 64:
        workers = min(16, max(4, (os.cpu_count() or 4) * 2))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(
                pool.map(
                    lambda fp: _hash_one_file(fp, repo_root, repo_root_resolved),
                    source_files,
                    chunksize=32,
                )
            )
    else:
        results = [_hash_one_file(fp, repo_root, repo_root_resolved) for fp in source_files]

    for item in results:
        if item is None:
            continue
        rel, fpath, mtime_ns, size, file_hash, raw = item
        hashes[rel] = file_hash
        paths[rel] = fpath
        stats[rel] = (mtime_ns, size, file_hash)
        if (
            bytes_out is not None
            and raw is not None
            and (known_hashes is None or known_hashes.get(rel) != file_hash)
        ):
            bytes_out[rel] = raw
    return hashes, paths, stats


def collect_current_hashes(repo_root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return ({posix_rel: sha256}, {posix_rel: Path}) for all indexable source files."""
    hashes, paths, _ = collect_current_file_states(repo_root)
    return hashes, paths


def collect_config_hashes(repo_root: Path) -> dict[str, str]:
    """Return deterministic SHA-256 hashes for repo-contained config files."""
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
    _hash_file(repo_root / "pyproject.toml")
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not _is_link_or_junction(Path(dirpath) / d)
        )
        for filename in sorted(filenames):
            if filename == "Dockerfile" or filename.startswith("Dockerfile."):
                _hash_file(Path(dirpath) / filename)
    for pattern in ("vite.config.", "next.config."):
        for p in sorted(p for p in repo_root.iterdir() if p.is_file()):
            if p.name.startswith(pattern):
                _hash_file(p)
    return hashes
