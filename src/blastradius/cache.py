"""On-disk per-file AST fact cache keyed by file content hash."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from blastradius.indexer import (
    Assignment,
    CallSite,
    ContractEndpoint,
    Definition,
    EnvKeyRef,
    FileFacts,
    ImportInfo,
    StateAccess,
    TypeRef,
)

_CACHE_DIR_NAME = ".blastradius"
_CACHE_FILE_NAME = "cache.json"
_CACHE_VERSION = 4
_GITIGNORE_CONTENT = "*\n"


def compute_file_hash(filepath: Path) -> str:
    """Return the SHA-256 hex digest of a file's content."""
    h = hashlib.sha256()
    with filepath.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_cache(repo_root: Path) -> dict[str, Any]:
    """Load cached per-file entries from ``.blastradius/cache.json``."""
    cache_path = repo_root / _CACHE_DIR_NAME / _CACHE_FILE_NAME
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        if data.get("_version") != _CACHE_VERSION:
            return {}
        files = data.get("files")
        return files if isinstance(files, dict) else {}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"[blastradius] warning: cannot read cache: {exc}", file=sys.stderr)
        return {}


def _atomic_write_text(target: Path, text: str) -> None:
    """Atomically write text via a same-directory temp file and os.replace."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_file.write(text)
            tmp_path = Path(tmp_file.name)
        os.replace(tmp_path, target)
    except OSError:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                print(
                    f"[blastradius] warning: cannot clean up temp file {tmp_path.name}: "
                    f"{cleanup_exc}",
                    file=sys.stderr,
                )
        raise


def save_cache(repo_root: Path, file_entries: dict[str, Any]) -> bool:
    """Atomically save cached per-file entries to ``.blastradius/cache.json``.

    Returns True on success, False if the filesystem is read-only or write fails.
    """
    cache_dir = repo_root / _CACHE_DIR_NAME
    try:
        cache_dir.mkdir(exist_ok=True)
        gitignore = cache_dir / ".gitignore"
        if not gitignore.is_file():
            _atomic_write_text(gitignore, _GITIGNORE_CONTENT)
        payload = {"_version": _CACHE_VERSION, "files": file_entries}
        cache_path = cache_dir / _CACHE_FILE_NAME
        _atomic_write_text(cache_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        return True
    except OSError as exc:
        print(f"[blastradius] warning: cannot write cache: {exc}", file=sys.stderr)
        return False


def get_stale_files(
    cached_hashes: dict[str, str],
    current_files: dict[str, str],
) -> tuple[set[str], set[str]]:
    """Compare cached file hashes against current hashes.

    Returns ``(changed_files, deleted_files)`` as sets of POSIX relative paths.
    """
    changed = {
        posix_path
        for posix_path, file_hash in current_files.items()
        if cached_hashes.get(posix_path) != file_hash
    }
    deleted = {
        posix_path
        for posix_path in cached_hashes
        if posix_path not in current_files
    }
    return changed, deleted


def serialize_file_facts(facts: FileFacts) -> dict[str, Any]:
    """Serialize a FileFacts instance to a JSON-compatible dict."""
    return asdict(facts)


def deserialize_file_facts(data: dict[str, Any]) -> FileFacts:
    """Deserialize a dict back to a FileFacts instance."""
    return FileFacts(
        file=str(data["file"]),
        language=str(data.get("language", "python")),
        line_count=int(data.get("line_count", 0)),
        definitions=[Definition(**d) for d in data.get("definitions", [])],
        imports=[
            ImportInfo(
                module=str(i["module"]),
                names=[
                    (str(n[0]), None if n[1] is None else str(n[1]))
                    for n in i["names"]
                ],
                file=str(i["file"]),
                line=int(i["line"]),
                is_from=bool(i["is_from"]),
            )
            for i in data.get("imports", [])
        ],
        calls=[CallSite(**c) for c in data.get("calls", [])],
        type_refs=[TypeRef(**t) for t in data.get("type_refs", [])],
        assignments=[Assignment(**a) for a in data.get("assignments", [])],
        env_refs=[EnvKeyRef(**e) for e in data.get("env_refs", [])],
        state_accesses=[StateAccess(**s) for s in data.get("state_accesses", [])],
        contract_endpoints=[
            ContractEndpoint(**c) for c in data.get("contract_endpoints", [])
        ],
        string_refs=[
            (str(s[0]), int(s[1]), str(s[2]))
            for s in data.get("string_refs", [])
        ],
        exported_names=[str(e) for e in data.get("exported_names", [])],
        default_export=str(data.get("default_export", "")),
        reexports=[
            ImportInfo(
                module=str(i["module"]),
                names=[
                    (str(n[0]), None if n[1] is None else str(n[1]))
                    for n in i["names"]
                ],
                file=str(i["file"]),
                line=int(i["line"]),
                is_from=bool(i["is_from"]),
            )
            for i in data.get("reexports", [])
        ],
        warnings=[str(w) for w in data.get("warnings", [])],
    )


def build_cache_entry(file_hash: str, facts: FileFacts) -> dict[str, Any]:
    """Create a cache entry for a single file."""
    return {
        "hash": file_hash,
        "facts": serialize_file_facts(facts),
    }
