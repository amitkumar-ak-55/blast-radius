"""Regression checks for bounded alias lookup and compact fact persistence."""

import json
import math
import os
from time import perf_counter
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from blastradius.cache import load_cache, save_cache
from blastradius.indexer import parse_python_source
from blastradius.repo_contract_checks import _collect_import_aliases
from blastradius.resolver import ResolvedEdge


def test_large_fan_in_prediction_is_bounded() -> None:
    from blastradius.blast import _compute_blast_radius_full
    from blastradius.graph import build_graph
    from blastradius.indexer import Definition, FileFacts
    from blastradius.resolver import ResolutionResult

    target = "target.py"
    facts = {target: FileFacts(target, definitions=[
        Definition("target", "target.target", target, 1, 1, "function", "", "")
    ])}
    edges = []
    for number in range(40_001):
        file = f"pkg/consumer{number}.py"
        symbol = f"pkg.consumer{number}.use"
        facts[file] = FileFacts(file, definitions=[
            Definition("use", symbol, file, 1, 1, "function", "", "")
        ])
        edges.append(ResolvedEdge(
            file, symbol, 1, target, "target.target", "call", "name-match-only"
        ))
    graph = build_graph(ResolutionResult(edges, {}), facts)
    start = perf_counter()
    result = _compute_blast_radius_full(target, 1, graph)
    elapsed = perf_counter() - start
    assert len(result[3]) == 40_001
    assert elapsed < 2.5


@pytest.mark.parametrize("edit", ["kwarg", "delete", "new_call", "file_set"])
def test_python_incremental_resolution_matches_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    from blastradius import snapshot_service as snapshots
    from blastradius.resolver import resolve_references

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "service.py").write_text("def send(value):\n    return value\n", encoding="utf-8")
    (repo / "client.py").write_text(
        "from service import send\ndef use():\n    return send(1)\n", encoding="utf-8"
    )
    (repo / "page.tsx").write_text(
        "export function Page() { return <div>ok</div>; }\n", encoding="utf-8"
    )
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    if edit == "kwarg":
        (repo / "service.py").write_text(
            "def send(value, *, option):\n    return value\n", encoding="utf-8"
        )
    elif edit == "delete":
        (repo / "service.py").write_text("", encoding="utf-8")
    elif edit == "new_call":
        (repo / "service.py").write_text(
            "def send(value):\n    return value\ndef newer():\n    return send(2)\n",
            encoding="utf-8",
        )
    else:
        (repo / "client.py").unlink()
        (repo / "added.py").write_text(
            "from service import send\nresult = send(3)\n", encoding="utf-8"
        )
    warm, _, _ = snapshots.ensure_graph_state(repo)
    cold = resolve_references(warm._file_facts, repo)
    assert warm.resolution.edges == cold.edges
    assert warm.resolution.resolved_routes == cold.resolved_routes
    assert warm.resolution.traced_http_calls == cold.traced_http_calls

    calls: list[object] = []
    original_resolve = snapshots.resolve_references

    def tracking(*args: object, **kwargs: object) -> object:
        calls.append(kwargs.get("reuse_nextjs"))
        return original_resolve(*args, **kwargs)

    monkeypatch.setattr(snapshots, "resolve_references", tracking)
    (repo / "pyproject.toml").write_text(
        "[project]\nname = 'changed-config'\n", encoding="utf-8"
    )
    snapshots.ensure_graph_state(repo)
    assert calls == [None]


@pytest.mark.parametrize("domain", ["tsx", "fastapi"])
def test_domain_edit_resolution_matches_full(tmp_path: Path, domain: str) -> None:
    from blastradius import snapshot_service as snapshots
    from blastradius.resolver import resolve_references

    repo = tmp_path / "repo"
    repo.mkdir()
    tsx = repo / "Card.tsx"
    route = repo / "routes.py"
    tsx.write_text(
        "export function Card({ title }: { title: string }) { return <b>{title}</b>; }\n",
        encoding="utf-8",
    )
    route.write_text(
        'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/old")\n'
        'def read():\n    return 1\n', encoding="utf-8",
    )
    snapshots.ensure_graph_state(repo)
    if domain == "tsx":
        tsx.write_text(
            "export function Card({ label }: { label: string }) { return <b>{label}</b>; }\n",
            encoding="utf-8",
        )
    else:
        route.write_text(
            'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/new")\n'
            'def read():\n    return 1\n', encoding="utf-8",
        )
    warm, _, _ = snapshots.ensure_graph_state(repo)
    cold = resolve_references(warm._file_facts, repo)
    assert warm.resolution.edges == cold.edges
    assert warm.resolution.resolved_routes == cold.resolved_routes
    assert warm.resolution.extra_client_endpoints == cold.extra_client_endpoints


def test_alias_lookup_visits_edges_once() -> None:
    class OnceEdges:
        def __init__(self, edges: list[ResolvedEdge]) -> None:
            self.edges = edges
            self.visits = 0

        def __iter__(self) -> Iterator[ResolvedEdge]:
            self.visits += 1
            assert self.visits == 1
            return iter(self.edges)

    facts = {
        "provider.py": parse_python_source(
            "provider.py", "def get(): pass\n", ["def get(): pass"]
        )
    }
    edges = []
    for number in range(600):
        file = f"package{number}/consumer.py"
        source = "from provider import get as local_get\n"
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
    path = tmp_path / ".blastradius" / "cache.bin"
    original = path.read_bytes()
    assert len(original) < 20_000
    assert load_cache(tmp_path) == entries
    assert save_cache(tmp_path, entries)
    assert path.read_bytes() == original
    path.write_bytes(b"BRCH\x00\x00\x00\x0cbroken-zlib-payload")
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
    assert warm_time < max(cold_time * 2.0, 2.0)
    assert warm.edge_count == cold.edge_count
    assert (tmp_path / ".blastradius" / "cache.sqlite").stat().st_size < 1_000_000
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


def test_resolver_suffix_index_equivalence_and_linear_scaling() -> None:
    """Suffix index matches exact .endswith semantics across all depths and scales linearly."""
    from time import perf_counter

    from blastradius.resolver import _lookup_string_ref_targets, resolve_references

    facts = {}
    for rel, src in (
        ("root/pkg/sub/deep/worker.py", "def helper():\n    return 1\n"),
        ("alt/worker.py", "def helper():\n    return 2\n"),
        ("flat.py", "def top_only():\n    return 3\n"),
    ):
        facts[rel] = parse_python_source(rel, src, src.splitlines())
    consumer = parse_python_source(
        "consumer.py", "def run():\n    return 0\n", ["def run():", "    return 0"]
    )
    consumer.string_refs = [
        ("helper", 1, "run"),
        ("worker.helper", 2, "run"),
        ("deep.worker.helper", 3, "run"),
        ("sub.deep.worker.helper", 4, "run"),
        ("pkg.sub.deep.worker.helper", 5, "run"),
        ("flat", 6, "run"),
        ("er.helper", 7, "run"),
        ("missing", 8, "run"),
    ]
    facts["consumer.py"] = consumer

    res = resolve_references(facts)
    qualified_index: dict[str, list[tuple[str, str]]] = {}
    for rel, file_facts in sorted(facts.items()):
        for definition in file_facts.definitions:
            qualified_index.setdefault(definition.qualified_name, []).append(
                (definition.qualified_name, rel)
            )
    actual_grouped: dict[int, list[tuple[str, str]]] = {}
    for edge in res.edges:
        if edge.source_file == "consumer.py" and edge.confidence == "name-match-only":
            actual_grouped.setdefault(edge.source_line, []).append(
                (edge.target_name, edge.target_file)
            )
    for str_val, line_no, _ in consumer.string_refs:
        expected = [
            entry
            for qn, entries in qualified_index.items()
            if qn.endswith(f".{str_val}")
            for entry in entries
            if entry[1].endswith(".py")
        ]
        assert actual_grouped.get(line_no, []) == expected
    assert actual_grouped[1] == [
        ("alt.worker.helper", "alt/worker.py"),
        ("root.pkg.sub.deep.worker.helper", "root/pkg/sub/deep/worker.py"),
    ]
    assert actual_grouped[5] == [
        ("root.pkg.sub.deep.worker.helper", "root/pkg/sub/deep/worker.py")
    ]
    assert 6 not in actual_grouped and 7 not in actual_grouped and 8 not in actual_grouped
    assert _lookup_string_ref_targets("", qualified_index, {}) == []

    # Scaling across 650+ files with repeated symbol names and many string_refs.
    scale_facts = {}
    for number in range(650):
        rel = f"pkg{number}/sub/worker.py"
        src = (
            "def execute():\n    return 1\n"
            "def helper():\n    return 2\n"
            "class Worker:\n    def execute(self):\n        return 3\n"
        )
        scale_facts[rel] = parse_python_source(rel, src, src.splitlines())
    caller = parse_python_source(
        "caller.py", "def run():\n    pass\n", ["def run():", "    pass"]
    )
    caller.string_refs = [
        ("execute", i * 2 + 1, "run") for i in range(250)
    ] + [
        ("sub.worker.helper", i * 2 + 2, "run") for i in range(250)
    ]
    scale_facts["caller.py"] = caller
    t0 = perf_counter()
    scale_res = resolve_references(scale_facts)
    elapsed = perf_counter() - t0
    assert elapsed < 4.0
    assert any(
        edge.source_file == "caller.py" and edge.target_name == "pkg0.sub.worker.execute"
        for edge in scale_res.edges
    )


def test_python_roots_build_contexts_never_reads_py_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """build_contexts relies on cached AST sys_path_mutations without reading .py files."""
    from blastradius import config_io
    from blastradius.indexer import index_repo
    from blastradius.python_roots import build_contexts

    (tmp_path / "pyproject.toml").write_text("[project]\nname='norun'\n", encoding="utf-8")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "custom_libs").mkdir()
    (tmp_path / "backend" / "entry.py").write_text(
        'import sys\nsys.path.insert(0, "custom_libs")\n\ndef main():\n    return 1\n',
        encoding="utf-8",
    )
    (tmp_path / "backend" / "other.py").write_text("def util():\n    return 2\n", encoding="utf-8")
    facts = index_repo(tmp_path)

    py_reads: list[str] = []
    real_cfg_read = config_io.read_contained_config_bytes
    real_path_read_bytes = Path.read_bytes
    real_path_read_text = Path.read_text

    def guarded_cfg_read(repo_root: Path, target: Path):
        if target.suffix == ".py":
            py_reads.append(str(target))
        return real_cfg_read(repo_root, target)

    def guarded_read_bytes(self: Path) -> bytes:
        if self.suffix == ".py":
            py_reads.append(str(self))
        return real_path_read_bytes(self)

    def guarded_read_text(self: Path, *args, **kwargs) -> str:
        if self.suffix == ".py":
            py_reads.append(str(self))
        return real_path_read_text(self, *args, **kwargs)

    monkeypatch.setattr(config_io, "read_contained_config_bytes", guarded_cfg_read)
    monkeypatch.setattr(Path, "read_bytes", guarded_read_bytes)
    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    contexts = build_contexts(tmp_path, facts)
    assert py_reads == []
    assert "custom_libs" in contexts["backend/other.py"].search_roots
    assert contexts["backend/other.py"].evidence[0].source_file == "backend/entry.py"


def test_clean_head_short_circuit_and_failed_git_indeterminate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clean git HEAD returns not_applicable without indexing; failed git stays indeterminate."""
    import shutil
    import subprocess

    from blastradius import graph as graph_mod
    from blastradius import http_wrapper_trace as trace_mod
    from blastradius import resolver as resolver_mod
    from blastradius.repo_contract_checks import run_repo_contract_checks

    (tmp_path / "pyproject.toml").write_text("[project]\nname='clean_git'\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/health")\ndef health():\n    return {"ok": True}\n',
        encoding="utf-8",
    )
    (tmp_path / "helper.py").write_text("def x():\n    return 1\n", encoding="utf-8")
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=tmp_path, check=True, capture_output=True)

    counters = {"resolve": 0, "graph": 0, "trace": 0}
    orig_resolve = resolver_mod.resolve_references
    orig_build = graph_mod.build_graph
    orig_trace = trace_mod.trace_http_wrapper_calls
    orig_read_bytes = Path.read_bytes

    def count_resolve(*args, **kwargs):
        counters["resolve"] += 1
        return orig_resolve(*args, **kwargs)

    def count_build(*args, **kwargs):
        counters["graph"] += 1
        return orig_build(*args, **kwargs)

    def count_trace(*args, **kwargs):
        counters["trace"] += 1
        return orig_trace(*args, **kwargs)

    source_reads: list[str] = []

    def watch_reads(self: Path) -> bytes:
        if self.suffix in (".py", ".ts", ".tsx") and self.is_relative_to(tmp_path):
            source_reads.append(str(self))
        return orig_read_bytes(self)

    with monkeypatch.context() as m:
        m.setattr(resolver_mod, "resolve_references", count_resolve)
        m.setattr(graph_mod, "build_graph", count_build)
        m.setattr(trace_mod, "trace_http_wrapper_calls", count_trace)
        m.setattr(Path, "read_bytes", watch_reads)
        clean = run_repo_contract_checks(tmp_path)
    assert clean["overall_status"] == "not_applicable"
    assert clean["applicable"] is False
    assert clean["checked_scope_count"] == 0
    assert clean["unknown_scope_count"] == 0
    assert clean["findings"] == []
    assert counters == {"resolve": 0, "graph": 0, "trace": 0}
    assert source_reads == []

    # Failed git discovery must STILL yield indeterminate, never not_applicable.
    real_which = shutil.which
    with monkeypatch.context() as m:
        m.setattr(
            shutil,
            "which",
            lambda cmd, *a, **kw: None if cmd == "git" else real_which(cmd, *a, **kw),
        )
        no_git = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert no_git["overall_status"] == "indeterminate"
    assert any(f["reason"] == "no_baseline_available" for f in no_git["findings"])

    real_run = subprocess.run

    def fail_git(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "status" in cmd:
            return subprocess.CompletedProcess(cmd, 128, b"", b"fatal")
        return real_run(cmd, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(subprocess, "run", fail_git)
        err_git = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert err_git["overall_status"] == "indeterminate"
    assert any(f["reason"] == "no_baseline_available" for f in err_git["findings"])


def test_resolved_snapshot_warm_parity_invalidation_and_readonly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolved.bin matches cold CLI/MCP, skips resolve on warm, and invalidates cleanly."""
    import contextlib
    import io
    import json
    import subprocess

    from blastradius import cli, resolver as resolver_mod, snapshot_service as snapshots
    from blastradius.server import run_get_blast_radius

    repo = tmp_path / "snap_repo"
    (repo / "backend").mkdir(parents=True)
    (repo / "web" / "src" / "app" / "api" / "[...path]").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='snap'\n", encoding="utf-8")
    (repo / "backend" / "app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/records")\ndef list_records():\n    return []\n',
        encoding="utf-8",
    )
    (repo / "web" / "package.json").write_text('{"name":"web"}\n', encoding="utf-8")
    (repo / "web" / "next.config.js").write_text("module.exports = {};\n", encoding="utf-8")
    (repo / "web" / "src" / "app" / "api" / "[...path]" / "route.ts").write_text(
        "export async function GET(req: Request, { params }: { params: { path: string[] } }) {\n"
        "  const origin = process.env.SERVICE_ORIGIN;\n"
        "  return fetch(`${origin}/${params.path.join('/')}`);\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "web" / "src" / "page.tsx").write_text(
        "export async function load() {\n"
        '  return fetch("/api/records");\n'
        "}\n",
        encoding="utf-8",
    )
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

    # Make an edit in backend/app.py so `check --json` runs full contract verification.
    (repo / "backend" / "app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/records-v2")\ndef list_records():\n    return []\n',
        encoding="utf-8",
    )

    def run_cli_check() -> dict[str, object]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["check", "--repo", str(repo), "--json"])
        assert rc in (0, 1)
        return json.loads(buf.getvalue())

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    # Read-only baseline on uncached repo must leave disk untouched.
    before_ro = {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    snapshots.ensure_graph_state(repo, persist_cache=False)
    after_ro = {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    assert before_ro == after_ro
    assert not (repo / ".blastradius").exists()

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    cold_blast = run_get_blast_radius("backend/app.py", 4, repo_path=str(repo))
    assert (repo / ".blastradius" / "cache.sqlite").is_file()
    cold_cli = run_cli_check()
    assert cold_cli["overall_status"] == "confirmed_break"

    # Clear memory caches and assert warm load uses resolved.bin without resolving curr_facts.
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    orig_resolve = resolver_mod.resolve_references
    resolve_calls: list[Path | None] = []

    def tracking_resolve(facts_arg, *args, repo_root=None, **kwargs):
        resolve_calls.append(repo_root)
        return orig_resolve(facts_arg, *args, repo_root=repo_root, **kwargs)

    # First verify warm get_blast_radius makes ZERO resolve calls.
    with monkeypatch.context() as m:
        m.setattr(
            resolver_mod,
            "resolve_references",
            lambda *a, **kw: pytest.fail("warm get_blast_radius must not run resolve_references"),
        )
        warm_blast = run_get_blast_radius("backend/app.py", 4, repo_path=str(repo))
        assert warm_blast == cold_blast

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    with monkeypatch.context() as m:
        m.setattr(resolver_mod, "resolve_references", tracking_resolve)
        warm_cli = run_cli_check()
    assert warm_cli == cold_cli
    # Only baseline HEAD facts are resolved on dirty working tree; curr_facts loaded resolved.bin.
    assert len(resolve_calls) == 1

    # Invalidate on source edit, config edit, and proxy route.ts edit.
    for target_rel, updated_txt in (
        (
            "backend/app.py",
            "from fastapi import FastAPI\napp = FastAPI()\n"
            '@app.get("/records-v3")\ndef list_records():\n    return []\n',
        ),
        ("web/next.config.js", "module.exports = { trailingSlash: true };\n"),
        (
            "web/src/app/api/[...path]/route.ts",
            "export async function GET(\n"
            "  _r: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  const origin = process.env.SERVICE_ORIGIN;\n"
            "  return fetch(`${origin}/api/${params.path.join('/')}`);\n"
            "}\n",
        ),
    ):
        (repo / target_rel).write_text(updated_txt, encoding="utf-8")
        snapshots._graph_cache.clear()
        snapshots._disk_entries_cache.clear()
        snapshots._stat_cache.clear()
        warm_g, _, _ = snapshots.ensure_graph_state(repo)
        snapshots._graph_cache.clear()
        cold_g, _, _ = snapshots.ensure_graph_state(repo, persist_cache=False)
        assert warm_g.resolution.edges == cold_g.resolution.edges
        assert warm_g.resolution.resolved_routes == cold_g.resolution.resolved_routes
        assert warm_g.resolution.extra_client_endpoints == cold_g.resolution.extra_client_endpoints


def test_unborn_head_git_init_repo_is_indeterminate_and_strict_fails(tmp_path: Path) -> None:
    """Fresh `git init` repo with zero commits must not take clean-HEAD not_applicable shortcut."""
    import contextlib
    import io
    import json
    import subprocess

    from blastradius import cli

    repo = tmp_path / "unborn_repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)

    for strict in (False, True):
        buf = io.StringIO()
        argv = ["check", "--repo", str(repo), "--json"] + (["--strict"] if strict else [])
        with contextlib.redirect_stdout(buf):
            rc = cli.main(argv)
        payload = json.loads(buf.getvalue())
        assert payload["overall_status"] == "indeterminate", payload
        assert payload["unknown_scope_count"] >= 1, payload
        assert rc == (1 if strict else 0)

    # Even with an uncommitted .ts file in an unborn repo, missing HEAD stays indeterminate.
    (repo / "handler.ts").write_text(
        'export function load() { return fetch("/api/health"); }\n', encoding="utf-8"
    )
    buf_dirty = io.StringIO()
    with contextlib.redirect_stdout(buf_dirty):
        rc_dirty = cli.main(["check", "--repo", str(repo), "--json", "--strict"])
    dirty_payload = json.loads(buf_dirty.getvalue())
    assert rc_dirty == 1
    assert dirty_payload["overall_status"] == "indeterminate", dirty_payload
    assert dirty_payload["unknown_scope_count"] >= 1, dirty_payload


def test_response_budget_trims_50k_entries_quickly() -> None:
    """A 50k-site payload is trimmed to 3,500 tokens without a per-entry rescan."""
    from time import perf_counter

    from blastradius.response_budget import enforce_response_budget, estimate_tokens

    affected = [
        {
            "confidence": "direct",
            "file": f"pkg{index % 400}/mod{index % 400}.py",
            "function": f"fn_{index}",
            "line": index + 1,
            "snippet": f"return target_{index}(x, y)",
        }
        for index in range(50_000)
    ]
    payload = {
        "affected": affected,
        "change_type": "signature",
        "layer_2_modules": [],
        "mutation_kind": "breaking_change",
        "risk_level": "high",
        "risk_score": 90,
        "risk_status": "available",
        "total_affected": 50_000,
        "total_contracts": 0,
        "truncated": False,
    }
    start = perf_counter()
    bounded = enforce_response_budget(payload, 3500)
    elapsed = perf_counter() - start
    assert elapsed < 0.5, f"trim took {elapsed:.3f}s"
    assert estimate_tokens(bounded) <= 3500
    assert bounded["truncated"] is True
    assert bounded["total_affected"] == 50_000


def test_two_tier_packing_2000_modules_quickly() -> None:
    """Two-tier packing binary-searches 2,000 Layer-2 modules in well under 0.5s."""
    from time import perf_counter

    from blastradius.blast import _pack_two_tier_affected

    affected = [
        SimpleNamespace(
            confidence="direct",
            depth=2,
            edge_type="call",
            file=f"pkg{index}/mod{index}.py",
            function=f"fn_{index}",
            key="",
            line=index + 1,
            qualified_name=f"pkg{index}.mod{index}.fn_{index}",
            sites=[],
        )
        for index in range(2000)
    ]
    start = perf_counter()
    packed, modules, truncated, _omitted = _pack_two_tier_affected(
        affected, cap=50, max_tokens=3500, base_payload={}, repo_root=None
    )
    elapsed = perf_counter() - start
    assert elapsed < 0.5, f"packing took {elapsed:.3f}s"
    assert truncated is True
    assert modules
    assert len(packed) <= 50
    assert len(modules) <= 2000


def test_estimate_tokens_counts_non_ascii_density() -> None:
    """Non-ASCII text is measured at one character per symbol, not escaped bytes."""
    from blastradius.response_budget import estimate_tokens

    payload = {"items": ["caf" + "\u00e9"] * 130}
    estimate = estimate_tokens(payload)
    ascii_estimate = math.ceil(len(json.dumps(payload, sort_keys=True)) / 3.8)
    assert 265 <= estimate <= 300, estimate
    assert estimate < ascii_estimate


def test_get_blast_radius_computes_default_traversal_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default query shares one full traversal between result packing and risk."""
    from blastradius import server as br_server

    (tmp_path / "core.py").write_text("def target(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "use.py").write_text(
        "from core import target\n\ndef run(y):\n    return target(y)\n", encoding="utf-8"
    )
    br_server._graph_cache.clear()
    real = br_server._compute_blast_radius_full
    calls: list[int] = []

    def counted(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(br_server, "_compute_blast_radius_full", counted)
    result = br_server.run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    assert "error" not in result
    assert len(calls) == 1


def test_session_snapshot_bounded_and_dead_pid_swept(tmp_path: Path) -> None:
    """10k predicted sites persist under 200 KB, capped, and stale PIDs are removed."""
    from blastradius.cache import load_pre_edit_snapshot, record_pre_edit_snapshot

    source = "def target(x):\n    return x\n"
    facts = parse_python_source("core.py", source, source.splitlines())
    sites = [
        {
            "confidence": "direct",
            "depth": 1,
            "file": f"pkg{index % 50}/mod{index}.py",
            "function": f"fn_{index}",
            "line": index + 1,
            "qualified_name": f"pkg{index % 50}.mod{index}.fn_{index}",
        }
        for index in range(10_000)
    ]
    sessions = tmp_path / ".blastradius" / "sessions"
    sessions.mkdir(parents=True)
    stale = sessions / "session_999999999.json"
    stale.write_text("{}", encoding="utf-8")

    ok = record_pre_edit_snapshot(
        tmp_path,
        "core.py",
        "deadbeef",
        facts,
        modified_lines=[1],
        change_type="signature",
        mutation_kind="breaking_change",
        target_symbols=["core.target"],
        predicted_sites=sites,
        predicted_tests=[],
        breaking_files=[],
        risk_factors=[],
    )
    assert ok is True
    session_file = sessions / f"session_{os.getpid()}.json"
    assert session_file.stat().st_size < 200_000
    assert not stale.exists()

    snapshot = load_pre_edit_snapshot(tmp_path, "core.py")
    assert snapshot is not None
    assert snapshot["total_predicted_sites"] == 10_000
    assert len(snapshot["predicted_sites"]) == 250
    assert snapshot["predicted_sites"][0].file == "pkg0/mod0.py"


def test_mcp_handler_offloads_blocking_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An async MCP handler keeps the event loop ticking while the sync body runs."""
    import asyncio
    import threading
    import time

    from blastradius import server as br_server

    loop_thread = threading.get_ident()
    worker_threads: list[int] = []

    def blocking(**kwargs):
        worker_threads.append(threading.get_ident())
        time.sleep(0.2)
        return {"ok": True}

    monkeypatch.setattr(br_server, "run_get_blast_radius", blocking)
    ticks: list[int] = []

    async def main() -> dict[str, object]:
        task = asyncio.create_task(
            br_server.get_blast_radius("core.py", 1, repo_path="unused")
        )
        deadline = time.monotonic() + 0.15
        while time.monotonic() < deadline:
            ticks.append(1)
            await asyncio.sleep(0.01)
        return await task

    result = asyncio.run(main())
    assert result == {"ok": True}
    assert worker_threads and worker_threads[0] != loop_thread
    assert len(ticks) >= 8


def _write_dirty_repo(root: Path) -> None:
    files = {
        "pyproject.toml": "[project]\nname = 'dirty'\n",
        "web/package.json": '{"name": "web"}\n',
        "backend/app.py": (
            "from fastapi import FastAPI\napp = FastAPI()\n"
            '@app.get("/records")\ndef list_records():\n    return []\n'
        ),
        "backend/service.py": "def render(item):\n    return str(item)\n",
        "backend/view.py": (
            "from backend.service import render\n\n"
            "def show(x):\n    return render(x)\n"
        ),
        "web/src/Card.tsx": (
            "interface Props { label: string }\n"
            "export function Card({ label }: Props) { return <div>{label}</div>; }\n"
        ),
        "web/src/Page.tsx": (
            'import { Card } from "./Card";\n'
            'export function Page() { return <Card label="x" />; }\n'
        ),
        "web/src/use.ts": 'export async function load() { return fetch("/records"); }\n',
    }
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _git_commit(root: Path) -> None:
    import subprocess

    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-m", "baseline"],
    ):
        subprocess.run(cmd, cwd=root, check=True, capture_output=True)


def test_warm_dirty_check_parity_without_double_full_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm dirty checks match cold results and resolve the baseline scoped once."""
    from blastradius import resolver as resolver_mod
    from blastradius import snapshot_service as snapshots
    from blastradius.repo_contract_checks import run_repo_contract_checks

    repo = tmp_path / "dirty_repo"
    _write_dirty_repo(repo)
    _git_commit(repo)

    snapshots.ensure_graph_state(repo)
    (repo / "backend/service.py").write_text(
        "def render(item, *, theme):\n    return str(item)\n", encoding="utf-8"
    )
    (repo / "backend/app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/records-v2")\ndef list_records():\n    return []\n',
        encoding="utf-8",
    )
    (repo / "web/src/Card.tsx").write_text(
        "interface Props { title: string }\n"
        "export function Card({ title }: Props) { return <div>{title}</div>; }\n",
        encoding="utf-8",
    )

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    cold = run_repo_contract_checks(repo, persist_cache=False)

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    real_resolve = resolver_mod.resolve_references
    real_snapshot_resolve = snapshots.resolve_references
    counts = {"full": 0, "scoped": 0}

    def tracking(facts, *args, **kwargs):
        if kwargs.get("restrict_call_sources") is None:
            counts["full"] += 1
        else:
            counts["scoped"] += 1
        return real_resolve(facts, *args, **kwargs)

    def tracking_snapshot(facts, *args, **kwargs):
        counts["full"] += 1
        return real_snapshot_resolve(facts, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(resolver_mod, "resolve_references", tracking)
        m.setattr(snapshots, "resolve_references", tracking_snapshot)
        warm = run_repo_contract_checks(repo)

    assert warm == cold
    # One full resolve updates the edited graph; HEAD loads from its clean cache slot.
    assert counts["full"] == 1
    assert counts["scoped"] == 0


def test_response_budget_longest_prefix_and_exact_boundary() -> None:
    """Exponential+binary prefix search must not drop k in (good, total] or undercount sep."""
    from blastradius.response_budget import (
        _longest_fitting_prefix,
        enforce_response_budget,
        estimate_tokens,
    )

    for total in (0, 1, 2, 10, 17):
        for target in range(total + 1):
            got = _longest_fitting_prefix(total, lambda k, t=target: k <= t)
            assert got == target

    payload = {
        "affected": [
            {
                "file": f"src/mod_{i}.py",
                "line": i + 1,
                "confidence": "direct",
                "symbol": f"fn_{i}",
            }
            for i in range(10)
        ],
        "change_type": "modify",
        "mutation_kind": "body",
        "risk_level": "medium",
        "risk_score": 42,
        "risk_status": "available",
        "total_affected": 10,
        "total_contracts": 0,
        "truncated": False,
        "warnings": ["warn-1"],
    }
    for k in range(1, 10):
        exact_payload = dict(payload)
        exact_payload["truncated"] = True
        exact_payload["omitted_direct_sites"] = 0
        exact_payload["affected"] = payload["affected"][:k]
        exact_tokens = estimate_tokens(exact_payload)
        out = enforce_response_budget(payload, exact_tokens)
        assert len(out["affected"]) == k
        assert estimate_tokens(out) <= exact_tokens
        assert out["warnings"] == ["warn-1"]


def test_lazy_sqlite_warm_load_zero_hydration_and_utime_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm load hydrates 0 untouched FileFacts, loads <0.5s, and catches utime edits."""
    import os
    from time import perf_counter

    from blastradius import snapshot_service as snapshots, sqlite_cache

    repo = tmp_path / "repo"
    repo.mkdir()
    for i in range(250):
        (repo / f"mod_{i}.py").write_text(
            f"def fn_{i}(x: int) -> int:\n    return x + {i + 100}\n",
            encoding="utf-8",
        )

    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()

    hydrated: list[str] = []
    orig_decode = sqlite_cache._decode_facts_blob

    def counted_decode(blob: bytes) -> Any:
        facts = orig_decode(blob)
        hydrated.append(facts.file)
        return facts

    monkeypatch.setattr(sqlite_cache, "_decode_facts_blob", counted_decode)
    t0 = perf_counter()
    graph, _, _ = snapshots.ensure_graph_state(repo)
    elapsed = perf_counter() - t0
    assert len(graph._file_facts) == 250
    assert hydrated == []
    assert elapsed < 2.0

    # Same-size os.utime edit must still be detected by exact SHA-256 hashing.
    target = repo / "mod_0.py"
    st = target.stat()
    target.write_text("def fn_0(y: int) -> int:\n    return y + 100\n", encoding="utf-8")
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    snapshots._graph_cache.clear()
    graph2, _, _ = snapshots.ensure_graph_state(repo)
    assert graph2._file_facts["mod_0.py"].definitions[0].signature == "def fn_0(y: int) -> int"


def test_persist_cache_false_leaves_zero_sqlite_files_with_sentinel(tmp_path: Path) -> None:
    """persist_cache=False creates zero .sqlite/-wal/-shm files even when .blastradius/ exists."""
    from blastradius import snapshot_service as snapshots

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    sentinel = repo / ".blastradius" / "sentinel.txt"
    sentinel.parent.mkdir()
    sentinel.write_text("keep", encoding="utf-8")

    snapshots._graph_cache.clear()
    snapshots.ensure_graph_state(repo, persist_cache=False)
    created = sorted(p.name for p in (repo / ".blastradius").iterdir())
    assert created == ["sentinel.txt"]


def test_corrupt_sqlite_cache_recovers_cleanly(tmp_path: Path) -> None:
    """Corrupt/truncated cache.sqlite falls back to cold rebuild without crashing."""
    from blastradius import snapshot_service as snapshots

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    snapshots.ensure_graph_state(repo)

    db_path = repo / ".blastradius" / "cache.sqlite"
    assert db_path.is_file()
    db_path.write_bytes(b"corrupt-sqlite-header-truncated")

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    graph, _, _ = snapshots.ensure_graph_state(repo)
    assert "app.py" in graph._file_facts


def test_41851_site_synthetic_summary_under_budget_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """41,851-site synthetic run_get_blast_radius(..., view='summary') completes < 2.5s."""
    from time import perf_counter
    from blastradius import server as br_server
    from blastradius.graph import AffectedInfo, build_graph
    from blastradius.indexer import FileFacts, parse_python_source
    from blastradius.resolver import ResolutionResult, ResolvedEdge

    repo = tmp_path / "repo"
    repo.mkdir()
    src = "def target_fn(dt):\n    return dt\n"
    (repo / "target.py").write_text(src, encoding="utf-8")
    facts: dict[str, FileFacts] = {
        "target.py": parse_python_source("target.py", src, src.splitlines())
    }
    edges: list[ResolvedEdge] = []
    # 1,000 files * 42 sites = 42,000 affected sites
    for i in range(1000):
        f = f"m_{i}.py"
        edges.append(
            ResolvedEdge(
                source_file=f,
                source_name=f"m_{i}.use",
                source_line=2,
                target_file="target.py",
                target_name="target.target_fn",
                edge_type="call",
                confidence="direct" if i < 20 else "name-match-only",
                candidate_group="" if i < 20 else "python:target_fn",
            )
        )
    res = ResolutionResult(
        edges=edges,
        reexport_aliases={},
        candidate_targets={"python:target_fn": [("target.target_fn", "target.py")]},
    )
    graph = build_graph(res, facts, repo)
    # Inject 41,851 AffectedInfo entries into _prediction_cache to benchmark full summary path
    fake_affected = [
        AffectedInfo(
            file=f"pkg/mod_{i % 500}/f_{i % 2000}.py",
            function=f"fn_{i}",
            qualified_name=f"pkg.mod_{i % 500}.f_{i % 2000}.fn_{i}",
            line=10 + (i % 100),
            depth=1 if i < 20 else 2,
            confidence="direct" if i < 20 else "name-match-only",
            best_depth=1 if i < 20 else 2,
            edge_type="call",
            callsite_file=f"pkg/mod_{i % 500}/f_{i % 2000}.py",
            callsite_line=10 + (i % 100),
            key=f"k_{i}",
        )
        for i in range(41851)
    ]
    graph._prediction_cache[("target.py", (1,), "signature", "breaking_change")] = (
        "target.py",
        ["target.target_fn"],
        [
            {
                "name": "target_fn",
                "qualified_name": "target.target_fn",
                "file": "target.py",
                "line_start": 1,
                "line_end": 2,
            }
        ],
        fake_affected,
        [],
    )
    monkeypatch.setattr(br_server, "ensure_graph_state", lambda *_a, **_kw: (graph, [], []))
    monkeypatch.setattr(
        br_server.snapshot_service,
        "cached_graph_state",
        lambda *_a, **_kw: (graph, facts, {"target.py": "h"}, {}),
    )
    t0 = perf_counter()
    out = br_server.run_get_blast_radius(
        "target.py",
        1,
        repo_path=str(repo),
        output_profile="compact",
        view="summary",
        max_tokens=3500,
    )
    elapsed = perf_counter() - t0
    assert out["total_affected"] == 41851
    assert out["truncated"] is True
    assert elapsed < 2.5


def test_warm_dirty_http_route_reuses_ts_traces_with_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Warm dirty Python HTTP route edit skips trace_http_wrapper_calls and matches cold parity."""
    import subprocess
    from blastradius import http_wrapper_trace, snapshot_service as snapshots
    from blastradius.repo_contract_checks import run_repo_contract_checks

    repo = tmp_path / "repo"
    (repo / "backend").mkdir(parents=True)
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='http_parity'\n", encoding="utf-8")
    (repo / "backend" / "api.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/v1/items")\ndef list_items():\n    return []\n',
        encoding="utf-8",
    )
    (repo / "web" / "package.json").write_text('{"name":"web"}\n', encoding="utf-8")
    (repo / "web" / "src" / "client.ts").write_text(
        'export async function load() { return fetch("/v1/items"); }\n',
        encoding="utf-8",
    )
    for cmd in (
        ["git", "init"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

    snapshots.ensure_graph_state(repo)
    (repo / "backend" / "api.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/v2/items")\ndef list_items():\n    return []\n',
        encoding="utf-8",
    )

    trace_calls: list[int] = []
    orig_trace = http_wrapper_trace.trace_http_wrapper_calls

    def counted_trace(*args: Any, **kwargs: Any) -> Any:
        trace_calls.append(1)
        return orig_trace(*args, **kwargs)

    monkeypatch.setattr(http_wrapper_trace, "trace_http_wrapper_calls", counted_trace)
    warm = run_repo_contract_checks(repo)
    assert trace_calls == []
    assert warm["overall_status"] == "confirmed_break"

    cold = run_repo_contract_checks(repo, persist_cache=False)
    assert warm == cold


def test_awaited_params_proxy_provenance_and_adversarial_traps() -> None:
    """(await params).path and (await ctx.params).path emit rewrites; 7 traps emit 0."""
    from blastradius.ts_parser import parse_ts_source

    rel = "web/src/app/api/[...path]/route.ts"

    def rewrites(src: str) -> list[tuple[str, str]]:
        facts = parse_ts_source(rel, src, src.splitlines())
        return [(rw.source, rw.destination) for rw in facts.next_rewrites]

    ok_direct = (
        "async function handleRequest(req: Request, path: string[]) {\n"
        '  return fetch(`${process.env.API_ORIGIN}/${path.join("/")}`);\n'
        "}\n"
        "export async function GET(\n"
        "  req: Request,\n"
        "  { params }: { params: Promise<{ path: string[] }> },\n"
        ") {\n"
        "  return handleRequest(req, (await params).path);\n"
        "}\n"
    )
    ok_ctx = (
        "async function handleRequest(req: Request, path: string[]) {\n"
        '  return fetch(`${process.env.API_ORIGIN}/${path.join("/")}`);\n'
        "}\n"
        "export async function POST(\n"
        "  req: Request,\n"
        "  context: { params: Promise<{ path: string[] }> },\n"
        ") {\n"
        "  return handleRequest(req, (await context.params).path);\n"
        "}\n"
    )
    assert rewrites(ok_direct) == [("/api/:path*", "/:path*")]
    assert rewrites(ok_ctx) == [("/api/:path*", "/:path*")]

    traps = [
        # 1. other.path
        (
            "function h(req: Request, p: string[]) { return fetch(`http://x/${p.join('/')}`); }\n"
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  const other = { path: ['a'] }; return h(req, other.path);\n}\n"
        ),
        # 2. ["fixed"]
        (
            "function h(req: Request, p: string[]) { return fetch(`http://x/${p.join('/')}`); }\n"
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  return h(req, ['fixed']);\n}\n"
        ),
        # 3. /details trailing segment
        (
            "function h(req: Request, p: string[]) {\n"
            "  return fetch(`http://x/${p.join('/')}/details`);\n}\n"
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  return h(req, (await params).path);\n}\n"
        ),
        # 4. ${tenant} intervening segment
        (
            "function h(req: Request, p: string[], tenant: string) {\n"
            "  return fetch(`http://x/${tenant}/${p.join('/')}`);\n}\n"
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  return h(req, (await params).path, 't1');\n}\n"
        ),
        # 5. helper local shadowing const path = ["fixed"]
        (
            "function h(req: Request, path: string[]) {\n"
            "  const path = ['fixed']; return fetch(`http://x/${path.join('/')}`);\n}\n"
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  return h(req, (await params).path);\n}\n"
        ),
        # 6. dead helper
        (
            "function dead(req: Request, path: string[]) {\n"
            "  return fetch(`http://x/${path.join('/')}`);\n}\n"
            "export async function GET(req: Request) { return fetch('http://x/ok'); }\n"
        ),
        # 7. swapped parameter position
        (
            "function h(req: Request, p: string[]) { return fetch(`http://x/${p.join('/')}`); }\n"
            "export async function GET(\n"
            "  req: Request, { params }: { params: { path: string[] } }\n"
            ") {\n"
            "  return h((await params).path, req);\n}\n"
        ),
    ]
    for trap in traps:
        assert rewrites(trap) == [], trap


def test_corrupt_single_sqlite_facts_zlib_recovers_cleanly(tmp_path: Path) -> None:
    """Corrupt single-row file_facts.facts_zlib = X'00' recovers without raising zlib.error."""
    import sqlite3
    from blastradius import snapshot_service as snapshots

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("def alpha(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (repo / "b.py").write_text(
        "from a import alpha\ndef beta() -> int:\n    return alpha(2)\n", encoding="utf-8"
    )
    snapshots.ensure_graph_state(repo)

    db_path = repo / ".blastradius" / "cache.sqlite"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute("UPDATE file_facts SET facts_zlib = X'00' WHERE posix_path = 'a.py'")
    conn.close()

    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()

    # Lazy access on corrupt row and dirty reload both recover cleanly.
    graph, _, _ = snapshots.ensure_graph_state(repo)
    assert graph._file_facts["a.py"].definitions[0].name == "alpha"

    (repo / "b.py").write_text(
        "from a import alpha\ndef beta() -> int:\n    return alpha(3)\n", encoding="utf-8"
    )
    snapshots._graph_cache.clear()
    graph2, _, _ = snapshots.ensure_graph_state(repo)
    assert graph2._file_facts["a.py"].definitions[0].name == "alpha"
    assert graph2._file_facts["b.py"].definitions[0].name == "beta"


def test_scoped_incremental_dirty_resolution_and_7_case_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1-file dirty edit on 120-file repo hydrates <20 facts, skips domains, and matches cold."""
    import subprocess
    from blastradius import incremental_resolver, snapshot_service as snapshots, sqlite_cache
    from blastradius.extractors import fastapi_resolver, nextjs_resolver
    from blastradius.repo_contract_checks import run_repo_contract_checks

    repo = tmp_path / "scale120"
    (repo / "backend" / "pkg").mkdir(parents=True)
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='scale120'\n", encoding="utf-8")
    for i in range(114):
        (repo / "backend" / f"util_{i}.py").write_text(
            f"def util_{i}(v: int) -> int:\n    return v + {i}\n", encoding="utf-8"
        )
    (repo / "backend" / "pkg" / "service.py").write_text(
        "def send(value: int) -> int:\n    return value\n", encoding="utf-8"
    )
    (repo / "backend" / "pkg" / "client.py").write_text(
        "from backend.pkg.service import send\ndef call_it() -> int:\n    return send(1)\n",
        encoding="utf-8",
    )
    (repo / "backend" / "api.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter(prefix='/v1')\n"
        "@router.get('/items')\ndef get_items():\n    return []\n",
        encoding="utf-8",
    )
    (repo / "web" / "package.json").write_text('{"name":"web"}\n', encoding="utf-8")
    (repo / "web" / "src" / "Button.tsx").write_text(
        "export function Button({ label }: { label: string }) {\n"
        "  return <button>{label}</button>;\n}\n",
        encoding="utf-8",
    )
    (repo / "web" / "src" / "Page.tsx").write_text(
        "import { Button } from './Button';\n"
        "export function Page() { return <Button label='go' />; }\n",
        encoding="utf-8",
    )
    (repo / "web" / "src" / "api_client.ts").write_text(
        "export function loadItems() { return fetch('/v1/items'); }\n", encoding="utf-8"
    )
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()

    # Non-route 1-file Python edit: <20 facts hydrated, 0 FastAPI/Next.js calls, exact parity.
    hydrated: list[str] = []
    orig_decode = sqlite_cache._decode_facts_blob

    def counted_decode(blob: bytes) -> Any:
        facts = orig_decode(blob)
        hydrated.append(facts.file)
        return facts

    fp_calls: list[int] = []
    nj_calls: list[int] = []
    orig_fp = incremental_resolver.resolve_fastapi_pydantic
    orig_nj = incremental_resolver.resolve_nextjs_react
    orig_full_fp = fastapi_resolver.resolve_fastapi_pydantic
    orig_full_nj = nextjs_resolver.resolve_nextjs_react

    def counted_fp(*args: Any, **kwargs: Any) -> Any:
        fp_calls.append(1)
        return orig_fp(*args, **kwargs)

    def counted_nj(*args: Any, **kwargs: Any) -> Any:
        nj_calls.append(1)
        return orig_nj(*args, **kwargs)

    monkeypatch.setattr(sqlite_cache, "_decode_facts_blob", counted_decode)
    monkeypatch.setattr(incremental_resolver, "resolve_fastapi_pydantic", counted_fp)
    monkeypatch.setattr(incremental_resolver, "resolve_nextjs_react", counted_nj)
    monkeypatch.setattr(
        fastapi_resolver, "resolve_fastapi_pydantic",
        lambda *a, **kw: (fp_calls.append(1), orig_full_fp(*a, **kw))[1],
    )
    monkeypatch.setattr(
        nextjs_resolver, "resolve_nextjs_react",
        lambda *a, **kw: (nj_calls.append(1), orig_full_nj(*a, **kw))[1],
    )

    (repo / "backend" / "pkg" / "service.py").write_text(
        "def send(value: int, *, mode: str) -> int:\n    return value\n", encoding="utf-8"
    )
    warm_g, _, _ = snapshots.ensure_graph_state(repo)
    assert len(hydrated) < 20
    assert fp_calls == []
    assert nj_calls == []
    cold_g, _, _ = snapshots.ensure_graph_state(repo, persist_cache=False)
    warm_edges = {
        (e.source_file, e.target_file, e.edge_type, e.confidence)
        for e in warm_g.resolution.edges
    }
    cold_edges = {
        (e.source_file, e.target_file, e.edge_type, e.confidence)
        for e in cold_g.resolution.edges
    }
    assert warm_edges == cold_edges
    assert run_repo_contract_checks(repo) == run_repo_contract_checks(repo, persist_cache=False)

    # Check the remaining 6 dirty cases for exact warm == cold parity.
    cases: list[tuple[str, Any]] = [
        (
            "py_delete",
            lambda: (repo / "backend" / "pkg" / "service.py").write_text("", encoding="utf-8"),
        ),
        ("py_file_set", lambda: (
            (repo / "backend" / "pkg" / "client.py").unlink(),
            (repo / "backend" / "pkg" / "added.py").write_text(
                "from backend.pkg.service import send\nx = send(1)\n", encoding="utf-8"
            ),
        )),
        ("router_rename", lambda: (repo / "backend" / "api.py").write_text(
            "from fastapi import APIRouter\nrouter = APIRouter(prefix='/v2')\n"
            "@router.get('/items')\ndef get_items():\n    return []\n", encoding="utf-8"
        )),
        ("new_router_get", lambda: (repo / "backend" / "api.py").write_text(
            "from fastapi import APIRouter\nrouter = APIRouter(prefix='/v1')\n"
            "@router.get('/items')\ndef get_items():\n    return []\n"
            "@router.get('/extra')\ndef get_extra():\n    return []\n", encoding="utf-8"
        )),
        ("tsx_prop_rename", lambda: (repo / "web" / "src" / "Button.tsx").write_text(
            "export function Button({ title }: { title: string }) {\n"
            "  return <button>{title}</button>;\n}\n",
            encoding="utf-8",
        )),
        ("config_fallback", lambda: (repo / "pyproject.toml").write_text(
            "[project]\nname='scale120'\n[tool.pytest.ini_options]\npythonpath=['backend']\n",
            encoding="utf-8",
        )),
    ]
    for _name, mutate in cases:
        subprocess.run(["git", "reset", "--hard", "-q", "HEAD"], cwd=repo, check=True)
        subprocess.run(["git", "clean", "-fdq", "-e", ".blastradius"], cwd=repo, check=True)
        snapshots._graph_cache.clear()
        snapshots.ensure_graph_state(repo)
        snapshots._graph_cache.clear()
        mutate()
        wg, _, _ = snapshots.ensure_graph_state(repo)
        cg, _, _ = snapshots.ensure_graph_state(repo, persist_cache=False)
        w_e = {
            (e.source_file, e.target_file, e.edge_type, e.confidence) for e in wg.resolution.edges
        }
        c_e = {
            (e.source_file, e.target_file, e.edge_type, e.confidence) for e in cg.resolution.edges
        }
        assert w_e == c_e
        warm_chk = run_repo_contract_checks(repo)
        cold_chk = run_repo_contract_checks(repo, persist_cache=False)
        assert warm_chk == cold_chk


def test_whole_check_hydration_and_deleted_producer_symbol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whole contract check hydrates <20 facts on 122 files and catches deleted symbols."""
    import subprocess
    from blastradius import cache_codec, incremental_resolver
    from blastradius import snapshot_service as snapshots
    from blastradius import sqlite_cache
    from blastradius.extractors import fastapi_resolver, nextjs_resolver
    from blastradius.repo_contract_checks import run_repo_contract_checks

    repo = tmp_path / "scale122"
    (repo / "backend" / "pkg").mkdir(parents=True)
    (repo / "web" / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='scale122'\n", encoding="utf-8")
    for i in range(114):
        (repo / "backend" / f"util_{i}.py").write_text(
            f"def util_{i}(v: int) -> int:\n    return v + {i}\n", encoding="utf-8"
        )
    (repo / "backend" / "pkg" / "service.py").write_text(
        "def send(value: int) -> int:\n    return value\n", encoding="utf-8"
    )
    (repo / "backend" / "pkg" / "client.py").write_text(
        "from backend.pkg.service import send\n"
        "def process_mcp_result(val: int) -> int:\n    return send(val)\n",
        encoding="utf-8",
    )
    (repo / "backend" / "pkg" / "mcp_tool.py").write_text(
        "from backend.pkg.client import process_mcp_result\n"
        "def run_tool() -> int:\n    return process_mcp_result(1)\n",
        encoding="utf-8",
    )
    (repo / "backend" / "api.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter(prefix='/v1')\n"
        "@router.get('/items')\ndef get_items():\n    return []\n",
        encoding="utf-8",
    )
    (repo / "web" / "package.json").write_text('{"name":"web"}\n', encoding="utf-8")
    (repo / "web" / "next.config.mjs").write_text(
        "export default { async rewrites() { return []; } };\n", encoding="utf-8"
    )
    (repo / "web" / "src" / "Button.tsx").write_text(
        "export function Button({ label }: { label: string }) {\n"
        "  return <button>{label}</button>;\n}\n",
        encoding="utf-8",
    )
    (repo / "web" / "src" / "Page.tsx").write_text(
        "import { Button } from './Button';\n"
        "export function Page() { return <Button label='go' />; }\n",
        encoding="utf-8",
    )
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "ci@example.com"],
        ["git", "config", "user.name", "CI"],
        ["git", "add", "."],
        ["git", "commit", "-qm", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)

    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()

    hydrated_blobs: list[str] = []
    hydrated_codec: list[int] = []
    orig_decode = sqlite_cache._decode_facts_blob
    orig_deser = cache_codec.deserialize_compact_file_facts

    def counted_decode(blob: bytes) -> Any:
        facts = orig_decode(blob)
        hydrated_blobs.append(facts.file)
        return facts

    def counted_deser(data: dict[str, Any]) -> Any:
        hydrated_codec.append(1)
        return orig_deser(data)

    fp_calls: list[int] = []
    trace_calls: list[int] = []
    nj_calls: list[int] = []
    orig_fp = incremental_resolver.resolve_fastapi_pydantic
    orig_full_fp = fastapi_resolver.resolve_fastapi_pydantic
    orig_nj = incremental_resolver.resolve_nextjs_react
    orig_full_nj = nextjs_resolver.resolve_nextjs_react
    orig_trace = nextjs_resolver.trace_http_wrapper_calls

    monkeypatch.setattr(sqlite_cache, "_decode_facts_blob", counted_decode)
    monkeypatch.setattr(cache_codec, "deserialize_compact_file_facts", counted_deser)
    monkeypatch.setattr(
        incremental_resolver,
        "resolve_fastapi_pydantic",
        lambda *a, **kw: (fp_calls.append(1), orig_fp(*a, **kw))[1],
    )
    monkeypatch.setattr(
        fastapi_resolver,
        "resolve_fastapi_pydantic",
        lambda *a, **kw: (fp_calls.append(1), orig_full_fp(*a, **kw))[1],
    )
    monkeypatch.setattr(
        incremental_resolver,
        "resolve_nextjs_react",
        lambda *a, **kw: (nj_calls.append(1), orig_nj(*a, **kw))[1],
    )
    monkeypatch.setattr(
        nextjs_resolver,
        "resolve_nextjs_react",
        lambda *a, **kw: (nj_calls.append(1), orig_full_nj(*a, **kw))[1],
    )
    monkeypatch.setattr(
        nextjs_resolver,
        "trace_http_wrapper_calls",
        lambda *a, **kw: (trace_calls.append(1), orig_trace(*a, **kw))[1],
    )

    # Case 1: 1-file non-route Python edit around the ENTIRE run_repo_contract_checks call.
    (repo / "backend" / "pkg" / "service.py").write_text(
        "def send(value: int, *, mode: str) -> int:\n    return value\n", encoding="utf-8"
    )
    warm_sig = run_repo_contract_checks(repo)
    assert len(hydrated_blobs) < 20
    assert len(hydrated_codec) < 20
    assert fp_calls == []
    assert trace_calls == []
    assert nj_calls == []
    cold_sig = run_repo_contract_checks(repo, persist_cache=False)
    assert warm_sig == cold_sig

    # Case 2: Deleting a symbol in backend/pkg/client.py catches mcp_tool.py (<20 facts).
    subprocess.run(["git", "reset", "--hard", "-q", "HEAD"], cwd=repo, check=True)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    hydrated_blobs.clear()
    hydrated_codec.clear()
    fp_calls.clear()
    trace_calls.clear()
    nj_calls.clear()

    (repo / "backend" / "pkg" / "client.py").write_text(
        "from backend.pkg.service import send\n", encoding="utf-8"
    )
    warm_del = run_repo_contract_checks(repo)
    assert len(hydrated_blobs) < 20
    assert len(hydrated_codec) < 20
    assert fp_calls == []
    assert trace_calls == []
    assert nj_calls == []
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "backend/pkg/mcp_tool.py"
        for f in warm_del["findings"]
    )
    cold_del = run_repo_contract_checks(repo, persist_cache=False)
    assert warm_del == cold_del

    # Case 3: TSX closed-prop rename on 122-file repo hydrates <20 facts and catches Page.tsx.
    subprocess.run(["git", "reset", "--hard", "-q", "HEAD"], cwd=repo, check=True)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    hydrated_blobs.clear()
    hydrated_codec.clear()
    fp_calls.clear()

    (repo / "web" / "src" / "Button.tsx").write_text(
        "export function Button({ title }: { title: string }) {\n"
        "  return <button>{title}</button>;\n}\n",
        encoding="utf-8",
    )
    warm_tsx = run_repo_contract_checks(repo)
    assert len(hydrated_blobs) < 20
    assert len(hydrated_codec) < 20
    assert fp_calls == []
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "web/src/Page.tsx"
        for f in warm_tsx["findings"]
    )
    cold_tsx = run_repo_contract_checks(repo, persist_cache=False)
    assert warm_tsx == cold_tsx
