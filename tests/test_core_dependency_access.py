from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from blastradius.contract_scope_index import _build_rev_indexes, collect_contract_candidate_files
import pytest

from blastradius.lazy_graph_view import (
    add_extra_file_dependencies,
    build_file_dependency_index,
    compact_file_dependency_index,
    expand_file_dependency_index,
)
from blastradius.sqlite_errors import CacheCorruptionError


def test_file_dependency_index_preserves_direct_and_candidate_sources() -> None:
    node_ids = ["a", "b", "c"]
    node_rows = [["a", "src/a.py", 1, 1, "function", ""],
                 ["b", "src/b.py", 1, 1, "function", ""],
                 ["c", "src/c.py", 1, 1, "function", ""]]
    edge_rows = [[0, 1, "call", "direct", 2, "", "", "", False, 0],
                 [2, 1, "call", "via-import", 3, "", "", "", False, 1]]
    index = build_file_dependency_index(
        node_ids, node_rows, edge_rows,
        {"python:target": [[2, "call", "name-match-only", 4, "", "", False, 2]]},
        [],
    )
    assert index == {
        "direct": {"src/b.py": ["src/a.py", "src/c.py"]},
        "candidate": {"python:target": ["src/c.py"]},
    }


def test_file_dependency_index_includes_packed_extra_edges() -> None:
    index = {"direct": {"target.py": ["canonical.py"]}, "candidate": {}}
    add_extra_file_dependencies(
        index,
        [[4, ["extra.py", "symbol", 1, "target.py", "other", "call", "direct"]]],
    )
    assert index["direct"] == {"target.py": ["canonical.py", "extra.py"]}


def test_legacy_dependency_index_is_not_treated_as_complete() -> None:
    """Legacy snapshots must fall back rather than report zero dependencies."""
    from blastradius.graph import BlastGraph

    graph = object.__new__(BlastGraph)
    graph._lazy_snap = {
        "dependency_file_index": {"direct": {}, "candidate": {}},
        "dependency_file_index_version": 1,
    }
    graph._nx_graph = None
    graph._candidate_groups = {}
    graph._node_field = lambda *_args: ""  # type: ignore[method-assign]
    graph.iter_edges = lambda: iter([  # type: ignore[method-assign]
        (
            "src.py:a", "dst.py:b",
            {"source_file": "src.py", "target_file": "dst.py", "confidence": "direct"},
        )
    ])
    assert list(graph.iter_file_dependencies()) == [("src.py", "dst.py", "direct")]


def test_typescript_parser_subprocess_is_safe_under_concurrent_load() -> None:
    code = """
from concurrent.futures import ThreadPoolExecutor
from blastradius.ts_parser import parse_ts_tree
source = b'export const value: string = "ok";\\n' * 20
def parse(index):
    filepath = "fixture.tsx" if index % 2 else "fixture.ts"
    return parse_ts_tree(filepath, source).root_node.child_count
with ThreadPoolExecutor(max_workers=16) as pool:
    assert sum(pool.map(parse, range(2000))) > 0
"""
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr


def test_contract_scope_uses_persisted_index_without_loading_edges() -> None:
    class Resolution:
        edges: tuple[object, ...] = ()
        candidate_targets = {"python:target": [("Target", "src/b.py")]}
        _prebuilt_graph = {
            "dependency_file_index": {
                "direct": {"src/b.py": ["src/a.py"]},
                "candidate": {"python:target": ["src/c.py"]},
            }
        }

        def _lazy_raw_edges_loader(self) -> dict[str, object]:
            raise AssertionError("bounded scope lookup hydrated edge payload")

    resolution = Resolution()
    assert _build_rev_indexes(resolution) == (
        {"src/b.py": {"src/a.py"}},
        {"python:target": {"src/c.py"}},
    )
    assert collect_contract_candidate_files(
        {"src/b.py"}, {}, resolution, resolution, {"src/a.py", "src/b.py", "src/c.py"}
    ) == {"src/a.py", "src/b.py", "src/c.py"}


def test_dependency_index_compacts_paths_and_restores_deterministically() -> None:
    index = {
        "direct": {"pkg/target.py": ["pkg/z.py", "pkg/a.py"]},
        "candidate": {"python:target": ["external/source.py"]},
    }
    compact = compact_file_dependency_index(index, ["pkg/target.py", "pkg/a.py", "pkg/z.py"])
    assert compact["encoding"] == "file-ref-v1"
    assert compact["extra_file_table"] == ["external/source.py"]
    assert compact["direct"] == [[0, [1, 2]]]
    assert expand_file_dependency_index(
        compact, ["pkg/target.py", "pkg/a.py", "pkg/z.py"], []
    ) == {
        "direct": {"pkg/target.py": ["pkg/a.py", "pkg/z.py"]},
        "candidate": {"python:target": ["external/source.py"]},
    }


def test_dependency_index_missing_falls_back_and_corruption_is_rejected() -> None:
    legacy = {"direct": {"b.py": ["a.py"]}, "candidate": {}}
    assert expand_file_dependency_index(legacy, [], []) == legacy
    with pytest.raises(CacheCorruptionError):
        expand_file_dependency_index(
            {
                "encoding": "file-ref-v1", "extra_file_table": [],
                "direct": {"b.py": [9]}, "candidate": {},
            },
            ["b.py"],
            [],
        )


def test_incremental_vacuum_consumes_all_requested_pages() -> None:
    from blastradius.sqlite_cache import _reclaim_incremental_freelist

    with tempfile.TemporaryDirectory() as directory:
        conn = sqlite3.connect(str(Path(directory) / "reclaim.sqlite"))
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("VACUUM")
        conn.execute("CREATE TABLE payload (value BLOB NOT NULL)")
        conn.executemany(
            "INSERT INTO payload VALUES (?)", [(b"x" * 3000,) for _ in range(500)]
        )
        conn.commit()
        conn.execute("DELETE FROM payload")
        conn.commit()
        free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
        assert free_pages > 0

        _reclaim_incremental_freelist(conn, free_pages)
        conn.commit()

        assert int(conn.execute("PRAGMA freelist_count").fetchone()[0]) == 0
        assert int(conn.execute("PRAGMA page_count").fetchone()[0]) == 3
        conn.close()


def test_canonical_and_expanded_edge_counts_are_distinct() -> None:
    from blastradius.canonical_edges import pack_canonical_edges
    from blastradius.resolver import ResolvedEdge, ResolutionResult

    resolution = ResolutionResult(
        edges=[
            ResolvedEdge("a.py", "a", 1, "b.py", "b", "call", "direct"),
            ResolvedEdge(
                "c.py", "c", 2, "", "", "call", "name-match-only",
                candidate_group="python:b",
            ),
            ResolvedEdge("d.py", "d", 3, "e.py", "e", "call", "via-import"),
        ],
        reexport_aliases={},
    )
    prebuilt = {
        "file_table": [],
        "node_ids": ["a", "b", "c"],
        "node_rows": [
            ["a", "a.py", 1, 1, "function", ""],
            ["b", "b.py", 1, 1, "function", ""],
            ["c", "c.py", 1, 1, "function", ""],
        ],
        "edge_rows": [[0, 1, "call", "direct", 1, "", "", "", False, 0]],
        "candidate_sources": {
            "python:b": [[2, "call", "name-match-only", 2, "c.py", "", False, 1]],
        },
    }
    _payload, counts = pack_canonical_edges(
        resolution, prebuilt, lambda edge: [edge.source_file, edge.target_file]
    )

    assert counts == {
        "res_edge_count": 3,
        "edge_row_count": 1,
        "cand_source_count": 1,
        "extra_res_count": 1,
    }
