"""Regressions for release-gate false greens and the compact response cap."""

import json
import subprocess
from pathlib import Path

import pytest

from benchmarks import run_v13_validation as validation
from benchmarks import v13_contract_suite as suite
from benchmarks.v13_contract_fixtures import ContractScenarioSpec
from blastradius.cli import main
from blastradius.compact_format import project_blast_radius_compact
from blastradius.response_budget import estimate_tokens


def test_missing_baseline_and_verified_empty_diff(tmp_path: Path, capsys) -> None:
    source = tmp_path / "app.py"
    source.write_text("def f(): return 1\nf()\n", encoding="utf-8")
    cmd = ["check", "--repo", str(tmp_path), "--json"]
    for flags, rc in [([], 0), (["--strict"], 1)]:
        assert main(cmd + flags) == rc
        result = json.loads(capsys.readouterr().out)
        assert result["overall_status"] == "indeterminate"
        assert result["unknown_scope_count"] == 1
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "app.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.org",
                    "commit", "-qm", "baseline"], cwd=tmp_path, check=True)
    assert main(cmd + ["--strict"]) == 0
    assert json.loads(capsys.readouterr().out)["overall_status"] == "not_applicable"


def test_compact_warning_flood() -> None:
    result = project_blast_radius_compact(
        {"total_affected": 1, "affected": [{"file": "a.py", "line": 1, "confidence": "direct"}],
         "warnings": ["w" * 80] * 50, "layer_2_modules": ["z.py"]},
        max_tokens=240, profile="core",
    )
    assert estimate_tokens(result) <= 240
    assert result["omitted_by_category"] == {"warnings": 50}
    assert result["layer_2_modules"] == ["z.py"]
    assert len(result["sites_by_file"]["a.py"]) == 1
    assert result.get("omitted_direct_sites", 0) == 0
    assert "get_blast_radius" in result["recovery_hint"]


@pytest.mark.parametrize("bad_surface", ["all", "full", "compact", "cli", "inconsistent"])
def test_incomplete_negative_control_fails(bad_surface, monkeypatch) -> None:
    valid = {"overall_status": "compatible", "findings": [],
             "checked_scope_count": 0, "unknown_scope_count": 0}

    def report(surface):
        if bad_surface == "all":
            return {}
        if bad_surface == "inconsistent":
            return {**valid, "overall_status": "confirmed_break"}
        return {k: v for k, v in valid.items() if k != "findings" or surface != bad_surface}

    monkeypatch.setattr(suite, "run_verify_edit_impact", lambda **kw: {
        "contract_checks": report(kw.get("output_profile", "full"))
    })
    monkeypatch.setattr(suite, "_run_cli_check", lambda _: (0, report("cli")))
    spec = ContractScenarioSpec("negative", "test", "no_new_break", (), "app.py", lambda _: None)
    row, *_ = suite._eval_scenario(spec)
    assert row["passed"] is False


@pytest.mark.parametrize(("route", "pin", "passed"), [
    ("/api/assets", "abc1234", True), ("/api/assets/{id}", "abc1234", False),
    ("/api/assets", "wrong", False),
])
def test_external_gate_requires_exact_route_and_pin(tmp_path, monkeypatch, route, pin, passed):
    sites = {("backend/routes.py", i) for i in range(28)}
    monkeypatch.setattr(validation, "_ast_route_depends_oracle", lambda _: sites)
    monkeypatch.setattr(validation, "_in_memory_direct_route_sites",
                        lambda *a, **kw: (sites, {("GET", route)}))
    monkeypatch.setattr("blastradius.ts_project_scope.resolve_ts_projects_for_files",
                        lambda *a: {"matched_leaves": ("frontend/tsconfig.app.json",),
                                    "unverified_files": ()})
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "abc1234")
    assert validation._run_watch_fortress_readonly(tmp_path, pin)["passed"] is passed
