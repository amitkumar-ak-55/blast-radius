"""Lazy SQLite-backed per-file AST fact and resolved snapshot cache."""

from __future__ import annotations

import hashlib
import json
import lzma
import random
import sqlite3
import sys
import time
import zlib
from pathlib import Path
from typing import Any

from blastradius.cache import _ensure_cache_dir, contained_cache_path
from blastradius.indexer import FileFacts
from blastradius.lazy_facts import (
    _CORRUPT_EXCS,
    FLAG_CONTRACTS,
    FLAG_DB,
    FLAG_ENV,
    FLAG_FASTAPI,
    FLAG_NEXTJS,
    FLAG_REEXPORT,
    FLAG_STRUCTURED,
    FLAG_SYS_PATH,
    FLAG_TS_HTTP,
    LazyFileFactsMap as _BaseLazyMap,
    can_open_sqlite_without_sidecars,
    compute_facts_flags,
    decode_facts_blob as _decode_facts_blob,
    encode_facts_row as _encode_facts_row,
    open_sqlite_ro as _open_ro,
)
from blastradius.sqlite_errors import (
    CacheCorruptionError,
    check_schema_versions as _check_versions,
    configure_new_sqlite as _configure_new_sqlite,
    decode_head_meta as _decode_head_meta,
    is_confirmed_corruption,
    is_lock_error,
    run_sqlite_read_with_retry as _retry_ro,
    try_set_journal_mode as _try_journal_mode,
)
from blastradius.sqlite_txn import execute_sqlite_delta_tx as _run_delta_tx
__all__ = [
    "CacheCorruptionError", "FLAG_CONTRACTS", "FLAG_DB", "FLAG_ENV", "FLAG_FASTAPI",
    "FLAG_NEXTJS", "FLAG_REEXPORT", "FLAG_STRUCTURED", "FLAG_SYS_PATH", "FLAG_TS_HTTP",
    "LazyFileFactsMap", "_decode_facts_blob", "check_sqlite_slot_exists",
    "compute_facts_flags", "load_sqlite_edge_shards", "load_sqlite_head_meta",
    "load_sqlite_index", "load_sqlite_index_status", "load_sqlite_resolved",
    "save_sqlite_delta",
]

_SQLITE_FILE_NAME = "cache.sqlite"
_SqlIdx = tuple[
    dict[str, str], dict[str, list[str]], set[str], dict[str, str], dict[str, int], Path
]


def _reclaim_incremental_freelist(conn: sqlite3.Connection, pages: int) -> None:
    """Consume SQLite's incremental-vacuum cursor so every requested page is reclaimed."""
    if pages <= 0:
        return
    for _row in conn.execute(f"PRAGMA incremental_vacuum({int(pages)})"):
        pass


class LazyFileFactsMap(_BaseLazyMap):
    """LazyFileFactsMap honoring ``sqlite_cache._decode_facts_blob`` monkeypatches."""

    def _decode(self, blob: bytes) -> FileFacts:
        return _decode_facts_blob(blob)


def load_sqlite_index_status(
    repo_root: Path, *, allow_sidecars: bool = True
) -> tuple[_SqlIdx | None, bool]:
    """Load index metadata plus ``was_locked`` flag so callers never wipe locked DBs."""
    def _read() -> _SqlIdx | None:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return None
        if not allow_sidecars and not can_open_sqlite_without_sidecars(db_path):
            return None
        with _open_ro(db_path, allow_sidecars=allow_sidecars) as conn:
            if not _check_versions(conn):
                return None
            hashes: dict[str, str] = {}
            warnings: dict[str, list[str]] = {}
            contracts: set[str] = set()
            stale: dict[str, str] = {}
            flags_map: dict[str, int] = {}
            q = "SELECT posix_path, sha256, warnings_json, flags, stale_error FROM file_facts"
            for posix_path, sha256, warnings_json, flags_val, stale_error in conn.execute(q):
                p = str(posix_path)
                hashes[p] = str(sha256)
                fl = int(flags_val)
                flags_map[p] = fl
                if fl & FLAG_CONTRACTS:
                    contracts.add(p)
                if stale_error:
                    stale[p] = str(stale_error)
                if warnings_json and warnings_json != "[]":
                    if w_list := json.loads(str(warnings_json)):
                        warnings[p] = [str(w) for w in w_list]
            return hashes, warnings, contracts, stale, flags_map, db_path

    try:
        return _retry_ro(_read), False
    except sqlite3.Error as exc:
        print(f"[blastradius] warning: cannot read sqlite cache: {exc}", file=sys.stderr)
        return None, is_lock_error(exc)
    except (OSError, ValueError, TypeError, IndexError) as exc:
        print(f"[blastradius] warning: cannot read sqlite cache: {exc}", file=sys.stderr)
        return None, False


def load_sqlite_index(repo_root: Path, *, allow_sidecars: bool = True) -> _SqlIdx | None:
    """Load ``(hashes, warnings_by_file, contract_files, stale_errors, flags, db_path)``."""
    return load_sqlite_index_status(repo_root, allow_sidecars=allow_sidecars)[0]


def load_sqlite_resolved(
    repo_root: Path, slot: str, facts_digest: str, config_digest: str,
    *, allow_sidecars: bool = True, raise_on_corrupt: bool = False,
    verify_embedded_edge_slot: tuple[str, str, str] | None = None,
) -> dict[str, Any] | None:
    """Load and decompress a resolved snapshot slot if digests and versions match."""
    def _read() -> dict[str, Any] | None:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            if raise_on_corrupt:
                raise CacheCorruptionError(f"missing sqlite cache for slot {slot}")
            return None
        if not allow_sidecars and not can_open_sqlite_without_sidecars(db_path):
            return None
        with _open_ro(db_path, allow_sidecars=allow_sidecars) as conn:
            if not _check_versions(conn):
                if raise_on_corrupt:
                    raise CacheCorruptionError(f"incompatible sqlite schema for slot {slot}")
                return None
            row = conn.execute(
                "SELECT s.facts_digest, s.config_digest, b.payload_zlib "
                "FROM snapshot_slots s JOIN snapshot_blobs b ON s.blob_key = b.blob_key "
                "WHERE s.slot = ?", (slot,),
            ).fetchone()
            if row is None or str(row[0]) != facts_digest or str(row[1]) != config_digest:
                if raise_on_corrupt:
                    raise CacheCorruptionError(f"missing or mismatched sqlite slot {slot}")
                return None
            raw_blob = bytes(row[2])
            dec = lzma.decompress(raw_blob) if raw_blob.startswith(b"\xfd7zXZ\x00") else (
                zlib.decompress(raw_blob)
            )
            del raw_blob
            data = json.loads(dec.decode("utf-8"))
            del dec
            if not isinstance(data, dict):
                if raise_on_corrupt:
                    raise CacheCorruptionError(f"non-dict sqlite slot {slot}")
                return None
            if verify_embedded_edge_slot is not None and data.get("edges_sha256"):
                eslot, efd, ecd = verify_embedded_edge_slot
                esha = str(data["edges_sha256"])
                er = conn.execute(
                    "SELECT s.facts_digest, s.config_digest, b.payload_zlib "
                    "FROM snapshot_slots s JOIN snapshot_blobs b ON s.blob_key = b.blob_key "
                    "WHERE s.slot = ?", (eslot,),
                ).fetchone()
                if er is None or str(er[0]) != efd or str(er[1]) != ecd or (
                    hashlib.sha256(bytes(er[2])).hexdigest() != esha
                ):
                    raise CacheCorruptionError(f"missing or corrupt sqlite edge slot {eslot}")
            return data

    try:
        return _retry_ro(_read)
    except CacheCorruptionError:
        raise
    except (OSError, sqlite3.Error, *_CORRUPT_EXCS) as exc:
        if raise_on_corrupt and is_confirmed_corruption(exc):
            raise CacheCorruptionError(f"corrupt sqlite resolved slot {slot}: {exc}") from exc
        if raise_on_corrupt and is_lock_error(exc):
            raise CacheCorruptionError(f"locked sqlite resolved slot {slot}: {exc}") from exc
        print(f"[blastradius] warning: cannot read sqlite slot {slot}: {exc}", file=sys.stderr)
        return None


def load_sqlite_head_meta(
    repo_root: Path, *, allow_sidecars: bool = True
) -> dict[str, Any] | None:
    """Load clean_head metadata from ``cache.sqlite`` if present."""
    def _read() -> dict[str, Any] | None:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return None
        if not allow_sidecars and not can_open_sqlite_without_sidecars(db_path):
            return None
        with _open_ro(db_path, allow_sidecars=allow_sidecars) as conn:
            if not _check_versions(conn):
                return None
            row = conn.execute("SELECT value FROM meta WHERE key = 'head_meta'").fetchone()
            return _decode_head_meta(row[0]) if row is not None else None

    try:
        return _retry_ro(_read)
    except (OSError, sqlite3.Error, ValueError, TypeError, IndexError):
        return None


def load_sqlite_edge_shards(
    repo_root: Path,
    facts_digest: str,
    config_digest: str,
    buckets: set[int],
    *,
    allow_sidecars: bool = True,
) -> list[list[Any]] | None:
    """Load sharded scoped edge tuples for the requested source-file buckets."""
    if not buckets:
        return []

    def _read() -> list[list[Any]] | None:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return None
        if not allow_sidecars and not can_open_sqlite_without_sidecars(db_path):
            return None
        ordered_buckets = sorted(buckets)
        ph = ",".join("?" for _ in ordered_buckets)
        with _open_ro(db_path, allow_sidecars=allow_sidecars) as conn:
            if not _check_versions(conn):
                return None
            # Verify shards exist for this generation even if the requested buckets are empty.
            has_any = conn.execute(
                "SELECT 1 FROM clean_edge_shards "
                "WHERE facts_digest = ? AND config_digest = ? LIMIT 1",
                (facts_digest, config_digest),
            ).fetchone()
            if has_any is None:
                return None
            rows = conn.execute(
                f"SELECT payload_zlib FROM clean_edge_shards "
                f"WHERE facts_digest = ? AND config_digest = ? AND bucket IN ({ph})",
                [facts_digest, config_digest, *ordered_buckets],
            ).fetchall()
            out: list[list[Any]] = []
            for (blob,) in rows:
                items = json.loads(zlib.decompress(bytes(blob)).decode("utf-8"))
                if isinstance(items, list):
                    out.extend(items)
            return out

    try:
        return _retry_ro(_read)
    except (OSError, sqlite3.Error, *_CORRUPT_EXCS):
        return None


def check_sqlite_slot_exists(
    repo_root: Path, slot: str, facts_digest: str, config_digest: str,
    *, allow_sidecars: bool = True, expected_sha256: str = "",
) -> bool:
    """Return True iff ``slot`` exists with matching digests and optional sha256."""
    def _read() -> bool:
        db_path = contained_cache_path(repo_root, _SQLITE_FILE_NAME)
        if not db_path.is_file():
            return False
        if not allow_sidecars and not can_open_sqlite_without_sidecars(db_path):
            return False
        with _open_ro(db_path, allow_sidecars=allow_sidecars) as conn:
            if not _check_versions(conn):
                return False
            cols = "b.payload_zlib" if expected_sha256 else "length(b.payload_zlib)"
            row = conn.execute(
                f"SELECT s.facts_digest, s.config_digest, {cols} "
                "FROM snapshot_slots s JOIN snapshot_blobs b ON s.blob_key = b.blob_key "
                "WHERE s.slot = ?", (slot,),
            ).fetchone()
            if row is None or str(row[0]) != facts_digest or str(row[1]) != config_digest:
                return False
            if expected_sha256:
                return hashlib.sha256(bytes(row[2])).hexdigest() == expected_sha256
            return int(row[2] or 0) > 0

    try:
        return _retry_ro(_read)
    except (OSError, sqlite3.Error, ValueError, TypeError, IndexError):
        return False


def save_sqlite_delta(
    repo_root: Path, *,
    changed_facts: dict[str, tuple[str, FileFacts]] | None = None,
    deleted_paths: set[str] | None = None,
    resolved_slot: tuple[str, str, str, bytes] | None = None,
    resolved_slots: list[tuple[str, str, str, bytes]] | None = None,
    head_meta: dict[str, Any] | None = None,
    reset_all: bool = False,
    facts_digest: str | None = None,
    expected_facts_digest: str | None = None,
    copy_slots_from: list[tuple[str, str]] | None = None,
    edge_shards: list[tuple[int, str, str, bytes]] | None = None,
    target_index_rows: list[tuple[str, bytes]] | None = None,
) -> bool:
    """Persist changed/deleted file facts and deduplicated resolved snapshot atomically."""
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        db_path = cache_dir / _SQLITE_FILE_NAME
    except OSError as exc:
        print(f"[blastradius] warning: cannot prepare sqlite cache: {exc}", file=sys.stderr)
        return False

    slots_to_write: list[tuple[str, str, str, bytes]] = list(resolved_slots or ())
    if resolved_slot is not None:
        slots_to_write.append(resolved_slot)
    large_write = (
        reset_all
        or (changed_facts is not None and len(changed_facts) > 500)
        or sum(len(s[3]) for s in slots_to_write) > 2_000_000
    )

    rows = (
        [_encode_facts_row(p, s, f) for p, (s, f) in sorted(changed_facts.items())]
        if changed_facts
        else []
    )
    from blastradius.performance_trace import TRACE

    def _write_once() -> bool:
        conn = sqlite3.connect(str(db_path), timeout=1.5, isolation_level=None)
        jmode = "DELETE" if large_write else "WAL"
        try:
            try:
                _configure_new_sqlite(conn)
            except sqlite3.OperationalError:
                pass
            _try_journal_mode(conn, jmode)
            if jmode == "WAL":
                conn.execute("PRAGMA wal_autocheckpoint = 4")
            with TRACE.stage("sqlite_transaction_persistence"):
                committed = _run_delta_tx(
                    conn,
                    cache_dir,
                    journal_mode=jmode,
                    rows=rows,
                    deleted_paths=deleted_paths,
                    slots_to_write=slots_to_write,
                    head_meta=head_meta,
                    reset_all=reset_all,
                    facts_digest=facts_digest,
                    expected_facts_digest=expected_facts_digest,
                    copy_slots_from=copy_slots_from,
                    edge_shards=edge_shards,
                    target_index_rows=target_index_rows,
                )
            if not committed:
                return False
            if slots_to_write or copy_slots_from or deleted_paths or reset_all:
                try:
                    av = conn.execute("PRAGMA auto_vacuum").fetchone()
                    fl = conn.execute("PRAGMA freelist_count").fetchone()
                    fl_cnt = int(fl[0]) if fl else 0
                    if av and int(av[0]) == 0 and (reset_all or fl_cnt > 1024):
                        _try_journal_mode(conn, "DELETE")
                        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
                        conn.execute("VACUUM")
                        _try_journal_mode(conn, jmode)
                    elif av and int(av[0]) == 2 and fl_cnt > 0:
                        reclaim = min(16384, fl_cnt)
                        _reclaim_incremental_freelist(conn, reclaim)
                except sqlite3.OperationalError as exc:
                    if not is_lock_error(exc):
                        print(
                            f"[blastradius] warning: sqlite compaction failed: {exc}",
                            file=sys.stderr,
                        )
            if large_write:
                _try_journal_mode(conn, "WAL")
            else:
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.OperationalError:
                    pass
            return True
        finally:
            conn.close()

    for attempt, delay in enumerate((0.02, 0.06, 0.15, 0.0)):
        try:
            return _write_once()
        except sqlite3.Error as exc:
            if is_lock_error(exc):
                if attempt < 3:
                    time.sleep(delay + random.uniform(0.0, 0.015))
                    continue
                print(f"[blastradius] warning: sqlite cache locked: {exc}", file=sys.stderr)
                return False
            if is_confirmed_corruption(exc):
                try:
                    db_path.unlink(missing_ok=True)
                    for suffix in ("-wal", "-shm", "-journal"):
                        Path(f"{db_path}{suffix}").unlink(missing_ok=True)
                    if reset_all:
                        return _write_once()
                except (OSError, sqlite3.Error) as r_exc:
                    print(
                        f"[blastradius] warning: cannot recover sqlite cache: {r_exc}",
                        file=sys.stderr,
                    )
                return False
            print(f"[blastradius] warning: cannot write sqlite cache: {exc}", file=sys.stderr)
            return False
        except OSError as exc:
            print(f"[blastradius] warning: cannot write sqlite cache: {exc}", file=sys.stderr)
            return False
    return False
