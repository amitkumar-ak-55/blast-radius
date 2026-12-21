"""Packed row serialization for SQLite per-file ``FileFacts`` storage."""

from __future__ import annotations

import json
import zlib
from typing import Any

from blastradius.cache_codec import compact_serialize_file_facts, deserialize_compact_file_facts
from blastradius.indexer import FileFacts

_ZLIB_LEVEL = 9
_PACKED_SCHEMAS: dict[str, tuple[tuple[str, Any], ...]] = {
    "calls": (
        ("raw_name", ""), ("line", 0), ("enclosing_function", ""), ("snippet", ""),
        ("receiver_type", ""), ("locally_shadowed", False),
    ),
    "type_refs": (
        ("raw_name", ""), ("line", 0), ("enclosing_function", ""), ("snippet", ""),
    ),
    "definitions": (
        ("name", ""), ("qualified_name", ""), ("kind", "function"), ("line_start", 0),
        ("line_end", 0), ("signature", ""), ("docstring", ""), ("decorators", ()),
        ("parameter_annotations", None), ("return_annotation", ""), ("base_classes", ()),
    ),
    "attr_accesses": (
        ("var_name", ""), ("attr_name", ""), ("receiver_type", ""),
        ("enclosing_function", ""), ("line", 0), ("snippet", ""),
    ),
}


def pack_dict_list(compact: dict[str, Any]) -> None:
    """Compact dictionary lists inside serialized ``FileFacts`` to positional arrays."""
    for key, spec in _PACKED_SCHEMAS.items():
        items = compact.get(key)
        if not items:
            continue
        compact[key] = [
            [
                list(val) if isinstance(val, tuple) else val
                for f, d in spec
                for val in (it.get(f, d),)
            ]
            if isinstance(it, dict) else it
            for it in items
        ]
    for imp_key in ("imports", "reexports"):
        imps = compact.get(imp_key)
        if imps:
            compact[imp_key] = [
                [it["module"], it["names"], it["line"], it.get("is_from", True)]
                if isinstance(it, dict) and "file" not in it else it
                for it in imps
            ]


def unpack_dict_list(compact: dict[str, Any]) -> None:
    """Restore positional arrays back to dictionaries before ``FileFacts`` hydration."""
    for key, spec in _PACKED_SCHEMAS.items():
        items = compact.get(key)
        if not items or not isinstance(items[0], list):
            continue
        compact[key] = [
            {
                f: row[i]
                for i, (f, d) in enumerate(spec)
                if i < len(row) and (
                    row[i] != d
                    or isinstance(d, str)
                    or f in ("line", "line_start", "line_end")
                )
            }
            if isinstance(row, list) else row
            for row in items
        ]
    for imp_key in ("imports", "reexports"):
        imps = compact.get(imp_key)
        if imps and isinstance(imps[0], list):
            compact[imp_key] = [
                {
                    "module": r[0], "names": r[1], "line": r[2],
                    **({"is_from": False} if len(r) > 3 and not r[3] else {}),
                }
                if isinstance(r, list) else r
                for r in imps
            ]


def encode_facts_row(
    posix_path: str, sha256: str, facts: FileFacts, flags: int
) -> tuple[str, str, str, int, str, bytes]:
    """Encode one ``file_facts`` SQLite row tuple."""
    warnings_json = json.dumps(facts.warnings, separators=(",", ":"), ensure_ascii=False)
    stale_error = ""
    if facts.parse_status == "parse_error_stale":
        stale_error = facts.parse_error or (
            facts.warnings[0] if facts.warnings else f"syntax error in {posix_path}"
        )
    compact = compact_serialize_file_facts(facts)
    pack_dict_list(compact)
    raw = json.dumps(compact, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return (posix_path, sha256, warnings_json, flags, stale_error, zlib.compress(raw, _ZLIB_LEVEL))


def decode_facts_blob(blob: bytes) -> FileFacts:
    """Decompress and decode one ``file_facts.facts_zlib`` payload."""
    compact = json.loads(zlib.decompress(blob).decode("utf-8"))
    if isinstance(compact, dict):
        unpack_dict_list(compact)
    return deserialize_compact_file_facts(compact)
