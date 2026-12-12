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
    assert warm_time < cold_time
    assert (tmp_path / ".blastradius" / "cache.bin").stat().st_size < 1_000_000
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
    assert (repo / ".blastradius" / "cache.bin").is_file()
    assert (repo / ".blastradius" / "resolved.bin").is_file()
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
