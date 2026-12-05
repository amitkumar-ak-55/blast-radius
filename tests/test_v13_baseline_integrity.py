"""Regression tests for v1.1.3 pre-edit baseline integrity and cache containment."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from blastradius.cache import load_pre_edit_snapshot
from blastradius.server import (
    _graph_cache,
    ensure_graph_state,
    run_assess_change_risk,
    run_get_blast_radius,
    run_verify_edit_impact,
)


def _write_repo(root: Path) -> None:
    (root / "pyproject.toml").write_text("[project]\nname='baseline'\n", encoding="utf-8")
    (root / "core.py").write_text(
        "def alpha(x: int) -> int:\n"
        "    return x + 1\n"
        "\n"
        "def beta(x: int) -> int:\n"
        "    return x + 2\n",
        encoding="utf-8",
    )
    (root / "api.py").write_text(
        "from core import alpha, beta\n"
        "\n"
        "def handle_a(x: int) -> int:\n"
        "    return alpha(x)\n"
        "\n"
        "def handle_b(x: int) -> int:\n"
        "    return beta(x)\n",
        encoding="utf-8",
    )
    tests = root / "tests"
    tests.mkdir()
    (tests / "test_api.py").write_text(
        "from api import handle_a, handle_b\n"
        "\n"
        "def test_handles():\n"
        "    assert handle_a(1) == 2\n"
        "    assert handle_b(1) == 3\n",
        encoding="utf-8",
    )


def test_symbol_deletion_uses_persisted_pre_edit_baseline(tmp_path: Path) -> None:
    """Deleting a symbol on disk must not erase the pre-edit edges used for recall."""
    _write_repo(tmp_path)
    _graph_cache.clear()

    query = run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    assert "error" not in query
    snap = load_pre_edit_snapshot(tmp_path, "core.py")
    assert snap is not None
    assert snap["target_symbols"] == ["core.alpha"]
    assert {site.file for site in snap["predicted_sites"]} >= {"api.py"}
    assert {test.file for test in snap["predicted_tests"]} >= {"tests/test_api.py"}

    (tmp_path / "core.py").write_text("# alpha removed\n", encoding="utf-8")
    (tmp_path / "api.py").write_text(
        "from core import beta\n"
        "\n"
        "def handle_a(x: int) -> int:\n"
        "    return 0\n"
        "\n"
        "def handle_b(x: int) -> int:\n"
        "    return beta(x)\n",
        encoding="utf-8",
    )
    diff_text = (
        "--- a/core.py\n"
        "+++ b/core.py\n"
        "@@ -1,2 +0,0 @@\n"
        "-def alpha(x: int) -> int:\n"
        "-    return x + 1\n"
        "--- a/api.py\n"
        "+++ b/api.py\n"
        "@@ -4,1 +4,1 @@\n"
        "-    return alpha(x)\n"
        "+    return 0\n"
    )
    _graph_cache.clear()
    result = run_verify_edit_impact(
        filepath="core.py",
        modified_lines=1,
        diff_text=diff_text,
        repo_path=str(tmp_path),
        run_typecheck=False,
    )

    assert result["baseline_status"] == "available"
    assert result["target_files"] == ["core.py"]
    assert result["actual_changed_files"] == ["api.py", "core.py"]
    assert result["hit_files"] == ["api.py"]
    assert result["file_recall"] == 1.0
    assert result["file_precision"] == 1.0


def test_diff_only_without_baseline_reports_unavailable_without_metrics(tmp_path: Path) -> None:
    """A diff-only verification with no pre-edit query must not invent precision or recall."""
    _write_repo(tmp_path)
    _graph_cache.clear()
    diff_text = (
        "--- a/core.py\n"
        "+++ b/core.py\n"
        "@@ -2,1 +2,1 @@\n"
        "-    return x + 1\n"
        "+    return x + 3\n"
        "--- a/api.py\n"
        "+++ b/api.py\n"
        "@@ -4,1 +4,1 @@\n"
        "-    return alpha(x)\n"
        "+    return alpha(x) + 1\n"
    )
    result = run_verify_edit_impact(
        diff_text=diff_text,
        repo_path=str(tmp_path),
        run_typecheck=False,
    )

    assert result["baseline_status"] == "unavailable"
    assert result["target_files"] == []
    assert result["actual_changed_files"] == ["api.py", "core.py"]
    assert result["hit_files"] == []
    assert result["missed_files"] == []
    assert result["file_precision"] is None
    assert result["file_recall"] is None
    assert result["test_recall"] is None


def test_two_baselines_in_one_file_survive_and_ambiguous_diff_is_reported(
    tmp_path: Path,
) -> None:
    """Distinct edits in one file keep separate baselines; an unresolvable diff is ambiguous."""
    _write_repo(tmp_path)
    _graph_cache.clear()
    run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    run_get_blast_radius("core.py", 5, repo_path=str(tmp_path))

    session_path = (
        tmp_path / ".blastradius" / "sessions" / f"session_{os.getpid()}.json"
    )
    session = json.loads(session_path.read_text(encoding="utf-8"))
    assert sorted(snap["modified_lines"][0] for snap in session["snapshots"].values()) == [1, 5]

    (tmp_path / "core.py").unlink()
    _graph_cache.clear()
    diff_text = (
        "--- a/core.py\n"
        "+++ /dev/null\n"
        "@@ -1,5 +0,0 @@\n"
        "-def alpha(x: int) -> int:\n"
        "-    return x + 1\n"
        "-\n"
        "-def beta(x: int) -> int:\n"
        "-    return x + 2\n"
    )
    result = run_verify_edit_impact(
        diff_text=diff_text,
        repo_path=str(tmp_path),
        run_typecheck=False,
    )

    assert result["baseline_status"] == "ambiguous"
    assert result["file_precision"] is None
    assert result["file_recall"] is None
    assert result["test_recall"] is None

    explicit = run_verify_edit_impact(
        filepath="core.py",
        modified_lines=[1, 5],
        diff_text=diff_text,
        repo_path=str(tmp_path),
        run_typecheck=False,
    )
    assert explicit["baseline_status"] == "ambiguous"
    assert explicit["file_precision"] is None
    assert explicit["file_recall"] is None


def test_baseline_is_not_borrowed_from_another_session_or_worktree(tmp_path: Path) -> None:
    """The advisory active_session pointer never supplies another session's baseline."""
    main = tmp_path / "main"
    main.mkdir()
    _write_repo(main)
    other = tmp_path / "other"
    other.mkdir()
    _write_repo(other)
    _graph_cache.clear()

    run_get_blast_radius("core.py", 1, repo_path=str(main))
    pointer = json.loads(
        (main / ".blastradius" / "active_session.json").read_text(encoding="utf-8")
    )
    assert pointer["session_file"] == f"sessions/session_{os.getpid()}.json"
    assert load_pre_edit_snapshot(main, "core.py") is not None
    assert load_pre_edit_snapshot(main, "core.py", pid=os.getpid() + 1) is None
    assert load_pre_edit_snapshot(other, "core.py") is None


def test_error_payload_never_reports_low_risk(tmp_path: Path) -> None:
    """Failed lookups must expose unavailable risk instead of a misleading safe score."""
    _write_repo(tmp_path)
    _graph_cache.clear()

    missing = run_get_blast_radius("missing.py", 1, repo_path=str(tmp_path))
    assert "error" in missing
    assert missing["risk_status"] == "unavailable"
    assert missing["risk_level"] is None
    assert missing["risk_score"] is None

    out_of_range = run_assess_change_risk("core.py", 999, repo_path=str(tmp_path))
    assert "error" in out_of_range
    assert out_of_range["risk_status"] == "unavailable"
    assert out_of_range["risk_level"] is None
    assert out_of_range["risk_score"] is None


def test_symlinked_cache_directory_outside_repo_is_rejected(tmp_path: Path) -> None:
    """A ``.blastradius`` symlink escaping the worktree is rejected before any write."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo(repo)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, repo / ".blastradius", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this platform")

    with pytest.raises(OSError, match="outside the repository"):
        ensure_graph_state(repo)
    assert list(outside.iterdir()) == []
