"""Lazy candidate-source, split-edge hydration, and indexed adjacency for BlastGraph."""

from __future__ import annotations

from array import array
from collections.abc import Callable, Iterator, Mapping, Sequence
import gc
import sys
from typing import Any

from blastradius.sqlite_errors import CacheCorruptionError


class ColumnarEdgeTable(Sequence[tuple[Any, ...]]):
    """Memory-compact columnar store for ``edge_rows`` (4 bytes/int via array('I'))."""

    def __init__(self, raw_edges: list[Any]) -> None:
        n = len(raw_edges)
        self._src = array("I")
        self._dst = array("I")
        self._etype_id = array("H")
        self._conf_id = array("B")
        self._line = array("i")
        self._sf_is_str = array("B")
        self._sf_idx = array("i")
        self._tf_is_str = array("B")
        self._tf_idx = array("i")
        self._snip_idx = array("I") if n <= 50_000 else None
        self._is_mock = array("B")
        self._order = array("i")

        etypes: list[str] = []
        etype_map: dict[str, int] = {}
        confs: list[str] = []
        conf_map: dict[str, int] = {}
        strs: list[str] = [""]
        str_map: dict[str, int] = {"": 0}
        snips: list[str] = [""]
        snip_map: dict[str, int] = {"": 0}

        def _intern_tbl(val: str, tbl: list[str], mp: dict[str, int]) -> int:
            idx = mp.get(val)
            if idx is None:
                idx = len(tbl)
                tbl.append(val)
                mp[val] = idx
            return idx

        for erow in raw_edges:
            if not isinstance(erow, (list, tuple)) or len(erow) < 10:
                raise CacheCorruptionError("corrupt graph edge row")
            self._src.append(int(erow[0]))
            self._dst.append(int(erow[1]))
            self._etype_id.append(_intern_tbl(sys.intern(str(erow[2])), etypes, etype_map))
            self._conf_id.append(_intern_tbl(sys.intern(str(erow[3])), confs, conf_map))
            self._line.append(int(erow[4]))
            sf = erow[5]
            if isinstance(sf, str):
                self._sf_is_str.append(1)
                self._sf_idx.append(_intern_tbl(sf, strs, str_map))
            else:
                self._sf_is_str.append(0)
                self._sf_idx.append(int(sf))
            tf = erow[6]
            if isinstance(tf, str):
                self._tf_is_str.append(1)
                self._tf_idx.append(_intern_tbl(tf, strs, str_map))
            else:
                self._tf_is_str.append(0)
                self._tf_idx.append(int(tf))
            if self._snip_idx is not None:
                sn = str(erow[7]) if erow[7] else ""
                if len(sn) <= 80:
                    self._snip_idx.append(_intern_tbl(sn, snips, snip_map))
                else:
                    idx = len(snips)
                    snips.append(sn)
                    self._snip_idx.append(idx)
            self._is_mock.append(1 if erow[8] else 0)
            self._order.append(int(erow[9]))

        self._etypes = tuple(etypes)
        self._confs = tuple(confs)
        self._strs = tuple(strs)
        self._snips = tuple(snips)
        self._len = n

    def __len__(self) -> int:
        return self._len

    def __getitem__(self, pos: int | slice) -> Any:  # type: ignore[override]
        if isinstance(pos, slice):
            return [self[i] for i in range(*pos.indices(self._len))]
        sf: int | str = (
            self._strs[self._sf_idx[pos]] if self._sf_is_str[pos] else self._sf_idx[pos]
        )
        tf: int | str = (
            self._strs[self._tf_idx[pos]] if self._tf_is_str[pos] else self._tf_idx[pos]
        )
        return (
            self._src[pos],
            self._dst[pos],
            self._etypes[self._etype_id[pos]],
            self._confs[self._conf_id[pos]],
            self._line[pos],
            sf,
            tf,
            self._snips[self._snip_idx[pos]] if self._snip_idx is not None else "",
            bool(self._is_mock[pos]),
            self._order[pos],
        )


def ensure_snap_edges_loaded(snap: dict[str, Any]) -> None:
    """Hydrate canonical ``edge_rows`` and ``candidate_sources``, raising on corruption."""
    if "edge_rows" in snap:
        if "candidate_sources" not in snap or not isinstance(
            snap["edge_rows"], (list, ColumnarEdgeTable)
        ):
            raise CacheCorruptionError("corrupt in-memory graph edge payload")
        return
    loader = snap.get("_lazy_edges_loader")
    if not callable(loader):
        raise CacheCorruptionError("missing graph edge loader")
    ge_data = loader()
    if (
        not isinstance(ge_data, dict)
        or not isinstance(ge_data.get("edge_rows"), list)
        or not isinstance(ge_data.get("candidate_sources"), dict)
    ):
        raise CacheCorruptionError("missing or corrupt graph edge payload")
    snap["file_table"] = [sys.intern(str(f)) for f in ge_data.get("file_table", [])]
    raw_edges = ge_data["edge_rows"]
    snap["edge_rows"] = ColumnarEdgeTable(raw_edges)
    raw_edges.clear()
    snap["candidate_sources"] = ge_data["candidate_sources"]
    snap.pop("_lazy_edges_loader", None)
    del ge_data
    gc.collect()


def node_row_to_dict(nid: str, row: list[Any]) -> dict[str, Any]:
    """Convert one compact ``node_rows`` entry into a full node attribute dict."""
    rlen = len(row)
    return {
        "display_name": str(row[0]),
        "key": nid,
        "file": str(row[1]),
        "line_start": int(row[2]),
        "line_end": int(row[3]),
        "kind": str(row[4]),
        "signature": str(row[5]),
        "docstring": str(row[6]) if rlen > 6 else "",
        "decorators": row[7] if rlen > 7 else [],
        "parameter_annotations": row[8] if rlen > 8 else {},
        "return_annotation": str(row[9]) if rlen > 9 else "",
        "base_classes": row[10] if rlen > 10 else [],
    }


def _resolve_file(val: Any, node_file: str, ftbl: list[str] | None) -> str:
    if val == "":
        return node_file
    if isinstance(val, int) and ftbl is not None:
        return ftbl[val]
    return str(val)


def edge_row_to_pair(
    erow: list[Any],
    node_ids: list[str],
    node_rows: list[list[Any]],
    ftbl: list[str] | None,
) -> tuple[str, str, dict[str, Any]]:
    """Convert one compact ``edge_rows`` entry into ``(src_id, dst_id, attrs)``."""
    s_idx = int(erow[0])
    d_idx = int(erow[1])
    src_id = node_ids[s_idx]
    dst_id = node_ids[d_idx]
    sf = _resolve_file(erow[5], str(node_rows[s_idx][1]), ftbl)
    tf = _resolve_file(erow[6], str(node_rows[d_idx][1]), ftbl)
    return (
        src_id,
        dst_id,
        {
            "edge_type": str(erow[2]),
            "confidence": str(erow[3]),
            "source_line": int(erow[4]),
            "source_file": sf,
            "target_file": tf,
            "snippet": str(erow[7]),
            "is_mock": bool(erow[8]),
            "source_key": src_id,
            "target_key": dst_id,
            "_order": int(erow[9]),
        },
    )


def build_file_dependency_index(
    node_ids: list[str],
    node_rows: list[list[Any]],
    edge_rows: list[list[Any]],
    candidate_sources: dict[str, list[list[Any]]],
    file_table: list[str] | None,
) -> dict[str, dict[str, list[str]]]:
    """Build compact file-level reverse indexes from canonical rows."""
    direct: dict[str, set[str]] = {}
    candidates: dict[str, set[str]] = {}
    files = file_table or []
    for row in edge_rows:
        if len(row) < 10:
            raise CacheCorruptionError("corrupt edge row")
        s_idx, d_idx = int(row[0]), int(row[1])
        if not (0 <= s_idx < len(node_rows) and 0 <= d_idx < len(node_rows)):
            raise CacheCorruptionError("edge node index out of range")
        source = _resolve_file(row[5], str(node_rows[s_idx][1]), files)
        target = _resolve_file(row[6], str(node_rows[d_idx][1]), files)
        if target:
            direct.setdefault(target, set()).add(source)
    for group, items in candidate_sources.items():
        target_sources = candidates.setdefault(str(group), set())
        for item in items:
            if len(item) < 8:
                raise CacheCorruptionError("corrupt candidate source row")
            s_idx = int(item[0])
            if not 0 <= s_idx < len(node_ids):
                raise CacheCorruptionError("candidate source node index out of range")
            target_sources.add(_resolve_file(item[4], str(node_rows[s_idx][1]), files))
    return {
        "direct": {key: sorted(value) for key, value in sorted(direct.items())},
        "candidate": {key: sorted(value) for key, value in sorted(candidates.items())},
    }


def add_extra_file_dependencies(
    index: dict[str, dict[str, list[str]]], extra_res_edges: list[list[Any]]
) -> None:
    """Add file-level dependencies represented only by packed resolver edges."""
    direct = index.setdefault("direct", {})
    for item in extra_res_edges:
        if len(item) < 2 or not isinstance(item[1], list):
            raise CacheCorruptionError("corrupt extra resolver edge")
        packed = item[1]
        if len(packed) < 4:
            raise CacheCorruptionError("truncated extra resolver edge")
        source_file, target_file = str(packed[0]), str(packed[3])
        if source_file and target_file:
            direct.setdefault(target_file, []).append(source_file)
    for target, sources in direct.items():
        direct[target] = sorted(set(sources))


def compact_file_dependency_index(
    index: dict[str, dict[str, list[str]]], node_file_table: list[str]
) -> dict[str, Any]:
    """Encode file-level dependency paths as references to the persisted file table."""
    known = {path: pos for pos, path in enumerate(node_file_table)}
    extra_paths = sorted(
        {
            path
            for groups in index.values()
            for paths in groups.values()
            for path in paths
            if path not in known
        }
    )
    extra = {path: len(node_file_table) + pos for pos, path in enumerate(extra_paths)}

    def encode(groups: dict[str, list[str]]) -> dict[str, list[int]]:
        return {
            key: [known[path] if path in known else extra[path] for path in sorted(paths)]
            for key, paths in sorted(groups.items())
        }

    def encode_direct(groups: dict[str, list[str]]) -> list[list[Any]]:
        return [
            [known[path] if path in known else extra[path], encode({"_": paths})["_"]]
            for path, paths in sorted(groups.items())
        ]

    return {
        "encoding": "file-ref-v1",
        "extra_file_table": extra_paths,
        "direct": encode_direct(index.get("direct", {})),
        "candidate": encode(index.get("candidate", {})),
    }


def expand_file_dependency_index(
    index: dict[str, Any], node_file_table: list[str], node_rows: list[list[Any]]
) -> dict[str, dict[str, list[str]]] | None:
    """Decode the compact dependency index, returning ``None`` for unknown formats."""
    if index.get("encoding") != "file-ref-v1":
        if isinstance(index.get("direct"), dict) and isinstance(index.get("candidate"), dict):
            return index  # type: ignore[return-value]
        return None
    extra = index.get("extra_file_table")
    direct = index.get("direct")
    candidate = index.get("candidate")
    if not isinstance(extra, list) or not isinstance(candidate, dict):
        raise CacheCorruptionError("corrupt dependency file index")
    if not isinstance(direct, (dict, list)):
        raise CacheCorruptionError("corrupt dependency file index")
    files = list(node_file_table)
    files.extend(str(path) for path in extra)
    if not node_file_table:
        files = []
        seen: set[str] = set()
        for row in node_rows:
            if len(row) > 1 and (path := str(row[1])) not in seen:
                seen.add(path)
                files.append(path)
        files.extend(str(path) for path in extra)

    def decode(groups: dict[Any, Any] | list[Any]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        entries = groups.items() if isinstance(groups, dict) else groups
        for entry in entries:
            if isinstance(groups, dict):
                key, refs = entry
                key_ref = None
            else:
                if not isinstance(entry, list) or len(entry) != 2:
                    raise CacheCorruptionError("corrupt dependency file index row")
                key_ref, refs = entry
                key = key_ref
            if not isinstance(refs, list):
                raise CacheCorruptionError("corrupt dependency file index row")
            if key_ref is not None:
                if not isinstance(key_ref, int) or not 0 <= key_ref < len(files):
                    raise CacheCorruptionError("dependency file index key out of range")
                key = files[key_ref]
            paths: list[str] = []
            for ref in refs:
                if not isinstance(ref, int) or not 0 <= ref < len(files):
                    raise CacheCorruptionError("dependency file index reference out of range")
                paths.append(files[ref])
            out[str(key)] = sorted(set(paths))
        return out

    return {"direct": decode(direct), "candidate": decode(candidate)}


_SnapEdgeContext = tuple[
    dict[int, list[int]],
    list[list[Any]],
    list[str],
    list[list[Any]],
    list[str] | None,
    dict[str, int],
]


class IndexedSnapView:
    """Zero-NetworkX indexed adjacency and node lookup over a prebuilt snapshot."""

    def __init__(self, snap: dict[str, Any], node_idx: dict[str, int]) -> None:
        self._snap = snap
        self.node_ids: list[str] = snap["node_ids"]
        self.node_rows: list[list[Any]] = snap["node_rows"]
        self.node_idx = node_idx
        self._in_adj: dict[int, list[int]] | None = None

    def _ensure_adj(self) -> dict[int, list[int]]:
        if self._in_adj is not None:
            return self._in_adj
        from blastradius.performance_trace import TRACE

        with TRACE.stage("adjacency_construction"):
            ensure_snap_edges_loaded(self._snap)
        adj: dict[int, list[int]] = {}
        n_nodes = len(self.node_ids)
        for pos, erow in enumerate(self._snap["edge_rows"]):
            if not isinstance(erow, (list, tuple)) or len(erow) < 10:
                raise CacheCorruptionError("corrupt edge row")
            s_idx, d_idx = int(erow[0]), int(erow[1])
            if not (0 <= s_idx < n_nodes and 0 <= d_idx < n_nodes):
                raise CacheCorruptionError("edge node index out of range")
            adj.setdefault(d_idx, []).append(pos)
        TRACE.add_counts(adjacency_edge_rows=len(self._snap["edge_rows"]))
        self._in_adj = adj
        return adj

    def has_node(self, nid: str) -> bool:
        return nid in self.node_idx

    def node_field(self, nid: str, col: int, default: Any = "") -> Any:
        idx = self.node_idx.get(nid)
        return self.node_rows[idx][col] if idx is not None else default

    def node_attrs(self, nid: str) -> dict[str, Any] | None:
        idx = self.node_idx.get(nid)
        if idx is None:
            return None
        return node_row_to_dict(nid, self.node_rows[idx])

    def has_incoming(self, nid: str) -> bool:
        idx = self.node_idx.get(nid)
        if idx is None:
            return False
        return idx in self._ensure_adj()

    def incoming_edges(self, nid: str) -> list[tuple[str, dict[str, Any]]]:
        idx = self.node_idx.get(nid)
        if idx is None:
            return []
        adj = self._ensure_adj()
        positions = adj.get(idx)
        if not positions:
            return []
        edge_rows = self._snap["edge_rows"]
        ftbl: list[str] | None = self._snap.get("file_table")
        out: list[tuple[str, dict[str, Any]]] = []
        for pos in positions:
            src_id, _dst_id, attrs = edge_row_to_pair(
                edge_rows[pos], self.node_ids, self.node_rows, ftbl
            )
            out.append((src_id, attrs))
        return out

    def incoming_context(self) -> _SnapEdgeContext:
        """Initialize adjacency once and return immutable lookup tables for one traversal."""
        adj = self._ensure_adj()
        return (
            adj,
            self._snap["edge_rows"],
            self.node_ids,
            self.node_rows,
            self._snap.get("file_table"),
            self.node_idx,
        )

    def incoming_edge_tuples_ctx(
        self, nid: str, ctx: _SnapEdgeContext
    ) -> list[tuple[str, str, str, int, str, bool, int]]:
        """Return incoming edge tuples using a pre-initialized traversal context."""
        adj, edge_rows, nids, nrows, ftbl, node_idx = ctx
        idx = node_idx.get(nid)
        if idx is None:
            return []
        positions = adj.get(idx)
        if not positions:
            return []
        out: list[tuple[str, str, str, int, str, bool, int]] = []
        for pos in positions:
            erow = edge_rows[pos]
            s_idx = int(erow[0])
            sf = _resolve_file(erow[5], str(nrows[s_idx][1]), ftbl)
            out.append((
                nids[s_idx],
                str(erow[2]),
                str(erow[3]),
                int(erow[4]),
                sf,
                bool(erow[8]),
                int(erow[9]),
            ))
        return out

    def incoming_edge_tuples(
        self, nid: str
    ) -> list[tuple[str, str, str, int, str, bool, int]]:
        """Return ``(src_id, etype, conf, line, source_file, is_mock, order)`` without dicts."""
        return self.incoming_edge_tuples_ctx(nid, self.incoming_context())

    def incoming_test_edges_ctx(
        self, nid: str, is_test_fn: Callable[[str], bool], ctx: _SnapEdgeContext
    ) -> list[tuple[str, dict[str, Any]]]:
        """Return incoming test edges using a pre-initialized traversal context."""
        adj, edge_rows, nids, nrows, ftbl, node_idx = ctx
        idx = node_idx.get(nid)
        if idx is None:
            return []
        positions = adj.get(idx)
        if not positions:
            return []
        out: list[tuple[str, dict[str, Any]]] = []
        for pos in positions:
            erow = edge_rows[pos]
            s_idx = int(erow[0])
            sf = _resolve_file(erow[5], str(nrows[s_idx][1]), ftbl)
            if sf and is_test_fn(sf):
                src_id, _dst_id, attrs = edge_row_to_pair(erow, nids, nrows, ftbl)
                out.append((src_id, attrs))
        return out

    def incoming_test_edges(
        self, nid: str, is_test_fn: Callable[[str], bool]
    ) -> list[tuple[str, dict[str, Any]]]:
        return self.incoming_test_edges_ctx(nid, is_test_fn, self.incoming_context())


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
            if not (0 <= val < len(self._files)):
                raise CacheCorruptionError("candidate source file index out of range")
            return self._files[val]
        return str(val)

    def _unpack_group(self, group: str) -> list[tuple[str, dict[str, Any]]]:
        cached = self._cache.get(group)
        if cached is not None:
            return cached
        items = self._ensure_loaded().get(group, [])
        n_nodes = len(self._node_ids)
        for item in items:
            if not isinstance(item, list) or len(item) < 8 or not (0 <= int(item[0]) < n_nodes):
                raise CacheCorruptionError("corrupt candidate source entry")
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
