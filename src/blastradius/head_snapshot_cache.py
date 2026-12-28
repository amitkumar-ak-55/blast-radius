"""Clean HEAD resolution slot for fast, sound dirty contract checks."""

from __future__ import annotations

import contextlib
import json
import logging
import shutil
import sqlite3
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from blastradius.cache import contained_cache_path, load_resolved_snapshot
from blastradius.fingerprints import digest_pairs
from blastradius.sqlite_cache import (
    _SQLITE_FILE_NAME,
    load_sqlite_head_meta,
    save_sqlite_delta,
)
from blastradius.sqlite_errors import CacheCorruptionError

if TYPE_CHECKING:
    from blastradius.indexer import FileFacts
    from blastradius.resolver import ResolutionResult
    from blastradius.service_ownership import OwnershipIndex

_HEAD_META = "resolved.head.json"


def _head_commit(repo_root: Path, git: str) -> str | None:
    proc = subprocess.run(
        [git, "-C", str(repo_root), "rev-parse", "HEAD"],
        stdin=subprocess.DEVNULL,
        capture_output=True, check=False, timeout=10,
    )
    return proc.stdout.decode("ascii").strip() if proc.returncode == 0 else None


def preserve_head_resolved_snapshot(
    repo_root: Path,
    hashes: dict[str, str],
    config_digest: str,
    *,
    config_hashes: dict[str, str] | None = None,
    facts_digest: str | None = None,
) -> bool:
    """Keep a separate resolution in SQLite ``clean_head`` only when worktree matches HEAD."""
    from blastradius.python_root_evidence import _discover_dockerfile_roots

    git = shutil.which("git")
    if git is None:
        return False
    try:
        commit = _head_commit(repo_root, git)
        if commit is None:
            return False
        prior = load_sqlite_head_meta(repo_root)
        f_digest = facts_digest if facts_digest is not None else digest_pairs(hashes.items())
        if (
            prior is not None
            and prior.get("commit") == commit
            and prior.get("config_digest") == config_digest
            and (
                prior.get("facts_digest") == f_digest
                if "facts_digest" in prior
                else prior.get("hashes") == hashes
            )
            and (config_hashes is None or isinstance(prior.get("config_hashes"), dict))
        ):
            db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
            if db_path.is_file():
                try:
                    with contextlib.closing(sqlite3.connect(str(db_path), timeout=2.0)) as conn:
                        row = conn.execute(
                            "SELECT facts_digest, config_digest FROM snapshot_slots "
                            "WHERE slot = 'latest'"
                        ).fetchone()
                    if (
                        row is None
                        or str(row[0]) != f_digest
                        or str(row[1]) != config_digest
                    ):
                        save_sqlite_delta(
                            repo_root,
                            copy_slots_from=[
                                ("latest", "clean_head"),
                                ("latest_edges", "clean_head_edges"),
                            ],
                        )
                except (sqlite3.Error, OSError):
                    pass
            return True
        status = subprocess.run(
        [
            git, "-C", str(repo_root), "status",
            "--porcelain", "--untracked-files=all",
        ],
            stdin=subprocess.DEVNULL,
            capture_output=True, check=False, timeout=10,
        )
        if status.returncode != 0 or status.stdout.strip(b"\r\n "):
            return False
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return False
        metadata: dict[str, Any] = {
            "commit": commit,
            "config_digest": config_digest,
            "facts_digest": f_digest,
            "hashes": hashes,
            "docker_workdirs": list(_discover_dockerfile_roots(repo_root)[1]),
        }
        if config_hashes is not None:
            metadata["config_hashes"] = config_hashes
        return save_sqlite_delta(
            repo_root,
            # New HEAD: seed the baseline from the freshly persisted working tree.
            copy_slots_from=[("clean_head", "latest"), ("clean_head_edges", "latest_edges")],
            head_meta=metadata,
            expected_facts_digest=f_digest,
        )
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        logging.warning("cannot preserve HEAD snapshot: %s", exc)
        return False


def load_head_resolved_snapshot(
    repo_root: Path, current_hashes: dict[str, str], changed: set[str],
    config_digest: str, *, allow_sidecars: bool = True,
) -> tuple[ResolutionResult, OwnershipIndex] | None:
    """Load HEAD resolution when commit, config and untouched file hashes match."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        meta = load_sqlite_head_meta(repo_root, allow_sidecars=allow_sidecars)
        if meta is None:
            meta_path = contained_cache_path(repo_root, _HEAD_META)
            if not meta_path.is_file():
                return None
            meta = json.loads(meta_path.read_text("utf-8"))
        if meta["commit"] != _head_commit(repo_root, git):
            return None
        if meta["config_digest"] != config_digest:
            return None
        base_hashes = meta["hashes"]
        for path in set(base_hashes) | set(current_hashes):
            if path not in changed and base_hashes.get(path) != current_hashes.get(path):
                return None
        loaded = load_resolved_snapshot(
            repo_root, digest_pairs(base_hashes.items()), config_digest,
            baseline=True, allow_sidecars=allow_sidecars,
        )
        return loaded if isinstance(loaded, tuple) and len(loaded) == 2 else None
    except (
        OSError, ValueError, KeyError, TypeError, IndexError,
        subprocess.SubprocessError, CacheCorruptionError,
    ):
        return None


def load_disk_index_and_hash(
    repo_root: Path,
    *,
    use_sqlite: bool,
    raw_sources: dict[str, bytes],
    collect_states_fn: Any,
    collect_cfg_fn: Any,
    load_idx_fn: Any,
    digest_fn: Any,
) -> tuple[
    bool, dict[str, str], dict[str, str], dict[str, int], Path | None,
    Mapping[str, FileFacts], dict[str, str], dict[str, Path],
    dict[str, tuple[int, int, str]], dict[str, str], str,
]:
    """Overlap SQLite index metadata read with ``git ls-files`` discovery, then hash."""
    from concurrent.futures import ThreadPoolExecutor

    from blastradius.file_hashing import _iter_git_paths_fast, collect_current_file_states
    from blastradius.sqlite_cache import LazyFileFactsMap

    prelisted_cfg: list[Path] = []
    prelisted_rels: list[tuple[str, Path]] | None = None
    if use_sqlite and collect_states_fn is collect_current_file_states:
        resolved_root = repo_root.resolve()
        with ThreadPoolExecutor(max_workers=2) as pool:
            sq_fut = pool.submit(load_idx_fn, repo_root)
            rel_fut = pool.submit(_iter_git_paths_fast, repo_root, resolved_root, prelisted_cfg)
            sq_idx, sqlite_locked = sq_fut.result()
            prelisted_rels = rel_fut.result()
    else:
        sq_idx, sqlite_locked = load_idx_fn(repo_root) if use_sqlite else (None, False)
    if sq_idx is not None:
        prior_hashes, disk_warnings, disk_contracts, disk_stale, disk_flags, db_path = sq_idx
        base_facts: Mapping[str, FileFacts] = LazyFileFactsMap(
            prior_hashes, disk_warnings, db_path,
            contract_files=disk_contracts, file_flags=disk_flags, repo_root=repo_root,
        )
    else:
        prior_hashes, disk_stale, disk_flags, db_path = {}, {}, {}, None
        base_facts = {}
    if prelisted_rels is not None:
        current_hashes, path_map, cur_stats = collect_states_fn(
            repo_root, bytes_out=raw_sources, known_hashes=prior_hashes,
            prelisted_rel_paths=prelisted_rels,
        )
    else:
        current_hashes, path_map, cur_stats = collect_states_fn(
            repo_root, bytes_out=raw_sources, known_hashes=prior_hashes,
            config_paths_out=prelisted_cfg,
        )
    cfg_hashes = collect_cfg_fn(repo_root, prelisted_configs=prelisted_cfg or None)
    return (
        bool(sqlite_locked), prior_hashes, disk_stale, disk_flags, db_path,
        base_facts, current_hashes, path_map, cur_stats, cfg_hashes,
        str(digest_fn(cfg_hashes.items())),
    )
