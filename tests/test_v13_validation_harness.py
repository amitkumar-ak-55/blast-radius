"""Tests for v1.3 validation manifest, telemetry schema, and contract suite."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.v13_telemetry import (
    MetricValue,
    RunProvenance,
    TrialTelemetry,
    UsageMetrics,
    VerificationRecord,
    compute_paired_summary,
)


def _make_trial(
    pair_idx: int,
    arm: str,
    *,
    passed: bool = True,
    wall: MetricValue = 10.0,
    uncached: MetricValue = 1000,
) -> TrialTelemetry:
    prov = RunProvenance(
        repo_commit="abc123",
        execution_root=".",
        app_root="backend",
        blastradius_version="1.2.0",
        arm=arm,
        mcp_profile="core" if arm == "v13_compact" else "none",
        output_profile="compact" if arm == "v13_compact" else "none",
        cache_state="cold",
    )
    usage = UsageMetrics(
        wall_time_s=wall,
        uncached_input_tokens=uncached,
    )
    ver = VerificationRecord(
        agent_checks=[{"tool": "pytest", "ok": True}],
        grader_checks=[{"check": "contract_checks", "ok": passed}],
        stray_generated_files=[],
        independently_correct=passed,
    )
    return TrialTelemetry(
        task_id="task4_cross_layer_prefix",
        pair_index=pair_idx,
        provenance=prov,
        usage=usage,
        verification=ver,
    )


def test_v13_manifest_separates_backend_and_monorepo_roots() -> None:
    """Manifest parses cleanly and keeps task1_backend_root and task1_monorepo_root distinct."""
    manifest_path = Path(__file__).resolve().parents[1] / "benchmarks" / "v13_manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert data["baseline_blastradius_commit"] == "6f11da2"
    assert data["baseline_blastradius_version"] == "1.2.0"
    assert data["watch_fortress_commit"] == "355d7f9"

    tasks = data["tasks"]
    assert "task1_backend_root" in tasks
    assert "task1_monorepo_root" in tasks
    assert tasks["task1_backend_root"]["execution_root"] == "backend"
    assert tasks["task1_monorepo_root"]["execution_root"] == "."
    assert (
        tasks["task1_backend_root"]["target_file"]
        != tasks["task1_monorepo_root"]["target_file"]
    )
    assert set(data["arms"]) == {"plain", "routing_only", "v13_compact"}


def test_telemetry_unavailable_discipline_and_agent_vs_grader_separation() -> None:
    """Missing host metrics default to 'unavailable', and agent/grader checks stay separate."""
    trial = _make_trial(0, "plain", wall=12.5, uncached="unavailable")
    d = trial.to_dict()
    assert d["usage"]["model_visible_bytes"] == "unavailable"
    assert d["usage"]["cached_input_tokens"] == "unavailable"
    assert d["usage"]["time_to_first_edit_ms"] == "unavailable"
    assert d["usage"]["uncached_input_tokens"] == "unavailable"
    assert d["verification"]["agent_checks"] != d["verification"]["grader_checks"]


def test_paired_summary_pilot_vs_release_candidate_and_medians() -> None:
    """PairedArmSummary marks <10 pairs as pilot, >=10 as release_candidate, exact medians."""
    a_3 = [_make_trial(i, "plain", passed=(i < 2), wall=10.0, uncached=1000) for i in range(3)]
    b_3 = [_make_trial(i, "v13_compact", passed=True, wall=8.0, uncached=700) for i in range(3)]
    s3 = compute_paired_summary("plain", "v13_compact", a_3, b_3)
    assert s3.pair_count == 3
    assert s3.certification_status == "pilot"
    assert s3.pass_rate_a == 0.6667
    assert s3.pass_rate_b == 1.0
    assert s3.median_wall_time_delta_pct == -20.0
    assert s3.median_uncached_input_delta_pct == -30.0
    assert s3.cached_input_reported is False

    a_10 = [_make_trial(i, "plain", passed=True, wall=10.0, uncached=1000) for i in range(10)]
    b_10 = [_make_trial(i, "v13_compact", passed=True, wall=9.0, uncached=800) for i in range(10)]
    s10 = compute_paired_summary("plain", "v13_compact", a_10, b_10)
    assert s10.pair_count == 10
    assert s10.certification_status == "release_candidate"


def test_v13_offline_contract_suite_passes_all_eight_scenarios() -> None:
    """Offline $0 Task 4 & Task 5 contract suite achieves 1.0 precision/recall and parity."""
    from benchmarks.v13_contract_suite import run_v13_contract_suite

    suite = run_v13_contract_suite()
    assert suite["scenario_count"] == 8
    assert suite["all_passed"] is True
    assert suite["confirmed_break_precision"] == 1.0
    assert suite["seeded_break_recall"] == 1.0
    assert suite["compact_delivery_parity"] is True
    assert suite["cli_delivery_parity"] is True
    by_id = {s["id"]: s for s in suite["scenarios"]}
    assert by_id["seeded_prefix_break"]["expected_outcome"] == "confirmed_break"
    assert by_id["coordinated_migration"]["expected_outcome"] == "no_new_break"
    assert by_id["dynamic_origin_indeterminate"]["overall_status"] == "indeterminate"
    assert by_id["dynamic_origin_indeterminate"]["unknown_scope_count"] >= 1


def test_readonly_external_probe_preserves_existing_coverage_map_sentinel(
    tmp_path: Path,
) -> None:
    """Pure in-memory external probe never unlinks or modifies .blastradius/coverage_map.json."""
    from benchmarks.run_v13_validation import _in_memory_direct_route_sites

    repo = tmp_path / "ext_repo"
    (repo / "auth").mkdir(parents=True)
    (repo / "api").mkdir(parents=True)
    (repo / ".blastradius").mkdir(parents=True)
    sentinel = b'{"sentinel": "must_survive_untouched"}'
    cov_path = repo / ".blastradius" / "coverage_map.json"
    cov_path.write_bytes(sentinel)
    (repo / "auth" / "security.py").write_text(
        "def require_permission(role: str):\n    return role\n", encoding="utf-8"
    )
    (repo / "api" / "routes_items.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from auth.security import require_permission\n"
        "router = APIRouter()\n"
        '@router.get("/items")\n'
        'def items(_=Depends(require_permission("admin"))):\n'
        "    return []\n",
        encoding="utf-8",
    )

    sites, mounted = _in_memory_direct_route_sites(repo, "auth/security.py", 1)
    assert ("api/routes_items.py", 5) in sites
    assert ("GET", "/items") in mounted
    assert cov_path.is_file()
    assert cov_path.read_bytes() == sentinel


def test_fail_closed_gate_rejects_failed_indeterminate_control() -> None:
    """Gate fails closed when any scenario fails even if precision/recall equal 1.0."""
    from benchmarks.run_v13_validation import _evaluate_all_gates

    manifest_path = Path(__file__).resolve().parents[1] / "benchmarks" / "v13_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    scenario_ids = [
        s
        for tid in ("task4_cross_layer_prefix", "task5_signature_counterexample")
        for s in manifest["tasks"][tid]["scenarios"]
    ]
    fake_suite = {
        "confirmed_break_precision": 1.0,
        "seeded_break_recall": 1.0,
        "compact_delivery_parity": True,
        "cli_delivery_parity": True,
        "scenarios": [
            {"id": sid, "passed": (sid != "dynamic_origin_indeterminate")}
            for sid in scenario_ids
        ],
    }
    fake_wire = {"full_schema": {"tool_count": 5, "est_tokens": 964}}
    assert _evaluate_all_gates(fake_suite, fake_wire, manifest) is False


def test_telemetry_empty_pairs_arm_mismatch_duplicates_and_live_plan() -> None:
    """Empty pairs report unavailable; wrong-arm/duplicate raise ValueError; live provenance."""
    import pytest
    from benchmarks.run_v13_validation import _build_live_pilot_plan

    empty = compute_paired_summary("plain", "v13_compact", [], [])
    assert empty.pass_rate_a == "unavailable"
    assert empty.pass_rate_b == "unavailable"

    with pytest.raises(ValueError, match="Expected arm"):
        compute_paired_summary("plain", "v13_compact", [_make_trial(0, "v13_compact")], [])

    with pytest.raises(ValueError, match="Duplicate trial key"):
        compute_paired_summary(
            "plain", "v13_compact", [_make_trial(0, "plain"), _make_trial(0, "plain")], []
        )

    manifest_path = Path(__file__).resolve().parents[1] / "benchmarks" / "v13_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plan = _build_live_pilot_plan(manifest)
    by_task = {t["task_id"]: t["provenance"] for t in plan["telemetry_templates"]}
    from blastradius import __version__

    for task in ("task4_cross_layer_prefix", "task5_signature_counterexample"):
        assert by_task[task]["repo_commit"] == "unavailable"
        assert by_task[task]["fixture_source"] == "offline_deterministic_fixture"
        assert by_task[task]["blastradius_version"] == __version__
    assert by_task["task2_jsx_rename"]["blastradius_version"] == "1.2.0"
    assert by_task["task2_jsx_rename"]["repo_commit"] == manifest["watch_fortress_commit"]
