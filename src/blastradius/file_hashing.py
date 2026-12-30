"""Parallel SHA-256 content and config hashing for repository snapshots."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from blastradius.cache import compute_file_hash
from blastradius.config_io import read_contained_config_bytes
from blastradius.indexer import (
    MAX_FILE_BYTES,
    SKIP_DIRS,
    SUPPORTED_EXTENSIONS,
    _is_link_or_junction,
    iter_source_files,
    posix_rel,
    should_skip_dir,
)
from blastradius.resolver import iter_ts_config_files
from blastradius.service_ownership import _find_app_configs

_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def hash_indexable_file(fpath: Path) -> str:
    """Hash a file without reading oversized files; track their size instead."""
    size = fpath.stat().st_size
    if size > MAX_FILE_BYTES:
        return f"oversized:{size}"
    return compute_file_hash(fpath)


def _is_reparse_or_link(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR)


def _hash_one_file(
    fpath: Path, repo_root: Path, repo_root_resolved: Path
) -> tuple[str, Path, int, int, str, bytes | None] | None:
    rel = posix_rel(fpath, repo_root)
    try:
        st = os.lstat(fpath)
        checked_path = fpath
        if _is_reparse_or_link(st):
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
        with open(checked_path, "rb") as fh:
            raw = fh.read()
        return (rel, fpath, mtime_ns, size, hashlib.sha256(raw).hexdigest(), raw)
    except OSError as exc:
        print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
        return None


def _iter_git_paths_fast(
    repo_root: Path,
    repo_root_resolved: Path,
    config_paths_out: list[Path] | None = None,
) -> list[tuple[str, Path]] | None:
    """List repo-contained source files via git ls-files without redundant per-file lstat."""
    git = shutil.which("git")
    if git is None or not (repo_root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            [
                git, "-C", str(repo_root),
                "ls-files", "-z", "--cached", "--others", "--exclude-standard",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True, check=False, timeout=10,
        )
        if proc.returncode != 0:
            return None
    except (OSError, subprocess.SubprocessError):
        return None

    dir_cache: dict[str, bool] = {"": True}

    def _parent_ok(parts: list[str]) -> bool:
        cur = ""
        for seg in parts[:-1]:
            nxt = f"{cur}/{seg}" if cur else seg
            cached = dir_cache.get(nxt)
            if cached is None:
                p = repo_root / nxt
                try:
                    st = os.lstat(p)
                    if _is_reparse_or_link(st):
                        cached = p.resolve().is_relative_to(repo_root_resolved)
                    else:
                        cached = stat.S_ISDIR(st.st_mode)
                except OSError:
                    cached = False
                dir_cache[nxt] = cached
            if not cached:
                return False
            cur = nxt
        return True

    out: list[tuple[str, Path]] = []
    parent_ok_cache: dict[str, bool] = {"": True}
    for raw in proc.stdout.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        if config_paths_out is not None and _is_config_rel(rel):
            config_paths_out.append(repo_root / rel)
        if not rel.lower().endswith(SUPPORTED_EXTENSIONS):
            continue
        parts = rel.split("/")
        if any(seg in ("", ".", "..") for seg in parts):
            continue
        parent_rel = rel.rsplit("/", 1)[0] if "/" in rel else ""
        pok = parent_ok_cache.get(parent_rel)
        if pok is None:
            pok = (
                not any(should_skip_dir(seg) for seg in parts[:-1])
                and _parent_ok(parts)
            )
            parent_ok_cache[parent_rel] = pok
        if not pok:
            continue
        out.append((rel, repo_root / rel))
    out.sort(key=lambda item: item[0])
    return out


_FILE_DIGEST = getattr(hashlib, "file_digest", None)


def _hash_one_rel(
    rel: str,
    fpath: Path,
    repo_root_resolved: Path,
    *,
    want_bytes: bool = False,
    known_hash: str | None = None,
) -> tuple[str, Path, int, int, str, bytes | None] | None:
    try:
        st = os.lstat(fpath)
        checked_path = fpath
        if _is_reparse_or_link(st):
            checked_path = fpath.resolve()
            if not checked_path.is_relative_to(repo_root_resolved):
                print(
                    f"[blastradius] warning: skipping file outside repo_root: {rel}",
                    file=sys.stderr,
                )
                return None
            st = checked_path.stat()
        if not stat.S_ISREG(st.st_mode):
            return None
        mtime_ns = int(st.st_mtime_ns)
        size = int(st.st_size)
        if size > MAX_FILE_BYTES:
            return (rel, fpath, mtime_ns, size, f"oversized:{size}", None)
        with open(checked_path, "rb") as fh:
            # Small files cost less to read once than allocating file_digest's
            # streaming buffer per path and reopening the read on a hash miss.
            if size >= 262144 and _FILE_DIGEST is not None and (
                not want_bytes or known_hash is not None
            ):
                digest = _FILE_DIGEST(fh, "sha256").hexdigest()
                if not want_bytes or digest == known_hash:
                    return (rel, fpath, mtime_ns, size, digest, None)
                fh.seek(0)
            raw = fh.read()
        digest = hashlib.sha256(raw).hexdigest()
        kept = raw if (want_bytes and digest != known_hash) else None
        return (rel, fpath, mtime_ns, size, digest, kept)
    except OSError as exc:
        print(f"[blastradius] warning: cannot hash {rel}: {exc}", file=sys.stderr)
        return None


def _try_git_status_rel_paths(
    repo_root: Path,
    repo_root_resolved: Path,
    known_hashes: Mapping[str, str],
    dirty_targets: set[str],
) -> (
    tuple[dict[str, str], dict[str, Path], dict[str, tuple[int, int, str]], list[tuple[str, Path]]]
    | None
):
    """Fast-path file states using verified git status targets without full 8k-file hashing."""
    if len(known_hashes) <= 200:
        return None
    if any(t == ".gitignore" or t.endswith("/.gitignore") for t in dirty_targets):
        return None
    hashes = dict(known_hashes)
    paths: dict[str, Path] = {rel: repo_root / rel for rel in known_hashes}
    stats: dict[str, tuple[int, int, str]] = {}
    to_hash: list[tuple[str, Path]] = []
    for rel in sorted(dirty_targets):
        if not rel or any(seg in ("", ".", "..") for seg in rel.split("/")):
            continue
        if any(should_skip_dir(seg) for seg in rel.split("/")[:-1]):
            continue
        fp = repo_root / rel
        if not fp.exists() and not _is_reparse_or_link_path(fp):
            hashes.pop(rel, None)
            paths.pop(rel, None)
            continue
        if not rel.lower().endswith(SUPPORTED_EXTENSIONS):
            continue
        hashes.pop(rel, None)
        paths.pop(rel, None)
        to_hash.append((rel, fp))
    return hashes, paths, stats, to_hash


def _is_reparse_or_link_path(fpath: Path) -> bool:
    try:
        return _is_reparse_or_link(os.lstat(fpath))
    except OSError:
        return False


def collect_current_file_states(
    repo_root: Path,
    *,
    bytes_out: dict[str, bytes] | None = None,
    known_hashes: Mapping[str, str] | None = None,
    config_paths_out: list[Path] | None = None,
    prelisted_rel_paths: list[tuple[str, Path]] | None = None,
    dirty_targets: set[str] | None = None,
) -> tuple[dict[str, str], dict[str, Path], dict[str, tuple[int, int, str]]]:
    """Collect exact SHA-256 content hashes and paths in parallel."""
    hashes: dict[str, str] = {}
    paths: dict[str, Path] = {}
    stats: dict[str, tuple[int, int, str]] = {}
    repo_root_resolved = repo_root.resolve()
    if (
        dirty_targets is not None
        and known_hashes is not None
        and prelisted_rel_paths is None
    ):
        fast = _try_git_status_rel_paths(
            repo_root, repo_root_resolved, known_hashes, dirty_targets
        )
        if fast is not None:
            hashes, paths, stats, rel_paths = fast
            if not rel_paths:
                return hashes, paths, stats
        else:
            rel_paths = _iter_git_paths_fast(repo_root, repo_root_resolved, config_paths_out) or [
                (posix_rel(fp, repo_root), fp) for fp in iter_source_files(repo_root)
            ]
    else:
        maybe_rel_paths = (
            prelisted_rel_paths
            if prelisted_rel_paths is not None
            else _iter_git_paths_fast(repo_root, repo_root_resolved, config_paths_out)
        )
        rel_paths = (
            maybe_rel_paths
            if maybe_rel_paths is not None
            else [(posix_rel(fp, repo_root), fp) for fp in iter_source_files(repo_root)]
        )
    want_bytes = bytes_out is not None
    def _hash_chunk(
        chunk: list[tuple[str, Path]],
    ) -> list[tuple[str, Path, int, int, str, bytes | None] | None]:
        return [
            _hash_one_rel(
                rel, fp, repo_root_resolved, want_bytes=want_bytes,
                known_hash=known_hashes.get(rel) if known_hashes is not None else None,
            )
            for rel, fp in chunk
        ]

    if len(rel_paths) >= 64:
        workers = min(12, max(8, (os.cpu_count() or 4) * 2))
        chunks = [rel_paths[i::workers] for i in range(workers) if rel_paths[i::workers]]
        with ThreadPoolExecutor(max_workers=len(chunks)) as pool:
            results = [item for sub in pool.map(_hash_chunk, chunks) for item in sub]
    else:
        results = _hash_chunk(rel_paths)

    for item in results:
        if item is None:
            continue
        rel, fpath, mtime_ns, size, file_hash, raw = item
        hashes[rel] = file_hash
        paths[rel] = fpath
        stats[rel] = (mtime_ns, size, file_hash)
        if bytes_out is not None and raw is not None:
            bytes_out[rel] = raw
    return hashes, paths, stats


def collect_current_hashes(repo_root: Path) -> tuple[dict[str, str], dict[str, Path]]:
    """Return ({posix_rel: sha256}, {posix_rel: Path}) for all indexable source files."""
    hashes, paths, _ = collect_current_file_states(repo_root)
    return hashes, paths


def _is_config_rel(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if name in ("package.json", "pyproject.toml", "Dockerfile"):
        return True
    if name.startswith("Dockerfile."):
        return True
    if name.startswith(("tsconfig", "jsconfig")) and name.endswith(".json"):
        return True
    if name.startswith(("vite.config.", "next.config.")):
        return True
    return False


def _git_listed_config_files(repo_root: Path) -> list[Path] | None:
    git = shutil.which("git")
    if git is None or not (repo_root / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            [
                git, "-C", str(repo_root),
                "ls-files", "-z", "--cached", "--others", "--exclude-standard",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=10,
        )
        if proc.returncode != 0:
            return None
        out: list[Path] = []
        for raw in proc.stdout.split(b"\x00"):
            if not raw:
                continue
            rel = raw.decode("utf-8", errors="surrogateescape")
            if _is_config_rel(rel):
                out.append(repo_root / rel)
        return sorted(out)
    except (OSError, subprocess.SubprocessError):
        return None


def collect_config_hashes(
    repo_root: Path,
    *,
    prelisted_configs: list[Path] | None = None,
) -> dict[str, str]:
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

    if prelisted_configs is not None:
        for cfg_path in sorted(prelisted_configs):
            _hash_file(cfg_path)
        return hashes

    git_configs = _git_listed_config_files(repo_root)
    if git_configs is not None:
        for cfg_path in git_configs:
            _hash_file(cfg_path)
        return hashes

    for cfg_path in iter_ts_config_files(repo_root):
        _hash_file(cfg_path)
    for app_cfg in _find_app_configs(repo_root):
        _hash_file(app_cfg)
    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not _is_link_or_junction(Path(dirpath) / d)
        )
        for filename in sorted(filenames):
            if filename in ("Dockerfile", "pyproject.toml") or filename.startswith("Dockerfile."):
                _hash_file(Path(dirpath) / filename)
    for pattern in ("vite.config.", "next.config."):
        for p in sorted(p for p in repo_root.iterdir() if p.is_file()):
            if p.name.startswith(pattern):
                _hash_file(p)
    return hashes
