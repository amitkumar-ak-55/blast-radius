"""Lazy SQLite-backed ``FileFacts`` mapping and feature bitmask helpers."""

from __future__ import annotations

import hashlib
import lzma
import sqlite3
import sys
import threading
import zlib
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from blastradius.indexer import FileFacts
from blastradius.sqlite_errors import (
    CacheCorruptionError,
    is_confirmed_corruption,
    is_lock_error,
    run_sqlite_read_with_retry,
)
from blastradius.sqlite_facts_codec import decode_facts_blob
from blastradius.sqlite_facts_codec import encode_facts_row as _encode_row

FLAG_CONTRACTS = 1
FLAG_FASTAPI = 2
FLAG_DB = 4
FLAG_SYS_PATH = 8
FLAG_REEXPORT = 16
FLAG_NEXTJS = 32
FLAG_STRUCTURED = 64
FLAG_TS_HTTP = 128
FLAG_ENV = 256

_ZLIB_LEVEL = 9
_CORRUPT_EXCS = (
    CacheCorruptionError, zlib.error, lzma.LZMAError, UnicodeDecodeError,
    ValueError, KeyError, TypeError, IndexError, AttributeError,
)


def compute_facts_flags(posix_path: str, facts: FileFacts) -> int:
    """Compute bitmask of domain features present in one ``FileFacts``."""
    flags = 0
    if facts.contract_endpoints:
        flags |= FLAG_CONTRACTS
    if (
        facts.router_mounts or facts.router_inits or facts.mount_helpers
        or facts.mount_helper_calls or facts.route_declarations
        or facts.factory_returns or facts.depends_refs or facts.pydantic_models
    ):
        flags |= FLAG_FASTAPI
    if facts.db_table_defs or facts.db_table_refs:
        flags |= FLAG_DB
    if facts.sys_path_mutations:
        flags |= FLAG_SYS_PATH
    if facts.reexports or posix_path.endswith("__init__.py"):
        flags |= FLAG_REEXPORT
    if (
        facts.jsx_props or facts.component_props or facts.is_client_component
        or facts.is_server_module or facts.has_use_server or facts.app_router_role
        or facts.server_action_defs or facts.server_action_refs
        or facts.http_client_defs or facts.http_client_calls or facts.next_rewrites
    ):
        flags |= FLAG_NEXTJS
    if facts.structured_types:
        flags |= FLAG_STRUCTURED
    if facts.language == "typescript" and (facts.calls or facts.assignments):
        flags |= FLAG_TS_HTTP
    if facts.env_refs:
        flags |= FLAG_ENV
    return flags


@contextmanager
def open_sqlite_ro(
    db_path: Path, *, allow_sidecars: bool = True
) -> Iterator[sqlite3.Connection]:
    """Open ``db_path`` in read-only URI mode and close on exit."""
    if not allow_sidecars and not can_open_sqlite_without_sidecars(db_path):
        raise sqlite3.OperationalError("zero-sidecar read unavailable for WAL database")
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    try:
        yield conn
    finally:
        conn.close()


def can_open_sqlite_without_sidecars(db_path: Path) -> bool:
    """Return True only when opening ``db_path`` cannot create ``-wal`` or ``-shm`` sidecars."""
    if not db_path.is_file():
        return False
    try:
        with db_path.open("rb") as f:
            hdr = f.read(20)
        if len(hdr) < 20 or not hdr.startswith(b"SQLite format 3\x00"):
            return False
        return hdr[18] != 2 and hdr[19] != 2
    except OSError:
        return False


def encode_facts_row(
    posix_path: str, sha256: str, facts: FileFacts
) -> tuple[str, str, str, int, str, bytes]:
    """Encode one ``file_facts`` SQLite row tuple."""
    return _encode_row(posix_path, sha256, facts, compute_facts_flags(posix_path, facts))


class LazyFileFactsMap(Mapping[str, FileFacts]):
    """Read-only lazy mapping that hydrates ``FileFacts`` from SQLite only on demand."""

    def __init__(
        self, hashes: dict[str, str], warnings_by_file: dict[str, list[str]], db_path: Path | None,
        preloaded: dict[str, FileFacts] | None = None, contract_files: set[str] | None = None,
        file_flags: dict[str, int] | None = None, repo_root: Path | None = None,
    ) -> None:
        self._hashes = hashes
        self._warnings = warnings_by_file
        self._db_path = db_path
        self._loaded: OrderedDict[str, FileFacts] = (
            OrderedDict(preloaded) if preloaded else OrderedDict()
        )
        self._max_loaded: int = 512
        self._contract_files: set[str] | None = contract_files
        self._file_flags: dict[str, int] = file_flags if file_flags is not None else {}
        self._repo_root: Path | None = repo_root
        self._corrupt_detected: bool = False
        self._gen_stale: bool = False
        self._ro_lock = threading.Lock()
        self._ro_conns: dict[int, sqlite3.Connection] = {}
        self._scoped_depth: int = 0

    def _decode(self, blob: bytes) -> FileFacts:
        return decode_facts_blob(blob)

    @contextmanager
    def scoped_ro(self) -> Iterator[LazyFileFactsMap]:
        """Reuse per-thread RO SQLite connections for the duration of a batch operation."""
        with self._ro_lock:
            self._scoped_depth += 1
        try:
            yield self
        finally:
            close_now = False
            with self._ro_lock:
                self._scoped_depth = max(0, self._scoped_depth - 1)
                close_now = self._scoped_depth == 0
            if close_now:
                self.close()

    def _get_ro_conn(self) -> sqlite3.Connection:
        assert self._db_path is not None
        tid = threading.get_ident()
        with self._ro_lock:
            conn = self._ro_conns.get(tid)
            if conn is not None:
                return conn
            conn = sqlite3.connect(
                f"{self._db_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=2.0,
                check_same_thread=False,
            )
            self._ro_conns[tid] = conn
            return conn

    def _drop_ro_conn(self) -> None:
        tid = threading.get_ident()
        with self._ro_lock:
            conn = self._ro_conns.pop(tid, None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def close(self) -> None:
        """Close any cached read-only SQLite connections held by this map."""
        with self._ro_lock:
            conns = list(self._ro_conns.values())
            self._ro_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def __del__(self) -> None:
        self.close()

    def __len__(self) -> int:
        return len(self._hashes)

    def __iter__(self) -> Iterator[str]:
        return iter(self._hashes)

    def __contains__(self, key: object) -> bool:
        return key in self._hashes

    def _reparse_file(self, key: str, *, require_hash: bool = False) -> FileFacts | None:
        if self._repo_root is None:
            return None
        from blastradius.indexer import parse_file

        try:
            root = self._repo_root.resolve()
            cand = (root / key).resolve()
            if not cand.is_relative_to(root) or not cand.is_file():
                return None
            if require_hash:
                if hashlib.sha256(cand.read_bytes()).hexdigest() != self._hashes.get(key):
                    return None
            return parse_file(cand, root)
        except OSError:
            return None

    def _store_loaded(self, key: str, facts: FileFacts) -> FileFacts:
        self._loaded[key] = facts
        self._loaded.move_to_end(key)
        while len(self._loaded) > self._max_loaded:
            self._loaded.popitem(last=False)
        return facts

    def __getitem__(self, key: str) -> FileFacts:
        if key in self._loaded:
            self._loaded.move_to_end(key)
            return self._loaded[key]
        if key not in self._hashes or self._db_path is None or not self._db_path.is_file():
            raise KeyError(key)
        expected_sha = self._hashes[key]

        def _q() -> Any:
            assert self._db_path is not None
            with self._ro_lock:
                scoped = self._scoped_depth > 0
            if not scoped:
                with open_sqlite_ro(self._db_path) as conn:
                    return conn.execute(
                        "SELECT facts_zlib, sha256 FROM file_facts WHERE posix_path = ?", (key,)
                    ).fetchone()
            try:
                return self._get_ro_conn().execute(
                    "SELECT facts_zlib, sha256 FROM file_facts WHERE posix_path = ?", (key,)
                ).fetchone()
            except sqlite3.Error:
                self._drop_ro_conn()
                raise

        try:
            row = run_sqlite_read_with_retry(_q)
        except sqlite3.Error as exc:
            if not is_lock_error(exc) and is_confirmed_corruption(exc):
                self._corrupt_detected = True
            rep = self._reparse_file(key, require_hash=True)
            if rep is not None:
                return self._store_loaded(key, rep)
            raise KeyError(key) from exc
        if row is None or str(row[1]) != expected_sha:
            self._gen_stale = True
            rep = self._reparse_file(key, require_hash=True)
            if rep is not None:
                return self._store_loaded(key, rep)
            raise KeyError(key)
        try:
            facts = self._decode(bytes(row[0]))
        except _CORRUPT_EXCS as exc:
            self._corrupt_detected = True
            print(
                f"[blastradius] warning: corrupt cached facts for {key}, re-parsing: {exc}",
                file=sys.stderr,
            )
            rep = self._reparse_file(key)
            if rep is None:
                raise KeyError(key) from exc
            facts = rep
        self._loaded[key] = facts
        return facts

    def files_with_contracts(self) -> set[str]:
        """Return POSIX paths known to contain contract endpoints without full hydration."""
        if self._contract_files is not None:
            return set(self._contract_files) | {
                p for p, f in self._loaded.items() if f.contract_endpoints
            }
        return set(self._hashes)

    def files_with_flag(self, mask: int) -> set[str]:
        """Return POSIX paths matching any bit in ``mask`` without hydrating."""
        out = {p for p, fl in self._file_flags.items() if fl & mask}
        for p, f in self._loaded.items():
            if compute_facts_flags(p, f) & mask:
                out.add(p)
        return out

    def warnings_for_all(self) -> list[str]:
        """Return deterministic file-level warnings without hydrating ``FileFacts``."""
        out: list[str] = []
        for posix_path in sorted(self._hashes):
            if posix_path in self._loaded:
                out.extend(self._loaded[posix_path].warnings)
            else:
                out.extend(self._warnings.get(posix_path, ()))
        return out

    def prefetch(self, keys: Any) -> None:
        """Hydrate multiple missing ``keys`` in bounded batches on one SQLite connection."""
        missing = [
            k for k in keys if k in self._hashes and k not in self._loaded
        ]
        if not missing or self._db_path is None or not self._db_path.is_file():
            return

        def _q_batch() -> list[tuple[str, str, bytes]]:
            assert self._db_path is not None
            out: list[tuple[str, str, bytes]] = []
            with self._ro_lock:
                scoped = self._scoped_depth > 0
            if not scoped:
                with open_sqlite_ro(self._db_path) as conn:
                    for i in range(0, len(missing), 400):
                        chunk = missing[i : i + 400]
                        ph = ",".join("?" for _ in chunk)
                        sql = (
                            "SELECT posix_path, sha256, facts_zlib "
                            f"FROM file_facts WHERE posix_path IN ({ph})"
                        )
                        out.extend(conn.execute(sql, chunk).fetchall())
                return out
            try:
                conn = self._get_ro_conn()
                for i in range(0, len(missing), 400):
                    chunk = missing[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    sql = (
                        "SELECT posix_path, sha256, facts_zlib "
                        f"FROM file_facts WHERE posix_path IN ({ph})"
                    )
                    out.extend(conn.execute(sql, chunk).fetchall())
                return out
            except sqlite3.Error:
                self._drop_ro_conn()
                raise

        try:
            rows = run_sqlite_read_with_retry(_q_batch)
            for posix_path, row_sha, blob in rows:
                if posix_path not in self._hashes or posix_path in self._loaded:
                    continue
                if str(row_sha) != self._hashes[posix_path]:
                    self._gen_stale = True
                    if (rep := self._reparse_file(posix_path, require_hash=True)) is not None:
                        self._loaded[posix_path] = rep
                    continue
                try:
                    self._loaded[posix_path] = self._decode(bytes(blob))
                except _CORRUPT_EXCS:
                    self._corrupt_detected = True
                    if (rep := self._reparse_file(posix_path)) is not None:
                        self._loaded[posix_path] = rep
        except sqlite3.Error as exc:
            if not is_lock_error(exc) and is_confirmed_corruption(exc):
                self._corrupt_detected = True

    def materialize_all(self) -> dict[str, FileFacts]:
        """Hydrate all remaining entries in one query (used only for full rebuilds)."""
        missing = [p for p in self._hashes if p not in self._loaded]
        if missing and self._db_path is not None and self._db_path.is_file():
            def _q_all() -> list[tuple[str, str, bytes]]:
                assert self._db_path is not None
                with open_sqlite_ro(self._db_path) as conn:
                    return conn.execute(
                        "SELECT posix_path, sha256, facts_zlib FROM file_facts"
                    ).fetchall()

            try:
                rows = run_sqlite_read_with_retry(_q_all)
                for posix_path, row_sha, blob in rows:
                    if posix_path not in self._hashes or posix_path in self._loaded:
                        continue
                    if str(row_sha) != self._hashes[posix_path]:
                        self._gen_stale = True
                        if (rep := self._reparse_file(posix_path, require_hash=True)) is not None:
                            self._loaded[posix_path] = rep
                        continue
                    try:
                        self._loaded[posix_path] = self._decode(bytes(blob))
                    except _CORRUPT_EXCS as exc:
                        self._corrupt_detected = True
                        print(
                            f"[blastradius] warning: corrupt cached facts for {posix_path}: {exc}",
                            file=sys.stderr,
                        )
                        if (rep := self._reparse_file(posix_path)) is not None:
                            self._loaded[posix_path] = rep
            except sqlite3.Error as exc:
                if not is_lock_error(exc) and is_confirmed_corruption(exc):
                    self._corrupt_detected = True
                print(
                    f"[blastradius] warning: cannot materialize sqlite cache: {exc}",
                    file=sys.stderr,
                )
        return dict(self._loaded)
