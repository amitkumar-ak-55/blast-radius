"""Lazy candidate-source and split-edge hydration helpers for BlastGraph."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any


def ensure_snap_edges_loaded(snap: dict[str, Any]) -> None:
    """Hydrate split ``edge_rows`` and ``candidate_sources`` on demand."""
    if "edge_rows" in snap:
        return
    loader = snap.pop("_lazy_edges_loader", None)
    if callable(loader):
        ge_data = loader()
        if isinstance(ge_data, dict):
            snap["file_table"] = ge_data.get("file_table", [])
            snap["edge_rows"] = ge_data.get("edge_rows", [])
            snap["candidate_sources"] = ge_data.get("candidate_sources", {})
            return
    snap.setdefault("edge_rows", [])
    snap.setdefault("candidate_sources", {})


class LazyCandidateSources(Mapping[str, list[tuple[str, dict[str, Any]]]]):
    """Unpacks candidate source edge dicts only for queried groups."""

    def __init__(
        self,
        node_ids: list[str],
        snap: dict[str, Any],
    ) -> None:
        self._node_ids = node_ids
        self._snap = snap
        self._raw: dict[str, list[list[Any]]] | None = snap.get("candidate_sources")
        self._files: list[str] | None = snap.get("file_table")
        self._cache: dict[str, list[tuple[str, dict[str, Any]]]] = {}

    def _ensure_loaded(self) -> dict[str, list[list[Any]]]:
        if self._raw is None:
            ensure_snap_edges_loaded(self._snap)
            self._raw = self._snap.get("candidate_sources", {})
            self._files = self._snap.get("file_table")
        return self._raw

    def _file(self, val: Any) -> str:
        if isinstance(val, int) and self._files is not None:
            return self._files[val]
        return str(val)

    def _unpack_group(self, group: str) -> list[tuple[str, dict[str, Any]]]:
        cached = self._cache.get(group)
        if cached is not None:
            return cached
        items = self._ensure_loaded().get(group, [])
        unpacked = [
            (
                self._node_ids[int(item[0])],
                {
                    "edge_type": str(item[1]),
                    "confidence": str(item[2]),
                    "source_line": int(item[3]),
                    "source_file": self._file(item[4]),
                    "snippet": str(item[5]),
                    "is_mock": bool(item[6]),
                    "source_key": self._node_ids[int(item[0])],
                    "_order": int(item[7]),
                },
            )
            for item in items
        ]
        self._cache[group] = unpacked
        return unpacked

    def __getitem__(self, key: str) -> list[tuple[str, dict[str, Any]]]:
        raw = self._ensure_loaded()
        if key not in raw and key not in self._cache:
            raise KeyError(key)
        return self._unpack_group(key)

    def __iter__(self) -> Iterator[str]:
        return iter(self._ensure_loaded())

    def __len__(self) -> int:
        return len(self._ensure_loaded())

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and (key in self._ensure_loaded() or key in self._cache)

    def get(self, key: str, default: Any = None) -> Any:
        if key not in self._ensure_loaded() and key not in self._cache:
            return default
        return self._unpack_group(key)
