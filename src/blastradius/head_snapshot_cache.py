"""Clean HEAD resolution slot for fast, sound dirty contract checks."""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from blastradius.cache import contained_cache_path, load_resolved_snapshot
from blastradius.fingerprints import digest_pairs
from blastradius.sqlite_cache import (
    _SQLITE_FILE_NAME,
    load_sqlite_head_meta,
    save_sqlite_delta,
)

if TYPE_CHECKING:
    from blastradius.resolver import ResolutionResult
    from blastradius.service_ownership import OwnershipIndex

_HEAD_META = "resolved.head.json"


def _head_commit(repo_root: Path, git: str) -> str | None:
    proc = subprocess.run(
        [git, "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True, check=False, timeout=10,
    )
    return proc.stdout.decode("ascii").strip() if proc.returncode == 0 else None


def preserve_head_resolved_snapshot(
    repo_root: Path, hashes: dict[str, str], config_digest: str
) -> bool:
    """Keep a separate resolution in SQLite ``clean_head`` only when worktree matches HEAD."""
    git = shutil.which("git")
    if git is None:
        return False
    try:
        commit = _head_commit(repo_root, git)
        if commit is None:
            return False
        prior = load_sqlite_head_meta(repo_root)
        if (
            prior is not None
            and prior.get("commit") == commit
            and prior.get("config_digest") == config_digest
            and prior.get("hashes") == hashes
        ):
            return True
        status = subprocess.run(
            [git, "-C", str(repo_root), "status", "--porcelain", "--untracked-files=all"],
            capture_output=True, check=False, timeout=10,
        )
        if status.returncode != 0 or status.stdout.strip(b"\r\n "):
            return False
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return False
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT facts_digest, config_digest "
                "FROM snapshot_slots WHERE slot = 'latest'"
            ).fetchone()
            erow = conn.execute(
                "SELECT facts_digest, config_digest "
                "FROM snapshot_slots WHERE slot = 'latest_edges'"
            ).fetchone()
            gerow = conn.execute(
                "SELECT facts_digest, config_digest "
                "FROM snapshot_slots WHERE slot = 'latest_graph_edges'"
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return False
        metadata = {"commit": commit, "config_digest": config_digest, "hashes": hashes}
        ok = save_sqlite_delta(
            repo_root,
            resolved_slot=("clean_head", str(row[0]), str(row[1]), b""),
            head_meta=metadata,
        )
        if ok and erow is not None:
            save_sqlite_delta(
                repo_root,
                resolved_slot=("clean_head_edges", str(erow[0]), str(erow[1]), b""),
            )
        if ok and gerow is not None:
            save_sqlite_delta(
                repo_root,
                resolved_slot=("clean_head_graph_edges", str(gerow[0]), str(gerow[1]), b""),
            )
        return ok
    except (OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        logging.warning("cannot preserve HEAD snapshot: %s", exc)
        return False


def load_head_resolved_snapshot(
    repo_root: Path, current_hashes: dict[str, str], changed: set[str],
    config_digest: str,
) -> tuple[ResolutionResult, OwnershipIndex] | None:
    """Load HEAD resolution when commit, config and untouched file hashes match."""
    git = shutil.which("git")
    if git is None:
        return None
    try:
        meta = load_sqlite_head_meta(repo_root)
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
            repo_root, digest_pairs(base_hashes.items()), config_digest, baseline=True
        )
        return loaded if isinstance(loaded, tuple) and len(loaded) == 2 else None
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None
