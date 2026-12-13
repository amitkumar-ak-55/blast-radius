"""Lazy SQLite-backed ``FileFacts`` mapping and feature bitmask helpers."""

from __future__ import annotations

import json
import sqlite3
import sys
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from blastradius.cache_codec import compact_serialize_file_facts, deserialize_compact_file_facts
from blastradius.indexer import FileFacts

FLAG_CONTRACTS = 1
FLAG_FASTAPI = 2
FLAG_DB = 4
FLAG_SYS_PATH = 8
FLAG_REEXPORT = 16
FLAG_NEXTJS = 32
FLAG_STRUCTURED = 64

_ZLIB_LEVEL = 1
_CORRUPT_EXCS = (zlib.error, UnicodeDecodeError, ValueError, KeyError, TypeError)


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
    return flags


@contextmanager
def open_sqlite_ro(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open ``db_path`` in read-only URI mode and close on exit."""
    conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    try:
        yield conn
    finally:
        conn.close()


def encode_facts_row(
    posix_path: str, sha256: str, facts: FileFacts
) -> tuple[str, str, str, int, str, bytes]:
    warnings_json = json.dumps(facts.warnings, separators=(",", ":"), ensure_ascii=False)
    flags = compute_facts_flags(posix_path, facts)
    stale_error = ""
    if facts.parse_status == "parse_error_stale":
        stale_error = facts.parse_error or (
            facts.warnings[0] if facts.warnings else f"syntax error in {posix_path}"
        )
    compact = compact_serialize_file_facts(facts)
    raw = json.dumps(compact, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    blob = zlib.compress(raw, level=_ZLIB_LEVEL)
    return (posix_path, sha256, warnings_json, flags, stale_error, blob)


def decode_facts_blob(blob: bytes) -> FileFacts:
    return deserialize_compact_file_facts(json.loads(zlib.decompress(blob).decode("utf-8")))


class LazyFileFactsMap(Mapping[str, FileFacts]):
    """Read-only lazy mapping that hydrates ``FileFacts`` from SQLite only on demand."""

    def __init__(
        self,
        hashes: dict[str, str],
        warnings_by_file: dict[str, list[str]],
        db_path: Path | None,
        preloaded: dict[str, FileFacts] | None = None,
        contract_files: set[str] | None = None,
        file_flags: dict[str, int] | None = None,
        repo_root: Path | None = None,
    ) -> None:
        self._hashes = hashes
        self._warnings = warnings_by_file
        self._db_path = db_path
        self._loaded: dict[str, FileFacts] = dict(preloaded) if preloaded else {}
        self._contract_files: set[str] | None = contract_files
        self._file_flags: dict[str, int] = file_flags if file_flags is not None else {}
        self._repo_root: Path | None = repo_root
        self._corrupt_detected: bool = False

    def _decode(self, blob: bytes) -> FileFacts:
        return decode_facts_blob(blob)

    def close(self) -> None:
        """No-op: connections are opened and closed per operation."""

    def __len__(self) -> int:
        return len(self._hashes)

    def __iter__(self) -> Iterator[str]:
        return iter(self._hashes)

    def __contains__(self, key: object) -> bool:
        return key in self._hashes

    def _reparse_corrupt_file(self, key: str) -> FileFacts | None:
        if self._repo_root is None:
            return None
        from blastradius.indexer import parse_file

        try:
            root = self._repo_root.resolve()
            cand = (root / key).resolve()
            if not cand.is_relative_to(root) or not cand.is_file():
                return None
            return parse_file(cand, root)
        except OSError:
            return None

    def __getitem__(self, key: str) -> FileFacts:
        if key in self._loaded:
            return self._loaded[key]
        if key not in self._hashes or self._db_path is None or not self._db_path.is_file():
            raise KeyError(key)
        try:
            with open_sqlite_ro(self._db_path) as conn:
                row = conn.execute(
                    "SELECT facts_zlib FROM file_facts WHERE posix_path = ?", (key,)
                ).fetchone()
        except sqlite3.Error as exc:
            self._corrupt_detected = True
            raise KeyError(key) from exc
        if row is None:
            raise KeyError(key)
        try:
            facts = self._decode(bytes(row[0]))
        except _CORRUPT_EXCS as exc:
            self._corrupt_detected = True
            print(
                f"[blastradius] warning: corrupt cached facts for {key}, re-parsing: {exc}",
                file=sys.stderr,
            )
            reparsed = self._reparse_corrupt_file(key)
            if reparsed is None:
                raise KeyError(key) from exc
            facts = reparsed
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

    def materialize_all(self) -> dict[str, FileFacts]:
        """Hydrate all remaining entries in one query (used only for full rebuilds)."""
        missing = [p for p in self._hashes if p not in self._loaded]
        if missing and self._db_path is not None and self._db_path.is_file():
            try:
                with open_sqlite_ro(self._db_path) as conn:
                    for posix_path, blob in conn.execute(
                        "SELECT posix_path, facts_zlib FROM file_facts"
                    ):
                        if posix_path not in self._hashes or posix_path in self._loaded:
                            continue
                        try:
                            self._loaded[posix_path] = self._decode(bytes(blob))
                        except _CORRUPT_EXCS as exc:
                            self._corrupt_detected = True
                            print(
                                f"[blastradius] warning: corrupt cached facts for {posix_path}: "
                                f"{exc}",
                                file=sys.stderr,
                            )
                            if (reparsed := self._reparse_corrupt_file(posix_path)) is not None:
                                self._loaded[posix_path] = reparsed
            except sqlite3.Error as exc:
                self._corrupt_detected = True
                print(
                    f"[blastradius] warning: cannot materialize sqlite cache: {exc}",
                    file=sys.stderr,
                )
        return dict(self._loaded)
