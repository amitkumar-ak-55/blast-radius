"""Typed SQLite cache corruption, lock-classification, retry, and schema helpers."""

from __future__ import annotations

import json
import lzma
import random
import sqlite3
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

_T = TypeVar("_T")

_SCHEMA_VERSION = "11"
_PAYLOAD_FORMAT_VERSION = "11"
_KNOWN_LEGACY_FILES = (
    "facts.bin",
    "resolved.bin",
    "resolved.head.json",
    "index.json",
    "cache.json",
)


class CacheCorruptionError(ValueError):
    """Raised when a persisted cache or edge blob is corrupt or incomplete."""


CORRUPT_DECODE_EXCS: tuple[type[Exception], ...] = (
    CacheCorruptionError,
    zlib.error,
    lzma.LZMAError,
    UnicodeDecodeError,
    json.JSONDecodeError,
    ValueError,
    KeyError,
    TypeError,
    IndexError,
    AttributeError,
)


def is_lock_error(exc: BaseException) -> bool:
    """Return True when ``exc`` is SQLite lock/busy contention, never corruption."""
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def is_confirmed_corruption(exc: Exception) -> bool:
    """Return True only when ``exc`` proves on-disk cache corruption."""
    if is_lock_error(exc):
        return False
    if isinstance(exc, CORRUPT_DECODE_EXCS):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return any(tok in msg for tok in ("malformed", "not a database", "corrupt"))
    return isinstance(exc, sqlite3.DatabaseError)


def run_sqlite_read_with_retry(fn: Callable[[], _T]) -> _T:
    """Run a short SQLite read operation with bounded jittered retries on lock contention."""
    for attempt, delay in enumerate((0.015, 0.045, 0.1, 0.0)):
        try:
            return fn()
        except sqlite3.Error as exc:
            if is_lock_error(exc) and attempt < 3:
                time.sleep(delay + random.uniform(0.0, 0.015))
                continue
            raise
    raise AssertionError("unreachable")


def sqlite_stat_sig(db_path: Path) -> tuple[int, int] | None:
    """Return ``(mtime_ns, size)`` for ``db_path`` (and non-empty WAL if present)."""
    try:
        st = db_path.stat()
        wal = Path(f"{db_path}-wal")
        wst = wal.stat() if wal.is_file() else None
        has_wal = wst is not None and wst.st_size > 0
        return (
            st.st_mtime_ns ^ (wst.st_mtime_ns if has_wal and wst is not None else 0),
            st.st_size + (wst.st_size if has_wal and wst is not None else 0),
        )
    except OSError:
        return None


def cleanup_known_legacy_files(cache_dir: Path) -> None:
    """Remove only explicitly known legacy BlastRadius cache files."""
    for name in _KNOWN_LEGACY_FILES:
        candidate = cache_dir / name
        if candidate.is_file():
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass


def check_schema_versions(conn: sqlite3.Connection) -> bool:
    """Return True if SQLite schema and payload versions match current version."""
    rows = dict(
        conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('schema_version', 'payload_format_version')"
        ).fetchall()
    )
    return (
        str(rows.get("schema_version", "")) == _SCHEMA_VERSION
        and str(rows.get("payload_format_version", "")) == _PAYLOAD_FORMAT_VERSION
    )


def init_sqlite_schema(conn: sqlite3.Connection, *, journal_mode: str = "WAL") -> bool:
    """Ensure current schema exists inside caller's active transaction."""
    existing_tbl = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='file_facts'"
    ).fetchone()
    if existing_tbl is None:
        meta_tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        if meta_tbl is None:
            try:
                conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
            except sqlite3.OperationalError:
                pass
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    was_incompatible = False
    if existing_tbl is not None:
        try:
            incompat = not check_schema_versions(conn)
        except sqlite3.Error as exc:
            if is_lock_error(exc) or is_confirmed_corruption(exc):
                raise
            incompat = "no such table" in str(exc).lower()
        if incompat:
            was_incompatible = True
            for tbl in (
                "file_facts",
                "resolved_snapshots",
                "snapshot_slots",
                "snapshot_blobs",
                "clean_edge_shards",
                "target_index",
            ):
                conn.execute(f"DROP TABLE IF EXISTS {tbl}")
            conn.execute("DELETE FROM meta")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS file_facts ("
        "posix_path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, warnings_json TEXT NOT NULL, "
        "flags INTEGER NOT NULL DEFAULT 0, stale_error TEXT NOT NULL DEFAULT '', "
        "facts_zlib BLOB NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS snapshot_blobs ("
        "blob_key TEXT PRIMARY KEY, payload_zlib BLOB NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS snapshot_slots ("
        "slot TEXT PRIMARY KEY, facts_digest TEXT NOT NULL, "
        "config_digest TEXT NOT NULL, blob_key TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS clean_edge_shards ("
        "bucket INTEGER PRIMARY KEY, facts_digest TEXT NOT NULL, "
        "config_digest TEXT NOT NULL, payload_zlib BLOB NOT NULL)"
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
        (_SCHEMA_VERSION,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('payload_format_version', ?)",
        (_PAYLOAD_FORMAT_VERSION,),
    )
    conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('snapshot_gen', '0')")
    return was_incompatible


def configure_new_sqlite(conn: sqlite3.Connection) -> None:
    """Set compact storage defaults before the first SQLite page is allocated."""
    if conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
        conn.execute("PRAGMA page_size = 65536")
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")


def try_set_journal_mode(conn: sqlite3.Connection, mode: str) -> None:
    """Switch SQLite journal_mode only when needed, ignoring lock contention."""
    try:
        cur = conn.execute("PRAGMA journal_mode").fetchone()
        if cur and str(cur[0]).upper() == mode.upper():
            return
        conn.execute(f"PRAGMA journal_mode={mode}")
    except sqlite3.OperationalError:
        pass


def encode_head_meta(meta: dict[str, object]) -> bytes:
    """Compress clean HEAD metadata compactly for SQLite storage."""
    raw = json.dumps(meta, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=6)


def decode_head_meta(raw: object) -> dict[str, object] | None:
    """Decode compressed or legacy JSON ``head_meta`` value safely."""
    try:
        if isinstance(raw, (bytes, bytearray, memoryview)):
            blob = bytes(raw)
            text = (
                lzma.decompress(blob).decode("utf-8")
                if blob.startswith(b"\xfd7zXZ\x00")
                else zlib.decompress(blob).decode("utf-8")
            )
        else:
            text = str(raw)
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except CORRUPT_DECODE_EXCS:
        return None
