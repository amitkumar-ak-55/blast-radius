"""Offline regression tests for genuine cache-reuse reporting (Task A)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from blastradius import snapshot_service as snapshots


def _git_commit(repo: Path) -> None:
    for cmd in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "T"],
        ["git", "add", "."],
        # Background maintenance can remove its lock between the two byte snapshots.
        ["git", "-c", "maintenance.auto=false", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(cmd, cwd=repo, check=True, capture_output=True)


def _write_source(repo: Path, text: str) -> None:
    (repo / "app.py").write_text(text, encoding="utf-8")


def _fresh_prepare(repo: Path) -> dict:
    """Run the real ``prepare --json`` CLI in a fresh subprocess."""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    command = [
        sys.executable, "-m", "blastradius", "prepare", "--repo", str(repo), "--json",
    ]
    result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=180)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_first_preparation_is_cold_build(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    assert behavior["mode"] == "cold_build", behavior
    assert behavior["persisted"] is True
    assert "app.py" in graph._file_facts


def test_repeated_unchanged_preparation_restores_persistent_cache(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    assert behavior["mode"] == "persistent_restoration", behavior
    assert behavior["changed_files"] == 0
    assert graph.node_count > 0


def test_fresh_process_reuses_persistent_state_without_reindex(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    first = _fresh_prepare(repo)
    assert first["cache_behavior"] == "cold_build", first
    assert first["persistent"] is True
    assert first["reused_existing_cache"] is False
    nodes = first["nodes"]
    # A fresh process must restore compatible persistent state, not reindex.
    second = _fresh_prepare(repo)
    assert second["cache_behavior"] == "persistent_restoration", second
    assert second["reused_existing_cache"] is True
    assert second["nodes"] == nodes


def test_single_file_modification_is_incremental_update(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    _write_source(repo, "def app(x):\n    return x + 1\n")
    _git_commit(repo)
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    assert behavior["mode"] == "incremental_update", behavior
    assert behavior["changed_files"] >= 1


def test_unchanged_content_restored_mtime_persists(tmp_path: Path) -> None:
    """Same content with restored mtime is fingerprint-identical.

    Persistent restoration, no rebuild.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    target = repo / "app.py"
    st = target.stat()
    os.utime(target, ns=(st.st_atime_ns + 1_000_000_000, st.st_mtime_ns + 1_000_000_000))
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    assert behavior["mode"] == "persistent_restoration", behavior
    assert behavior["changed_files"] == 0


def test_symbol_change_same_byte_length_triggers_incremental_reindex(tmp_path: Path) -> None:
    """Changing a symbol to a same-byte-length alias changes SHA-256 and the call graph."""
    repo = tmp_path / "repo"
    repo.mkdir()
    source = (
        "def alpha():\n"
        "    return 1\n"
        "\n"
        "def gamma():\n"
        "    return 1\n"
        "\n"
        "def beta():\n"
        "    return alpha()\n"
    )
    _write_source(repo, source)
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()

    target = repo / "app.py"
    original_bytes = target.read_bytes()
    original_sha = __import__("hashlib").sha256(original_bytes).hexdigest()
    original_mtime_ns = target.stat().st_mtime_ns
    original_size = target.stat().st_size

    graph_before, _, _ = snapshots.ensure_graph_state(repo)
    behavior_before = snapshots.last_cache_behavior()
    assert behavior_before["mode"] == "persistent_restoration", behavior_before

    # Change "alpha" (5 bytes) to "gamma" (5 bytes) in the call site only.
    changed_source = source.replace("return alpha()", "return gamma()", 1)
    assert changed_source != source
    _write_source(repo, changed_source)
    # Restore original timestamps exactly.
    os.utime(target, ns=(original_mtime_ns, original_mtime_ns))

    changed_bytes = target.read_bytes()
    changed_sha = __import__("hashlib").sha256(changed_bytes).hexdigest()
    assert changed_sha != original_sha, "content change must alter SHA-256"
    assert len(changed_bytes) == original_size, "same byte length"
    assert target.stat().st_mtime_ns == original_mtime_ns, "mtime restored"

    # Warm graph analysis must observe the changed source.
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    graph_after, _, _ = snapshots.ensure_graph_state(repo)
    behavior_after = snapshots.last_cache_behavior()
    assert behavior_after["mode"] == "incremental_update", behavior_after
    assert behavior_after["changed_files"] >= 1, behavior_after

    callers_alpha_after = {
        (c.file, c.line) for c in graph_after.get_callers("alpha")
    }
    callers_gamma_after = {
        (c.file, c.line) for c in graph_after.get_callers("gamma")
    }
    assert callers_gamma_after, "changed relationship must appear"
    assert not callers_alpha_after, "stale relationship must disappear"

    # Fresh-process restoration must observe the changed source.
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    command = [
        sys.executable, "-m", "blastradius", "prepare", "--repo", str(repo), "--json",
    ]
    result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=180)
    assert result.returncode == 0, result.stderr
    fresh_payload = json.loads(result.stdout)
    assert fresh_payload["cache_behavior"] in (
        "persistent_restoration", "incremental_update",
    ), fresh_payload
    assert fresh_payload["nodes"] == graph_after.node_count, fresh_payload

    # Restore original bytes and timestamps.
    target.write_bytes(original_bytes)
    os.utime(target, ns=(original_mtime_ns, original_mtime_ns))
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    graph_restored, _, _ = snapshots.ensure_graph_state(repo)
    callers_alpha_restored = {
        (c.file, c.line) for c in graph_restored.get_callers("alpha")
    }
    callers_gamma_restored = {
        (c.file, c.line) for c in graph_restored.get_callers("gamma")
    }
    assert callers_alpha_restored, "original relationship must return"
    assert not callers_gamma_restored, "changed relationship must vanish after revert"


def test_configuration_change_reuses_cache_not_cold_rebuild(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    (repo / "pyproject.toml").write_text('[project]\nname = "first"\n', encoding="utf-8")
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    (repo / "pyproject.toml").write_text('[project]\nname = "second"\n', encoding="utf-8")
    _git_commit(repo)
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    # Must not be a full cold rebuild; persistent state is reused.
    assert behavior["mode"] != "cold_build", behavior
    assert behavior["persisted"] is True


def test_dirty_configuration_change_keeps_single_persisted_graph_pair(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "export const value = 1;\n")
    (repo / "web").mkdir()
    tsconfig = repo / "web/tsconfig.json"
    tsconfig.write_text(
        '{"compilerOptions":{"paths":{"@lib/*":["./lib/*"]}}}\n',
        encoding="utf-8",
    )
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    tsconfig.write_text(
        '{"compilerOptions":{"paths":{"@lib/*":["./src/*"]}}}\n',
        encoding="utf-8",
    )
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    snapshots.ensure_graph_state(repo)

    with sqlite3.connect(repo / ".blastradius/cache.sqlite") as conn:
        blobs = conn.execute("SELECT COUNT(*) FROM snapshot_blobs").fetchone()[0]
        configs = conn.execute(
            "SELECT COUNT(DISTINCT config_digest) FROM snapshot_slots"
        ).fetchone()[0]
    assert blobs == 2
    assert configs == 1


def test_corrupted_sqlite_recovers_without_crash(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    db_path = repo / ".blastradius" / "cache.sqlite"
    assert db_path.is_file()
    db_path.write_bytes(b"corrupt-sqlite-header-truncated")
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    assert behavior["mode"] in ("cold_build", "corruption_recovery"), behavior
    assert "app.py" in graph._file_facts


def test_failed_persistence_falls_back_to_memory_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    snapshots.ensure_graph_state(repo)
    snapshots._graph_cache.clear()
    snapshots._disk_entries_cache.clear()
    snapshots._stat_cache.clear()
    call_count = {"n": 0}

    def failing_delta(*args, **kwargs):
        call_count["n"] += 1
        return False

    monkeypatch.setattr(snapshots, "save_sqlite_delta", failing_delta)
    # Edit a file so the run must write delta; persistence fails.
    _write_source(repo, "def app(x):\n    return x + 1\n")
    _git_commit(repo)
    graph, _, _ = snapshots.ensure_graph_state(repo)
    behavior = snapshots.last_cache_behavior()
    assert call_count["n"] >= 1, "persistence was attempted"
    assert behavior["persisted"] is False, behavior
    assert "app.py" in graph._file_facts


def test_prepare_json_output_reports_cache_behavior(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_source(repo, "def app():\n    return 1\n")
    _git_commit(repo)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    command = [sys.executable, "-m", "blastradius", "prepare", "--repo", str(repo), "--json"]
    result = subprocess.run(command, capture_output=True, text=True, env=env, timeout=180)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert "cache_behavior" in payload, payload
    assert payload["cache_behavior"] == "cold_build"
    assert payload["reused_existing_cache"] is False
    assert payload["persistent"] is True
    assert isinstance(payload["nodes"], int)
    assert isinstance(payload["edges"], int)
    assert isinstance(payload["elapsed_s"], float)


def test_prepare_does_not_modify_user_source(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    original = "def app():\n    return 1\n"
    _write_source(repo, original)
    _git_commit(repo)
    before = {
        p.relative_to(repo): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file() and ".blastradius" not in p.relative_to(repo).parts
    }
    snapshots.ensure_graph_state(repo)
    after = {
        p.relative_to(repo): p.read_bytes()
        for p in repo.rglob("*")
        if p.is_file() and ".blastradius" not in p.relative_to(repo).parts
    }
    assert before == after
    assert (repo / "app.py").read_text(encoding="utf-8") == original
