"""Tests for v0.5 post-edit verification and risk weight calibration."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from blastradius.cache import DEFAULT_FACTOR_MAX_POINTS, _CALIBRATION_VERSION
from blastradius.server import (
    _graph_cache,
    get_architecture_view as mcp_get_architecture_view,
    get_blast_radius as mcp_get_blast_radius,
    mcp,
    run_assess_change_risk,
    run_get_architecture_view,
    run_get_blast_radius,
    run_get_calibration_status,
    run_verify_edit_impact,
    verify_edit_impact as mcp_verify_edit_impact,
)
from blastradius.verify import parse_test_output, parse_unified_diff


def _run_coro_sync(coro: Any) -> Any:
    """Drive a non-blocking coroutine to completion without spawning an OS socket loop."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Expected coroutine to complete without yielding")


def _make_sample_repo(root: Path) -> None:
    (root / "pyproject.toml").write_text("[project]\nname='verify'\n", encoding="utf-8")
    (root / "tests").mkdir(exist_ok=True)
    (root / "core.py").write_text(
        "def compute(x: int) -> int:\n"
        "    return x * 2\n",
        encoding="utf-8",
    )
    (root / "api.py").write_text(
        "from core import compute\n\n"
        "def handle(x: int) -> int:\n"
        "    return compute(x)\n",
        encoding="utf-8",
    )
    (root / "unused_caller.py").write_text(
        "from core import compute\n\n"
        "def other() -> int:\n"
        "    return compute(5)\n",
        encoding="utf-8",
    )
    (root / "dynamic_extra.py").write_text(
        "def hidden_dynamic():\n"
        "    return 42\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_api.py").write_text(
        "from api import handle\n\n"
        "def test_handle():\n"
        "    assert handle(2) == 4\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_dynamic.py").write_text(
        "from dynamic_extra import hidden_dynamic\n\n"
        "def test_dyn():\n"
        "    assert hidden_dynamic() == 42\n",
        encoding="utf-8",
    )


def test_parse_unified_diff_crlf_deletion_and_containment(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)
    diff = (
        "diff --git a/core.py b/core.py\r\n"
        "--- a/core.py\r\n"
        "+++ b/core.py\r\n"
        "@@ -1,2 +2,2 @@\r\n"
        "-    return x * 2\r\n"
        "+    return x * 3\r\n"
        "diff --git a/unused_caller.py b/unused_caller.py\r\n"
        "--- a/unused_caller.py\r\n"
        "+++ /dev/null\r\n"
        "@@ -1,4 +0,0 @@\r\n"
        "diff --git a/../../outside.py b/../../outside.py\r\n"
        "--- a/../../outside.py\r\n"
        "+++ b/../../outside.py\r\n"
        "@@ -1 +1 @@\r\n"
        "+bad\r\n"
    )
    hunks, warnings = parse_unified_diff(diff, tmp_path)
    by_file = {h.file: h for h in hunks}
    assert by_file["core.py"].lines == [2, 3]
    assert by_file["unused_caller.py"].is_deleted is True
    assert "../../outside.py" not in by_file
    assert any("outside repo_root" in w for w in warnings)


def test_parse_test_output_pytest_and_vitest(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "App.test.tsx").write_text("test('a', () => {});\n", encoding="utf-8")
    (tmp_path / "src" / "Util.test.ts").write_text("test('u', () => {});\n", encoding="utf-8")

    output = (
        "PASSED tests/test_api.py::test_handle\n"
        "FAILED tests/test_dynamic.py::test_dyn - AssertionError\n"
        "FAIL src/App.test.tsx\n"
        "PASS src/Util.test.ts\n"
        "FAILED ../../outside/test_bad.py::test_x\n"
    )
    summary = parse_test_output(output, tmp_path)
    assert summary.runner == "mixed"
    assert summary.failed_files == ["src/App.test.tsx", "tests/test_dynamic.py"]
    assert summary.passed_files == ["src/Util.test.ts", "tests/test_api.py"]
    assert any("outside repo_root" in w for w in summary.warnings)


def test_verify_edit_impact_metrics_and_git_diff(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)
    # Verify non-git warning when diff_text omitted
    _graph_cache.clear()
    no_git = run_verify_edit_impact(filepath="core.py", modified_lines=1, repo_path=str(tmp_path))
    assert "error" not in no_git
    assert any("git diff unavailable" in w for w in no_git.get("warnings", []))

    # Initialize git repo, commit baseline, then edit core.py and api.py
    subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "ci@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "CI"],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    run_get_blast_radius("core.py", "1-2", repo_path=str(tmp_path))
    (tmp_path / "core.py").write_text("def compute(x: int) -> int:\n    return x * 3\n", "utf-8")
    (tmp_path / "api.py").write_text(
        "from core import compute\n\ndef handle(x: int) -> int:\n    return compute(x) + 1\n",
        "utf-8",
    )
    (tmp_path / "dynamic_extra.py").write_text(
        "def hidden_dynamic():\n    return 99\n",
        "utf-8",
    )

    pytest_out = (
        "FAILED tests/test_api.py::test_handle\n"
        "FAILED tests/test_dynamic.py::test_dyn\n"
    )
    _graph_cache.clear()
    res = run_verify_edit_impact(
        filepath="core.py",
        modified_lines="1-2",
        test_output=pytest_out,
        repo_path=str(tmp_path),
    )
    assert "error" not in res
    assert res["runner"] == "pytest"
    assert res["hit_files"] == ["api.py"]
    assert res["missed_files"] == ["dynamic_extra.py"]
    assert res["unmodified_predicted_files"] == ["unused_caller.py"]
    assert res["file_recall"] == 0.5
    assert res["file_precision"] == 0.5
    assert res["predicted_test_hits"] == ["tests/test_api.py"]
    assert res["missed_test_files"] == ["tests/test_dynamic.py"]
    assert res["test_recall"] == 0.5
    assert {d["kind"]: d["reason"] for d in res["missed_diagnostics"]} == {
        "source_file": "not_statically_visible",
        "test_file": "not_statically_visible",
    }


def test_calibration_threshold_bounds_and_readonly_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_sample_repo(tmp_path)
    _graph_cache.clear()

    diff_text = (
        "--- a/core.py\n"
        "+++ b/core.py\n"
        "@@ -2,1 +2,1 @@\n"
        "-    return x * 2\n"
        "+    return x * 4\n"
        "--- a/api.py\n"
        "+++ b/api.py\n"
        "@@ -4,1 +4,1 @@\n"
        "-    return compute(x)\n"
        "+    return compute(x) + 1\n"
    )

    run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))

    # Fewer than 5 runs -> calibration inactive and warning emitted when calibrated=True
    for _ in range(4):
        rec = run_verify_edit_impact(
            diff_text=diff_text,
            test_output="FAILED tests/test_api.py::test_handle\n",
            record_calibration=True,
            repo_path=str(tmp_path),
        )
        assert rec["calibration_recorded"] is True

    status_early = run_get_calibration_status(repo_path=str(tmp_path))
    assert status_early["active"] is False
    assert status_early["runs_count"] == 4
    assert status_early["calibrated_weights"] == DEFAULT_FACTOR_MAX_POINTS

    risk_inactive = run_assess_change_risk(
        "core.py", 1, repo_path=str(tmp_path), calibrated=True
    )
    assert risk_inactive["calibrated"] is False
    assert any("calibration inactive" in w for w in risk_inactive.get("warnings", []))

    # 5th run activates calibration
    rec5 = run_verify_edit_impact(
        diff_text=diff_text,
        test_output="FAILED tests/test_api.py::test_handle\n",
        record_calibration=True,
        repo_path=str(tmp_path),
    )
    assert rec5["calibration_recorded"] is True

    cal_file = tmp_path / ".blastradius" / "calibration.json"
    assert cal_file.is_file()
    assert (tmp_path / ".blastradius" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    cal_raw = json.loads(cal_file.read_text(encoding="utf-8"))
    assert cal_raw["_version"] == _CALIBRATION_VERSION
    assert cal_raw["runs_count"] == 5

    status = run_get_calibration_status(repo_path=str(tmp_path))
    assert status["active"] is True
    weights = status["calibrated_weights"]
    assert sum(weights.values()) == 100
    for fname, base in DEFAULT_FACTOR_MAX_POINTS.items():
        assert int(base * 0.5) <= weights[fname] <= round(base * 1.5) + 1

    risk_default = run_assess_change_risk(
        "core.py", 1, repo_path=str(tmp_path), calibrated=False
    )
    risk_cal = run_assess_change_risk(
        "core.py", 1, repo_path=str(tmp_path), calibrated=True
    )
    assert risk_default["calibrated"] is False
    assert risk_cal["calibrated"] is True
    assert sum(f["max_points"] for f in risk_cal["factors"]) == 100

    # Read-only fallback warning when save_calibration fails
    monkeypatch.setattr("blastradius.verify.save_calibration", lambda *_a, **_kw: False)
    ro_res = run_verify_edit_impact(
        diff_text=diff_text,
        record_calibration=True,
        repo_path=str(tmp_path),
    )
    assert ro_res["calibration_recorded"] is False
    assert any("could not persist calibration.json" in w for w in ro_res.get("warnings", []))


def test_verify_truncation_errors_determinism_and_mcp_wiring(tmp_path: Path) -> None:
    _make_sample_repo(tmp_path)
    _graph_cache.clear()

    bad_cap = run_verify_edit_impact(
        filepath="core.py", modified_lines=1, repo_path=str(tmp_path), cap=0
    )
    assert "error" in bad_cap and bad_cap["truncated"] is False

    bad_path = run_verify_edit_impact(
        filepath="../outside.py", modified_lines=1, repo_path=str(tmp_path)
    )
    assert "error" in bad_path and bad_path["truncated"] is False

    diff_text = (
        "--- a/core.py\n"
        "+++ b/core.py\n"
        "@@ -2,1 +2,1 @@\n"
        "-    return x * 2\n"
        "+    return x * 3\n"
        "--- a/api.py\n"
        "+++ b/api.py\n"
        "@@ -4,1 +4,1 @@\n"
        "-    return compute(x)\n"
        "+    return compute(x) + 1\n"
        "--- a/unused_caller.py\n"
        "+++ b/unused_caller.py\n"
        "@@ -4,1 +4,1 @@\n"
        "-    return compute(5)\n"
        "+    return compute(6)\n"
    )
    run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    capped = run_verify_edit_impact(
        filepath="core.py",
        modified_lines=1,
        diff_text=diff_text,
        repo_path=str(tmp_path),
        cap=1,
    )
    assert capped["truncated"] is True
    assert len(capped["hit_files"]) == 1

    first = json.dumps(
        run_verify_edit_impact(
            filepath="core.py", modified_lines=1, diff_text=diff_text, repo_path=str(tmp_path)
        )
    )
    second = json.dumps(
        run_verify_edit_impact(
            filepath="core.py", modified_lines=1, diff_text=diff_text, repo_path=str(tmp_path)
        )
    )
    assert first == second

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mcp_v = _run_coro_sync(
            mcp_verify_edit_impact(
                filepath="core.py",
                modified_lines=1,
                diff_text=diff_text,
                repo_path=str(tmp_path),
            )
        )
        mcp_s = _run_coro_sync(
            mcp_get_architecture_view(view="calibration", repo_path=str(tmp_path))
        )
        mcp_r = _run_coro_sync(
            mcp_get_blast_radius("core.py", 1, repo_path=str(tmp_path), calibrated=False)
        )
    assert buf.getvalue() == ""
    assert mcp_v["file_recall"] == 1.0
    assert mcp_s["runs_count"] == 0
    assert mcp_s["view"] == "calibration"
    assert mcp_r["calibrated"] is False
    cal_view = run_get_architecture_view(view="calibration", repo_path=str(tmp_path))
    assert cal_view["runs_count"] == 0

    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert {"verify_edit_impact", "get_architecture_view", "get_blast_radius"}.issubset(tool_names)
