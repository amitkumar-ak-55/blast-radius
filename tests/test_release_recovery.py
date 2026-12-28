from pathlib import Path

import pytest

from benchmarks.onyx_gauntlet import gate_adapters as a
from benchmarks.onyx_gauntlet import mutation_log as log
from benchmarks.onyx_gauntlet import workspace


def test_recorded_recovery(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "f").write_bytes(b"unchanged")
    repo = workspace.prepare_workspace(src, tmp_path / "owned")
    log.bind(repo, tmp_path, "candidate", False)
    a._write_modified(repo, repo / "f", b"changed")
    a._write_modified(repo, repo / "new", b"new")
    workspace._OWNED_TOKENS.pop(repo.resolve())
    a._MUTATION_JOURNALS.pop(repo.resolve())
    (repo / "external").write_bytes(b"external")
    with pytest.raises(PermissionError):
        log.bind(repo, tmp_path, "different", True)
    log.bind(repo, tmp_path, "candidate", True)
    assert (repo / "f").read_bytes() == b"unchanged"
    assert not (repo / "new").exists()
    assert (repo / "external").read_bytes() == b"external"


def test_unknown_edits_preserved(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    repo = workspace.prepare_workspace(src, tmp_path / "owned")
    path = repo / "new"
    a._write_modified(repo, path, b"created")
    path.write_bytes(b"foreign")
    with pytest.raises(PermissionError):
        a._restore(repo)
    assert path.read_bytes() == b"foreign"


def test_http_transport_edit_updates_importer(tmp_path: Path) -> None:
    from blastradius.incremental_outgoing import reconcile_ts_outgoing_only
    from blastradius.snapshot_service import ensure_graph_state

    (tmp_path / "package.json").write_text('{"name":"web"}')
    transport = tmp_path / "transport.ts"
    transport.write_text(
        'export async function request(method:string,path:string){'
        'return fetch("/api"+path,{method});}'
    )
    client = tmp_path / "client.ts"
    client.write_text(
        'import { request } from "./transport";'
        'export const api = { get: (path:string) => request("GET", path) };'
    )
    (tmp_path / "page.ts").write_text(
        'import { api } from "./client";'
        'export function load(){return api.get("/assets");}'
    )
    old = ensure_graph_state(tmp_path, persist_cache=False)[0].resolution
    client.write_text(client.read_text().replace('"GET"', '"POST"'))
    cold = ensure_graph_state(tmp_path, persist_cache=False)[0]
    warm = reconcile_ts_outgoing_only(cold._file_facts, old, {"client.ts"}, tmp_path)
    assert old.traced_http_calls != cold.resolution.traced_http_calls
    assert warm.traced_http_calls == cold.resolution.traced_http_calls
    assert any(t.file == "page.ts" and t.method == "POST" for t in warm.traced_http_calls)


def test_hydrated_generation_reused_for_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blastradius import sqlite_cache
    from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state

    (tmp_path / "pyproject.toml").write_text('[project]\nname="tiny"')
    (tmp_path / "a.py").write_text("def f(): return 1\n")
    caller = tmp_path / "b.py"
    caller.write_text("from a import f\ndef g(): return f()\n")
    ensure_graph_state(tmp_path)
    invalidate_cached_graph_state(tmp_path)
    graph = ensure_graph_state(tmp_path)[0]
    assert list(graph.iter_edges())
    slot = getattr(graph.resolution, "_hydrated_slot", {})
    assert slot.get("sha256") and slot.get("data")
    loads: list[str] = []
    original = sqlite_cache.load_sqlite_resolved

    def read(*args, **kwargs):
        loads.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(sqlite_cache, "load_sqlite_resolved", read)
    caller.write_text("from a import f\ndef j(): return f()\n")
    warm = ensure_graph_state(tmp_path)[0]
    assert "latest" in loads and "latest_edges" not in loads
    cold = ensure_graph_state(tmp_path, persist_cache=False)[0]
    assert warm.resolution.edges == cold.resolution.edges
    invalidate_cached_graph_state(tmp_path)


def test_graph_accounting_rejects_omissions_and_changed_confidence() -> None:
    from benchmarks.onyx_gauntlet.graph_checks import valid_rows

    row = dict(
        edges=3, canonical_edges=3, edge_row_count=3, contracts=1, cand_source_count=1,
        extra_res_count=1, res_edge_count=4, expanded_edges=4, networkx=False,
        missing_ordinals=0, duplicate_ordinals=0, mismatched_confidence=0,
        confidence={"direct": 2, "via-import": 1, "name-match-only": 1},
    )
    assert valid_rows(row)
    for key in ("missing_ordinals", "duplicate_ordinals", "mismatched_confidence"):
        assert not valid_rows({**row, key: 1})
    assert not valid_rows({**row, "expanded_edges": 5})


def test_cold_worker_resources(tmp_path: Path) -> None:
    import sys

    from benchmarks.onyx_gauntlet.gate_validation import cold_resources_valid
    from benchmarks.onyx_gauntlet.measurements import run_json_process

    code = (
        "import time,pathlib; p=pathlib.Path('.blastradius');p.mkdir();"
        "(p/'cache').write_bytes(b'test');b=bytearray(8000000);time.sleep(.65);print('{}')"
    )
    result = run_json_process([sys.executable, "-c", code], cwd=tmp_path, timeout_s=10)
    resources = result["resources"]
    assert cold_resources_valid(resources)
    assert resources["settled_bytes"] == 4
    assert not cold_resources_valid({**resources, "empty_cache": False})
    assert not cold_resources_valid({**resources, "samples": 0})
