"""Lazy SQLite-backed per-file AST fact and resolved snapshot cache."""

from __future__ import annotations

import json
import sqlite3
import sys
import zlib
from pathlib import Path
from typing import Any

from blastradius.cache import _ensure_cache_dir, contained_cache_path
from blastradius.indexer import FileFacts
from blastradius.lazy_facts import (
    _CORRUPT_EXCS,
    FLAG_CONTRACTS,
    FLAG_DB,
    FLAG_FASTAPI,
    FLAG_NEXTJS,
    FLAG_REEXPORT,
    FLAG_STRUCTURED,
    FLAG_SYS_PATH,
    LazyFileFactsMap as _BaseLazyMap,
    compute_facts_flags,
    decode_facts_blob as _decode_facts_blob,
    encode_facts_row as _encode_facts_row,
    open_sqlite_ro as _open_ro,
)

__all__ = [
    "FLAG_CONTRACTS",
    "FLAG_DB",
    "FLAG_FASTAPI",
    "FLAG_NEXTJS",
    "FLAG_REEXPORT",
    "FLAG_STRUCTURED",
    "FLAG_SYS_PATH",
    "LazyFileFactsMap",
    "_decode_facts_blob",
    "compute_facts_flags",
    "load_sqlite_head_meta",
    "load_sqlite_index",
    "load_sqlite_resolved",
    "save_sqlite_delta",
]

_SQLITE_FILE_NAME = "cache.sqlite"
_SCHEMA_VERSION = "4"


class LazyFileFactsMap(_BaseLazyMap):
    """LazyFileFactsMap honoring ``sqlite_cache._decode_facts_blob`` monkeypatches."""

    def _decode(self, blob: bytes) -> FileFacts:
        return _decode_facts_blob(blob)


def load_sqlite_index(
    repo_root: Path,
) -> tuple[
    dict[str, str], dict[str, list[str]], set[str], dict[str, str], dict[str, int], Path
] | None:
    """Load ``(hashes, warnings_by_file, contract_files, stale_errors, flags, db_path)``."""
    try:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return None
        with _open_ro(db_path) as conn:
            ver_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            if ver_row is None or str(ver_row[0]) != _SCHEMA_VERSION:
                return None
            hashes: dict[str, str] = {}
            warnings: dict[str, list[str]] = {}
            contract_files: set[str] = set()
            stale_errors: dict[str, str] = {}
            flags_map: dict[str, int] = {}
            q = (
                "SELECT posix_path, sha256, warnings_json, flags, stale_error "
                "FROM file_facts"
            )
            for posix_path, sha256, warnings_json, flags_val, stale_error in conn.execute(q):
                p = str(posix_path)
                hashes[p] = str(sha256)
                fl = int(flags_val)
                flags_map[p] = fl
                if fl & FLAG_CONTRACTS:
                    contract_files.add(p)
                if stale_error:
                    stale_errors[p] = str(stale_error)
                w_list = json.loads(str(warnings_json)) if warnings_json else []
                if w_list:
                    warnings[p] = [str(w) for w in w_list]
            return hashes, warnings, contract_files, stale_errors, flags_map, db_path
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        print(f"[blastradius] warning: cannot read sqlite cache: {exc}", file=sys.stderr)
        return None


def load_sqlite_resolved(
    repo_root: Path, slot: str, facts_digest: str, config_digest: str
) -> dict[str, Any] | None:
    """Load and decompress a resolved snapshot slot if digests match."""
    try:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return None
        with _open_ro(db_path) as conn:
            row = conn.execute(
                "SELECT facts_digest, config_digest, payload_zlib "
                "FROM resolved_snapshots WHERE slot = ?",
                (slot,),
            ).fetchone()
            if row is None or str(row[0]) != facts_digest or str(row[1]) != config_digest:
                return None
            data = json.loads(zlib.decompress(bytes(row[2])).decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, sqlite3.Error, *_CORRUPT_EXCS) as exc:
        print(
            f"[blastradius] warning: cannot read sqlite resolved slot {slot}: {exc}",
            file=sys.stderr,
        )
        return None


def load_sqlite_head_meta(repo_root: Path) -> dict[str, Any] | None:
    """Load clean_head metadata from ``cache.sqlite`` if present."""
    try:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return None
        with _open_ro(db_path) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = 'head_meta'").fetchone()
            if row is None:
                return None
            data = json.loads(str(row[0]))
            return data if isinstance(data, dict) else None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS file_facts ("
        "posix_path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, warnings_json TEXT NOT NULL, "
        "flags INTEGER NOT NULL DEFAULT 0, stale_error TEXT NOT NULL DEFAULT '', "
        "facts_zlib BLOB NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS resolved_snapshots ("
        "slot TEXT PRIMARY KEY, facts_digest TEXT NOT NULL, "
        "config_digest TEXT NOT NULL, payload_zlib BLOB NOT NULL)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (_SCHEMA_VERSION,),
    )


def save_sqlite_delta(
    repo_root: Path,
    *,
    changed_facts: dict[str, tuple[str, FileFacts]] | None = None,
    deleted_paths: set[str] | None = None,
    resolved_slot: tuple[str, str, str, bytes] | None = None,
    head_meta: dict[str, Any] | None = None,
    reset_all: bool = False,
) -> bool:
    """Persist changed/deleted file facts and optional resolved snapshot atomically."""
    try:
        db_path = _ensure_cache_dir(repo_root) / _SQLITE_FILE_NAME
    except OSError as exc:
        print(f"[blastradius] warning: cannot prepare sqlite cache: {exc}", file=sys.stderr)
        return False

    def _write_once() -> None:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            _init_schema(conn)
            with conn:
                if reset_all:
                    conn.execute("DELETE FROM file_facts")
                    conn.execute("DELETE FROM resolved_snapshots")
                elif deleted_paths:
                    conn.executemany(
                        "DELETE FROM file_facts WHERE posix_path = ?",
                        [(p,) for p in sorted(deleted_paths)],
                    )
                if changed_facts:
                    rows = [
                        _encode_facts_row(p, sha, f)
                        for p, (sha, f) in sorted(changed_facts.items())
                    ]
                    ins = (
                        "INSERT OR REPLACE INTO file_facts "
                        "(posix_path, sha256, warnings_json, flags, stale_error, facts_zlib) "
                        "VALUES (?, ?, ?, ?, ?, ?)"
                    )
                    conn.executemany(ins, rows)
                if resolved_slot is not None:
                    slot, f_digest, c_digest, payload_zlib = resolved_slot
                    conn.execute(
                        "INSERT OR REPLACE INTO resolved_snapshots "
                        "(slot, facts_digest, config_digest, payload_zlib) VALUES (?, ?, ?, ?)",
                        (slot, f_digest, c_digest, payload_zlib),
                    )
                if head_meta is not None:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('head_meta', ?)",
                        (json.dumps(head_meta, sort_keys=True, separators=(",", ":")),),
                    )
        finally:
            conn.close()

    try:
        _write_once()
        return True
    except sqlite3.DatabaseError:
        try:
            db_path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
            _write_once()
            return True
        except (OSError, sqlite3.Error) as exc:
            print(f"[blastradius] warning: cannot write sqlite cache: {exc}", file=sys.stderr)
            return False
    except OSError as exc:
        print(f"[blastradius] warning: cannot write sqlite cache: {exc}", file=sys.stderr)
        return False
