"""Transactional write body for SQLite cache delta persistence."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from blastradius.sqlite_errors import (
    cleanup_known_legacy_files,
    encode_head_meta,
    init_sqlite_schema,
)


def execute_sqlite_delta_tx(
    conn: sqlite3.Connection,
    cache_dir: Path,
    *,
    journal_mode: str,
    rows: list[tuple[str, str, str, int, str, bytes]],
    deleted_paths: set[str] | None,
    slots_to_write: list[tuple[str, str, str, bytes]],
    head_meta: dict[str, Any] | None,
    reset_all: bool,
    facts_digest: str | None,
    expected_facts_digest: str | None,
    copy_slots_from: list[tuple[str, str]] | None,
    edge_shards: list[tuple[int, str, str, bytes]] | None = None,
    target_index_rows: list[tuple[str, bytes]] | None = None,
) -> bool:
    """Run ``save_sqlite_delta`` changes inside one ``BEGIN IMMEDIATE`` transaction."""
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("BEGIN IMMEDIATE")
    in_tx = True
    try:
        was_incompat = init_sqlite_schema(conn, journal_mode=journal_mode)
        if slots_to_write and not reset_all and head_meta is None and not copy_slots_from:
            clean_slots = {
                row[0]
                for row in conn.execute(
                    "SELECT slot FROM snapshot_slots WHERE slot IN (?, ?)",
                    ("clean_head", "clean_head_edges"),
                )
            }
            if clean_slots == {"clean_head", "clean_head_edges"}:
                slots_to_write = []
                copy_slots_from = [
                    ("latest", "clean_head"),
                    ("latest_edges", "clean_head_edges"),
                ]
        if reset_all or was_incompat:
            conn.execute("DELETE FROM file_facts")
            conn.execute("DELETE FROM snapshot_slots")
            conn.execute("DELETE FROM snapshot_blobs")
            conn.execute("DELETE FROM clean_edge_shards")
            conn.execute("DROP TABLE IF EXISTS target_index")
            conn.execute("DELETE FROM meta WHERE key = 'facts_digest'")
            cleanup_known_legacy_files(cache_dir)
        elif expected_facts_digest is not None:
            fd_row = conn.execute(
                "SELECT value FROM meta WHERE key = 'facts_digest'"
            ).fetchone()
            if fd_row is not None and str(fd_row[0]) != expected_facts_digest:
                conn.execute("ROLLBACK")
                in_tx = False
                return False
        if not reset_all and not was_incompat and deleted_paths:
            conn.executemany(
                "DELETE FROM file_facts WHERE posix_path = ?",
                [(p,) for p in sorted(deleted_paths)],
            )
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO file_facts "
                "(posix_path, sha256, warnings_json, flags, stale_error, facts_zlib) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
        if facts_digest is not None:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('facts_digest', ?)",
                (facts_digest,),
            )
        for dst_slot, src_slot in (copy_slots_from or ()):
            src_r = conn.execute(
                "SELECT facts_digest, config_digest, blob_key FROM snapshot_slots WHERE slot = ?",
                (src_slot,),
            ).fetchone()
            if src_r is None:
                conn.execute("ROLLBACK")
                in_tx = False
                return False
            conn.execute(
                "INSERT OR REPLACE INTO snapshot_slots "
                "(slot, facts_digest, config_digest, blob_key) VALUES (?, ?, ?, ?)",
                (dst_slot, src_r[0], src_r[1], src_r[2]),
            )
        for slot, f_digest, c_digest, _payload_zlib in slots_to_write:
            blob_key = f"{f_digest}:{c_digest}"
            conn.execute(
                "INSERT OR REPLACE INTO snapshot_slots "
                "(slot, facts_digest, config_digest, blob_key) VALUES (?, ?, ?, ?)",
                (slot, f_digest, c_digest, blob_key),
            )
        if slots_to_write or copy_slots_from:
            conn.execute(
                "DELETE FROM snapshot_blobs "
                "WHERE blob_key NOT IN (SELECT blob_key FROM snapshot_slots)"
            )
        for _slot, f_digest, c_digest, payload_zlib in slots_to_write:
            if payload_zlib:
                blob_key = f"{f_digest}:{c_digest}"
                conn.execute(
                    "INSERT OR REPLACE INTO snapshot_blobs (blob_key, payload_zlib) VALUES (?, ?)",
                    (blob_key, payload_zlib),
                )
        if edge_shards:
            conn.execute("DELETE FROM clean_edge_shards")
            conn.executemany(
                "INSERT OR REPLACE INTO clean_edge_shards "
                "(bucket, facts_digest, config_digest, payload_zlib) VALUES (?, ?, ?, ?)",
                edge_shards,
            )
        if target_index_rows is not None:
            if target_index_rows:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS target_index ("
                    "target_file TEXT PRIMARY KEY, payload_zlib BLOB NOT NULL) WITHOUT ROWID"
                )
                conn.execute("DELETE FROM target_index")
                conn.executemany(
                    "INSERT OR REPLACE INTO target_index "
                    "(target_file, payload_zlib) VALUES (?, ?)",
                    target_index_rows,
                )
            else:
                conn.execute("DROP TABLE IF EXISTS target_index")
        if head_meta is not None:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('head_meta', ?)",
                (encode_head_meta(head_meta),),
            )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('snapshot_gen', "
            "CAST(COALESCE((SELECT CAST(value AS INTEGER) FROM meta "
            "WHERE key = 'snapshot_gen'), 0) + 1 AS TEXT))"
        )
        conn.execute("COMMIT")
        in_tx = False
        return True
    except BaseException:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
