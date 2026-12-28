"""Lossless references to declaration fields already stored in graph rows."""

from __future__ import annotations

from typing import Any

from blastradius.sqlite_errors import CacheCorruptionError

# Persisted numeric tags are append-only. Unrecognized and escaped IDs stay literal.
_TAGS = (
    ("python", "impl"),
    ("typescript", "impl"),
    ("synthetic", "slot"),
    ("python", "module"),
    ("typescript", "module"),
)


def _identifier(tag: int, row: list[Any]) -> str:
    language, role = _TAGS[tag]
    return f'decl:["{language}","{row[1]}","{row[0]}","{role}"]'


def pack_node_ids(graph: dict[str, Any]) -> None:
    """Replace only IDs that exactly match their row's reversible representation."""
    ids = graph.get("node_ids")
    rows = graph.get("node_rows")
    if not ids or not rows or len(ids) != len(rows):
        return
    packed: list[int | str] = []
    for ident, row in zip(ids, rows, strict=True):
        for tag in range(len(_TAGS)):
            if ident == _identifier(tag, row):
                packed.append(tag)
                break
        else:
            packed.append(ident)
    graph["packed_node_ids"] = packed
    del graph["node_ids"]


def restore_node_ids(graph: dict[str, Any]) -> None:
    """Restore after expanding the file table. Legacy literal snapshots need no work."""
    if "packed_node_ids" not in graph:
        return
    packed = graph.pop("packed_node_ids")
    rows = graph.get("node_rows")
    if (
        "node_ids" in graph or not isinstance(packed, list)
        or not isinstance(rows, list) or len(packed) != len(rows)
    ):
        raise CacheCorruptionError("invalid packed node ID table")
    for index, tag in enumerate(packed):
        if isinstance(tag, str):
            continue
        row = rows[index]
        if (
            type(tag) is not int or not 0 <= tag < len(_TAGS)
            or not isinstance(row, list) or len(row) < 2
            or not isinstance(row[0], str) or not isinstance(row[1], str)
        ):
            raise CacheCorruptionError("invalid packed node ID reference")
        packed[index] = _identifier(tag, row)
    graph["node_ids"] = packed
