"""Focused differential coverage for structured incremental resolution."""

from __future__ import annotations

import shutil
import subprocess
import sqlite3
from types import SimpleNamespace
from pathlib import Path

import pytest

from blastradius import snapshot_service
from blastradius.contract_scope_index import _build_rev_indexes
from blastradius.indexer import index_repo
from blastradius.resolver import resolve_references
from blastradius.snapshot_service import ensure_graph_state


def _init_repo(repo: Path) -> None:
    files = {
        "pkg/__init__.py": "from .types import User, UserAlias\n",
        "pkg/types.py": (
            "from dataclasses import dataclass\n\n"
            "@dataclass\nclass User:\n    name: str\n\n"
            "UserAlias = User\n"
        ),
        "pkg/consumer.py": (
            "from dataclasses import asdict\n"
            "from pkg.types import User\n\n"
            "def emit(user: User) -> dict[str, str]:\n"
            "    return asdict(user)\n"
        ),
        "pkg/unrelated.py": "def unrelated() -> int:\n    return 1\n",
    }
    for rel, text in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repo, check=True)


def _edge_id(edge: object) -> tuple[object, ...]:
    return tuple(
        getattr(edge, field)
        for field in (
            "source_file", "source_name", "source_line", "source_key",
            "target_file", "target_name", "target_key", "edge_type",
            "confidence", "candidate_group",
        )
    )


def _semantic_edges(repo: Path) -> list[tuple[object, ...]]:
    facts = index_repo(repo)
    result = resolve_references(facts, repo)
    return sorted(_edge_id(edge) for edge in result.edges)


def _graph_edges(graph: object) -> list[str]:
    import json

    def normalize(item: tuple[str, str, dict[str, object]]) -> str:
        source, target, attrs = item
        return json.dumps([source, target, attrs], sort_keys=True, default=str)

    return sorted(
        normalize(item) for item in graph.iter_edges()
    )


@pytest.mark.parametrize(
    ("relative", "replacement", "requires_full_fallback"),
    [
        ("pkg/consumer.py", "# harmless\n", False),
        ("pkg/consumer.py", "\n\n", False),
        ("pkg/unrelated.py", "# unrelated\n", False),
        ("pkg/types.py", "    name: str\n    age: int\n", True),
    ],
)
def test_structured_incremental_matches_independent_full_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str, replacement: str,
    requires_full_fallback: bool,
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    ensure_graph_state(repo, persist_cache=True)
    path = repo / relative
    original = path.read_text(encoding="utf-8")
    if relative == "pkg/types.py":
        path.write_text(original.replace("    name: str\n", replacement), encoding="utf-8")
    else:
        path.write_text(replacement + original, encoding="utf-8")

    full_calls = 0
    real_resolver = snapshot_service.resolve_references

    def counted_resolver(*args: object, **kwargs: object) -> object:
        nonlocal full_calls
        full_calls += 1
        return real_resolver(*args, **kwargs)

    monkeypatch.setattr(snapshot_service, "resolve_references", counted_resolver)
    graph, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert full_calls == (1 if requires_full_fallback else 0)
    assert sorted(_edge_id(edge) for edge in graph.resolution.edges) == _semantic_edges(repo)
    if not requires_full_fallback:
        assert any(edge.edge_type == "structured_use" for edge in graph.resolution.edges)

    cold = tmp_path / "cold"
    shutil.copytree(repo, cold, ignore=shutil.ignore_patterns(".blastradius", "__pycache__"))
    cold_graph, _, _ = ensure_graph_state(cold, persist_cache=False)
    assert _graph_edges(graph) == _graph_edges(cold_graph)
    assert sorted(_edge_id(edge) for edge in cold_graph.resolution.edges) == _semantic_edges(cold)


def test_contract_scope_uses_persisted_reverse_index_without_edge_hydration() -> None:
    res = SimpleNamespace(
        _prebuilt_graph={
            "dependency_file_index": {
                "direct": {"pkg/types.py": ["pkg/consumer.py"]},
                "candidate": {"User": ["pkg/candidate.py"]},
            },
            "node_rows": [],
        },
        _lazy_raw_edges_loader=lambda: pytest.fail("canonical edges were hydrated"),
        edges=(),
    )

    direct, candidates = _build_rev_indexes(res)

    assert direct == {"pkg/types.py": {"pkg/consumer.py"}}
    assert candidates == {"User": {"pkg/candidate.py"}}


def test_clean_head_wins_over_stale_latest_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    ensure_graph_state(repo, persist_cache=True)
    consumer = repo / "pkg/consumer.py"
    original = consumer.read_bytes()
    consumer.write_bytes(original.replace(b"asdict(user)", b"asdict(user)  # dirty"))
    ensure_graph_state(repo, persist_cache=True)
    consumer.write_bytes(original)
    snapshot_service.invalidate_cached_graph_state(repo)

    calls = 0
    real_resolver = snapshot_service.resolve_references

    def counted_resolver(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return real_resolver(*args, **kwargs)

    monkeypatch.setattr(snapshot_service, "resolve_references", counted_resolver)
    ensure_graph_state(repo, persist_cache=True)
    assert calls == 0


def test_dirty_graph_reconstructs_from_head_without_second_snapshot_pair(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    ensure_graph_state(repo, persist_cache=True)
    consumer = repo / "pkg/consumer.py"
    consumer.write_bytes(consumer.read_bytes().replace(b"asdict(user)", b"asdict(user)  # dirty"))
    snapshot_service.invalidate_cached_graph_state(repo)
    dirty_graph, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert any(edge.edge_type == "structured_use" for edge in dirty_graph.resolution.edges)

    with sqlite3.connect(repo / ".blastradius" / "cache.sqlite") as connection:
        slots = dict(connection.execute("SELECT slot, blob_key FROM snapshot_slots"))
        blob_count = connection.execute("SELECT COUNT(*) FROM snapshot_blobs").fetchone()[0]
    assert "latest" in slots and "latest_edges" in slots
    if "clean_head" in slots:
        assert slots["latest"] == slots["clean_head"]
    if "clean_head_edges" in slots:
        assert slots["latest_edges"] == slots["clean_head_edges"]
    assert blob_count >= 1

    snapshot_service.invalidate_cached_graph_state(repo)
    restored_graph, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert sorted(_graph_edges(dirty_graph)) == sorted(_graph_edges(restored_graph))


def test_head_restore_copies_clean_head_into_latest(tmp_path: Path) -> None:
    from blastradius.snapshot_sync import try_build_from_prebuilt_or_inc

    calls: list[dict[str, object]] = []
    clean = object()

    def load_resolved(
        _repo: Path, _facts: str, _config: str, **kwargs: object
    ) -> tuple[object, object, object] | None:
        return (clean, object(), object()) if kwargs.get("baseline") else None

    def save_delta(_repo: Path, **kwargs: object) -> None:
        calls.append(kwargs)

    result = try_build_from_prebuilt_or_inc(
        repo_root=tmp_path, file_facts={}, prior_hashes={}, effective_hashes={},
        facts_digest="facts", config_digest="config", changed=set(), deleted=set(),
        disk_flags={}, prior_resolution=None, prior_ownership=None,
        prior_prebuilt=None, prior_config_matches=True, cache_write_ok=True,
        build_graph_fn=lambda *args, **kwargs: args[0],
        load_resolved_fn=load_resolved,
        save_resolved_fn=lambda *args, **kwargs: None,
        digest_fn=lambda _items: "digest",
        resolve_inc_fn=lambda *args, **kwargs: None,
        serialize_fn=lambda _graph: {}, cached_graph=None, save_delta_fn=save_delta,
    )
    assert result[0] is clean
    assert calls == [{
        "copy_slots_from": [("latest", "clean_head"), ("latest_edges", "clean_head_edges")],
        "expected_facts_digest": "facts",
    }]


def test_exact_head_identity_precedes_dirty_latest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blastradius import sqlite_cache
    from blastradius.snapshot_sync import try_build_from_prebuilt_or_inc

    clean = object()
    dirty = object()
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        sqlite_cache,
        "load_sqlite_head_meta",
        lambda _repo: {"facts_digest": "facts", "config_digest": "config"},
    )

    def load_resolved(
        _repo: Path, _facts: str, _config: str, **kwargs: object
    ) -> tuple[object, object, dict[str, object]]:
        if kwargs.get("baseline"):
            return clean, object(), {"dependency_file_index_version": 2}
        return dirty, object(), {"dependency_file_index_version": 2}

    result = try_build_from_prebuilt_or_inc(
        repo_root=tmp_path, file_facts={}, prior_hashes={}, effective_hashes={},
        facts_digest="facts", config_digest="config", changed=set(), deleted=set(),
        disk_flags={}, prior_resolution=None, prior_ownership=None,
        prior_prebuilt=None, prior_config_matches=True, cache_write_ok=True,
        build_graph_fn=lambda *args, **kwargs: args[0],
        load_resolved_fn=load_resolved,
        save_resolved_fn=lambda *args, **kwargs: None,
        digest_fn=lambda _items: "digest",
        resolve_inc_fn=lambda *args, **kwargs: None,
        serialize_fn=lambda _graph: {}, cached_graph=None,
        save_delta_fn=lambda _repo, **kwargs: calls.append(kwargs),
    )
    assert result[0] is clean
    assert calls[0]["copy_slots_from"] == [
        ("latest", "clean_head"), ("latest_edges", "clean_head_edges")
    ]
