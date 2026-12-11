"""Regression checks for bounded alias lookup and compact fact persistence."""

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from blastradius.cache import load_cache, save_cache
from blastradius.indexer import parse_python_source
from blastradius.repo_contract_checks import _collect_import_aliases
from blastradius.resolver import ResolvedEdge


def test_alias_lookup_visits_edges_once() -> None:
    class OnceEdges:
        def __init__(self, edges: list[ResolvedEdge]) -> None:
            self.edges = edges
            self.visits = 0

        def __iter__(self) -> Iterator[ResolvedEdge]:
            self.visits += 1
            assert self.visits == 1
            return iter(self.edges)

    facts = {}
    edges = []
    for number in range(600):
        file = f"package{number}/consumer.py"
        source = "from external import get as local_get\n"
        facts[file] = parse_python_source(file, source, source.splitlines())
        edges.append(ResolvedEdge(file, "consumer", 1, "provider.py", "provider.get",
                                  "call", "name-match-only"))
    result = _collect_import_aliases(facts, SimpleNamespace(edges=OnceEdges(edges)))
    assert len(result) == 600
    assert all(value["local_get"] == ("provider.py", "get") for value in result.values())


def test_compact_cache_roundtrip_and_corruption(tmp_path: Path) -> None:
    entries = {
        f"package{number}/module.py": {"hash": str(number), "facts": {"calls": ["get"] * 100}}
        for number in range(600)
    }
    assert save_cache(tmp_path, entries)
    path = tmp_path / ".blastradius" / "cache.json"
    original = path.read_bytes()
    assert len(original) < 20_000
    assert load_cache(tmp_path) == entries
    assert save_cache(tmp_path, entries)
    assert path.read_bytes() == original
    path.write_text('{"_version":11,"encoding":"zlib-base64","payload":"broken"}')
    assert load_cache(tmp_path) == {}


def test_grouped_candidates_equal_expanded_graph() -> None:
    from dataclasses import replace

    from blastradius.graph import build_graph
    from blastradius.resolver import resolve_references

    facts = {}
    for number in range(12):
        file = f"package{number}/module.py"
        source = "def get():\n    return 1\ndef run(obj):\n    return obj.get()\n"
        facts[file] = parse_python_source(file, source, source.splitlines())
    resolution = resolve_references(facts)
    expanded = []
    for edge in resolution.edges:
        if not edge.candidate_group:
            expanded.append(edge)
            continue
        for name, file in resolution.candidate_targets[edge.candidate_group]:
            expanded.append(replace(edge, target_name=name, target_file=file, candidate_group=""))
    reference = replace(resolution, edges=expanded, candidate_targets={})
    actual_graph = build_graph(resolution, facts)
    reference_graph = build_graph(reference, facts)
    assert _collect_import_aliases(facts, resolution) == _collect_import_aliases(facts, reference)
    for number in range(12):
        symbol = f"package{number}.module.get"
        assert actual_graph.get_callers(symbol) == reference_graph.get_callers(symbol)
        assert actual_graph.get_reverse_dependencies(symbol) == (
            reference_graph.get_reverse_dependencies(symbol)
        )
    assert actual_graph.high_fan_in_files() == reference_graph.high_fan_in_files()


def test_mixed_repo_cold_disk_warm_and_readonly(tmp_path: Path) -> None:
    from time import perf_counter

    from blastradius import snapshot_service as snapshots
    from blastradius.repo_contract_checks import run_repo_contract_checks
    from blastradius.server import run_get_blast_radius

    for number in range(300):
        package = tmp_path / f"package{number}"
        package.mkdir()
        (package / "module.py").write_text(
            "def get():\n    return 1\ndef run(obj):\n    return obj.get()\n",
            encoding="utf-8",
        )
        (package / "module.ts").write_text(
            "export function get() { return 1; }\n"
            "export function run(obj: any) { return obj.get(); }\n", encoding="utf-8",
        )
    start = perf_counter()
    cold_check = run_repo_contract_checks(tmp_path, changed_files=set())
    cold, _, _ = snapshots.ensure_graph_state(tmp_path)
    cold_time = perf_counter() - start
    assert len(cold._file_facts) == 600
    assert len(cold.resolution.edges) < 6000
    assert cold.edge_count < 6000
    cold_blast = run_get_blast_radius("package0/module.py", 1, repo_path=str(tmp_path))
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    start = perf_counter()
    warm_check = run_repo_contract_checks(tmp_path, changed_files=set())
    warm, _, _ = snapshots.ensure_graph_state(tmp_path)
    warm_time = perf_counter() - start
    assert warm_time < cold_time
    assert (tmp_path / ".blastradius" / "cache.json").stat().st_size < 1_000_000
    assert warm_check == cold_check
    assert run_get_blast_radius("package0/module.py", 1, repo_path=str(tmp_path)) == cold_blast
    assert warm.get_callers("package0.module.get") == cold.get_callers("package0.module.get")
    before = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    readonly, _, _ = snapshots.ensure_graph_state(tmp_path, persist_cache=False)
    assert readonly.get_callers("package0.module.get") == cold.get_callers("package0.module.get")
    after = {p.relative_to(tmp_path): p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    assert before == after


@pytest.mark.parametrize("config,first,second", [
    ("tsconfig.json", '{"compilerOptions":{}}', '{"compilerOptions":{"baseUrl":"."}}'),
    ("pyproject.toml", '[project]\nname="first"\n', '[project]\nname="second"\n'),
    ("next.config.js", "module.exports = {};", "module.exports = { trailingSlash: true };")
])
def test_config_only_edit_invalidates_snapshot(
    tmp_path: Path, config: str, first: str, second: str,
) -> None:
    from blastradius.snapshot_service import ensure_graph_state

    (tmp_path / "source.py").write_text("def get():\n    return 1\n", encoding="utf-8")
    path = tmp_path / config
    path.write_text(first, encoding="utf-8")
    before, _, _ = ensure_graph_state(tmp_path)
    path.write_text(second, encoding="utf-8")
    warm, _, _ = ensure_graph_state(tmp_path)
    cold, _, _ = ensure_graph_state(tmp_path, persist_cache=False)
    assert warm is not before
    assert warm._file_facts == cold._file_facts
    assert warm.get_callers("source.get") == cold.get_callers("source.get")
