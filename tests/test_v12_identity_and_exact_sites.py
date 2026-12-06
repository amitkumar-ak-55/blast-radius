"""v1.2.0 identity, exact call-site, and final-budget regression tests."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from blastradius.blast import compute_blast_radius, get_symbol_callers_result
from blastradius.coverage_map import merge_runtime_coverage_tests
from blastradius.graph import BlastGraph, TestFileInfo as _TestFileInfo
from blastradius.indexer import FileFacts, index_repo
from blastradius.resolver import resolve_references
from blastradius.response_budget import estimate_tokens
from blastradius.server import _graph_cache, run_get_blast_radius


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _graph_for(root: Path) -> tuple[BlastGraph, dict[str, FileFacts]]:
    facts = index_repo(root)
    resolution = resolve_references(facts, root)
    return BlastGraph(resolution, facts), facts


def _encode_numbits(lines: list[int]) -> bytes:
    if not lines:
        return b""
    max_line = max(lines)
    buf = bytearray((max_line // 8) + 1)
    for line in lines:
        buf[line // 8] |= 1 << (line % 8)
    return bytes(buf)


def _collision_repo(root: Path) -> None:
    _write(root / "pkg" / "__init__.py", "def work() -> int:\n    return 1\n")
    _write(root / "pkg.py", "def work() -> int:\n    return 2\n")
    _write(root / "use.py", "def run() -> int:\n    return work()\n")


def test_collision_grouping_is_lossless_and_insertion_order_independent(
    tmp_path: Path,
) -> None:
    """Duplicate display names get file-qualified groups regardless of fact order."""
    _collision_repo(tmp_path)
    graph, facts = _graph_for(tmp_path)
    result = get_symbol_callers_result("work", graph)

    assert result["ambiguous"] is True
    assert [item["file"] for item in result["definitions"]] == [
        "pkg.py",
        "pkg/__init__.py",
    ]
    assert set(result["grouped_callers"]) == {
        "pkg.py::pkg.work",
        "pkg/__init__.py::pkg.work",
    }
    assert all(
        caller["definition"].startswith(("pkg.py::", "pkg/__init__.py::"))
        for caller in result["callers"]
    )

    reversed_facts = dict(reversed(list(facts.items())))
    reversed_graph = BlastGraph(
        resolve_references(reversed_facts, tmp_path), reversed_facts
    )
    assert get_symbol_callers_result("work", reversed_graph) == result


def test_layer1_sites_keep_exact_call_lines_apart_from_definition_line(
    tmp_path: Path,
) -> None:
    """Each confirmed Layer-1 call site is preserved on affected[].sites."""
    _write(tmp_path / "core.py", "def work(x: int) -> int:\n    return x\n")
    _write(
        tmp_path / "use.py",
        "from core import work\n"
        "def alpha() -> int:\n"
        "    a = work(1)\n"
        "    b = work(2)\n"
        "    return a + b\n",
    )
    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)

    result = compute_blast_radius(
        "core.py", 1, graph, repo_root=tmp_path, file_facts=facts
    )
    entry = next(item for item in result["affected"] if item["file"] == "use.py")

    assert entry["line"] == 2
    assert entry["sites"] == [
        {"confidence": "direct", "depth": 1, "edge_type": "call", "line": 3},
        {"confidence": "direct", "depth": 1, "edge_type": "call", "line": 4},
    ]
    assert result["omitted_direct_sites"] == 0


def test_cap_omits_layer1_sites_without_layer2_grouping(tmp_path: Path) -> None:
    """Layer-1 overflow is counted in omitted_direct_sites, never in layer_2_modules."""
    _write(tmp_path / "core.py", "def work(x: int) -> int:\n    return x\n")
    _write(
        tmp_path / "one" / "use.py",
        "from core import work\n"
        "def first() -> int:\n"
        "    return work(1) + work(2)\n",
    )
    _write(
        tmp_path / "two" / "use.py",
        "from core import work\n"
        "def second() -> int:\n"
        "    return work(3)\n",
    )
    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)

    result = compute_blast_radius(
        "core.py", 1, graph, cap=1, repo_root=tmp_path, file_facts=facts
    )

    assert len(result["affected"]) == 1
    assert result["layer_2_modules"] == []
    assert result["omitted_direct_sites"] == 1
    assert result["truncated"] is True


def _many_callers_repo(root: Path, count: int = 12) -> None:
    _write(root / "pyproject.toml", '[project]\nname = "tiny"\n')
    _write(root / "core.py", "def work(x: int) -> int:\n    return x\n")
    lines = ["from core import work", ""]
    for index in range(count):
        lines.extend(
            [
                f"def caller_{index}() -> int:",
                f"    first_{index} = work({index})",
                f"    second_{index} = work({index + 1})",
                f"    return first_{index} + second_{index}",
                "",
            ]
        )
    _write(root / "use.py", "\n".join(lines))


def test_max_tokens_150_returns_a_bounded_minimum_envelope(tmp_path: Path) -> None:
    """A tiny token budget still returns a deterministic, bounded response."""
    _many_callers_repo(tmp_path)

    _graph_cache.clear()
    result = run_get_blast_radius("core.py", 1, repo_path=str(tmp_path), max_tokens=150)

    packed_sites = sum(
        len(item.get("sites", [])) for item in result["affected"]
    )
    assert estimate_tokens(result) <= 150
    assert result["truncated"] is True
    assert result["total_affected"] == 12
    assert result["omitted_direct_sites"] + packed_sites == 24
    assert result["risk_score"] is not None
    assert result["risk_level"] is not None


def test_sites_dropped_from_kept_entries_are_counted_as_omitted(tmp_path: Path) -> None:
    """Keeping an affected entry without its sites never loses the site count."""
    _many_callers_repo(tmp_path)

    _graph_cache.clear()
    result = run_get_blast_radius("core.py", 1, repo_path=str(tmp_path), max_tokens=400)

    packed_sites = sum(len(item.get("sites", [])) for item in result["affected"])
    assert estimate_tokens(result) <= 400
    assert len(result["affected"]) == 12
    assert any("sites" not in item for item in result["affected"])
    assert result["omitted_direct_sites"] > 0
    assert packed_sites + result["omitted_direct_sites"] == 24
    assert result["truncated"] is True


def test_warm_and_cold_graphs_merge_coverage_by_exact_file(tmp_path: Path) -> None:
    """Coverage merges are file-exact and identical across warm and cold graphs."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "cov"\n')
    source_a = tmp_path / "a" / "core.py"
    source_b = tmp_path / "b" / "core.py"
    _write(source_a, "def work(x: int) -> int:\n    return x\n")
    _write(source_b, "def work(x: int) -> int:\n    return x\n")
    _write(tmp_path / "tests" / "test_a.py", "def test_work() -> None:\n    assert True\n")

    cov_db = tmp_path / ".coverage"
    conn = sqlite3.connect(str(cov_db))
    conn.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
    conn.execute("CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)")
    conn.execute(
        "CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)"
    )
    conn.execute("INSERT INTO file (id, path) VALUES (1, ?)", (str(source_a),))
    conn.execute(
        "INSERT INTO context (id, context) VALUES (1, ?)",
        ("tests/test_a.py::test_work|run",),
    )
    conn.execute(
        "INSERT INTO line_bits (file_id, context_id, numbits) VALUES (1, 1, ?)",
        (_encode_numbits([1, 2]),),
    )
    conn.commit()
    conn.close()

    now = time.time()
    os.utime(source_a, (now - 10, now - 10))
    os.utime(source_b, (now - 10, now - 10))
    os.utime(cov_db, (now, now))

    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)

    cold = compute_blast_radius(
        "a/core.py", 1, graph, repo_root=tmp_path, file_facts=facts
    )
    warm = compute_blast_radius(
        "a/core.py", 1, graph, repo_root=tmp_path, file_facts=facts
    )
    assert warm == cold

    assert any(
        item["file"] == "tests/test_a.py" and item["source"] == "runtime_coverage"
        for item in cold["test_files"]
    )

    other = compute_blast_radius(
        "b/core.py", 1, graph, repo_root=tmp_path, file_facts=facts
    )
    assert all(item["file"] != "tests/test_a.py" for item in other["test_files"])

    rebuilt_facts = index_repo(tmp_path)
    rebuilt = BlastGraph(
        resolve_references(rebuilt_facts, tmp_path), rebuilt_facts
    )
    cold_rebuilt = compute_blast_radius(
        "a/core.py", 1, rebuilt, repo_root=tmp_path, file_facts=rebuilt_facts
    )
    assert cold_rebuilt == cold


def test_coverage_merge_keeps_short_reference_names_for_canonical_keys(
    tmp_path: Path,
) -> None:
    """Canonical coverage keys never leak into test_files[].references."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "cov"\n')
    source = tmp_path / "core.py"
    _write(source, "def work(x: int) -> int:\n    return x\n")
    _write(tmp_path / "tests" / "test_core.py", "def test_work() -> None:\n    pass\n")

    cov_db = tmp_path / ".coverage"
    conn = sqlite3.connect(str(cov_db))
    conn.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
    conn.execute("CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)")
    conn.execute(
        "CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)"
    )
    conn.execute("INSERT INTO file (id, path) VALUES (1, ?)", (str(source),))
    conn.execute(
        "INSERT INTO context (id, context) VALUES (1, ?)",
        ("tests/test_core.py::test_work|run",),
    )
    conn.execute(
        "INSERT INTO line_bits (file_id, context_id, numbits) VALUES (1, 1, ?)",
        (_encode_numbits([1, 2]),),
    )
    conn.commit()
    conn.close()

    now = time.time()
    os.utime(source, (now - 10, now - 10))
    os.utime(cov_db, (now, now))

    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)
    merged = merge_runtime_coverage_tests(
        tmp_path,
        facts,
        ["core.work"],
        [],
        [
            _TestFileInfo(
                file="tests/test_core.py", references=[], confidence="direct"
            )
        ],
        graph=graph,
    )

    entry = next(item for item in merged if item.file == "tests/test_core.py")
    assert entry.references == ["work"]
