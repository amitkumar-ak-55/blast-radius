"""Deterministic $0 offline Task 4 & Task 5 contract benchmark suite and grader."""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from benchmarks.eval_modes import measure_mcp_schema_overhead
from benchmarks.v13_contract_fixtures import ContractScenarioSpec, get_v13_contract_scenarios
from blastradius.server import create_mcp_server, run_get_blast_radius, run_verify_edit_impact


def _break_ids(cc: dict[str, Any]) -> set[tuple[str, int, str]]:
    return {
        (str(f["file"]), int(f["line"]), str(f["kind"]))
        for f in cc.get("findings", [])
        if f.get("status") == "confirmed_break"
    }


def _valid_report(cc: Any) -> bool:
    statuses = ("compatible", "confirmed_break", "indeterminate")
    if not isinstance(cc, dict) or cc.get("overall_status") not in (*statuses, "not_applicable"):
        return False
    for key in ("checked_scope_count", "unknown_scope_count"):
        if type(cc.get(key)) is not int or cc[key] < 0:
            return False
    findings = cc.get("findings")
    if not isinstance(findings, list) or not all(
        isinstance(f, dict) and f.get("status") in statuses
        and isinstance(f.get("file"), str) and isinstance(f.get("kind"), str)
        and type(f.get("line")) is int for f in findings
    ):
        return False
    unknown = sum(f["status"] == "indeterminate" for f in findings)
    if cc["checked_scope_count"] != len(findings) - unknown or cc["unknown_scope_count"] < unknown:
        return False
    if any(f["status"] == "confirmed_break" for f in findings):
        return cc["overall_status"] == "confirmed_break"
    expected = ("indeterminate" if cc["unknown_scope_count"] else
                "compatible" if cc["checked_scope_count"] else "not_applicable")
    return cc["overall_status"] == expected


def _scope_counts(cc: dict[str, Any]) -> tuple[int, int]:
    return (int(cc.get("checked_scope_count", 0)), int(cc.get("unknown_scope_count", 0)))


def _run_cli_check(repo: Path) -> tuple[int, dict[str, Any]]:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = dict(os.environ, PYTHONPATH=str(src_dir))
    proc = subprocess.run(
        [
            sys.executable, "-m", "blastradius.cli", "check",
            "--repo", str(repo), "--json", "--include-indeterminate",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, payload


def _eval_scenario(spec: ContractScenarioSpec) -> tuple[dict[str, Any], int, int, int]:
    with tempfile.TemporaryDirectory(prefix=f"br_v13_{spec.id}_") as td:
        repo = Path(td)
        spec.setup(repo)

        v_full = run_verify_edit_impact(
            filepath=spec.verify_filepath, repo_path=str(repo), run_typecheck=False
        )
        v_comp = run_verify_edit_impact(
            filepath=spec.verify_filepath,
            repo_path=str(repo),
            run_typecheck=False,
            output_profile="compact",
        )
        cli_rc, cli_cc = _run_cli_check(repo)

        cc_full = v_full.get("contract_checks", {})
        cc_comp = v_comp.get("contract_checks", {})

        if not all(_valid_report(report) for report in (cc_full, cc_comp, cli_cc)):
            return {
                "id": spec.id, "passed": False, "overall_status": "invalid_report",
                "compact_parity": False, "cli_parity": False,
            }, 0, 0, len(spec.expected_breaks)

        full_b = _break_ids(cc_full)
        comp_b = _break_ids(cc_comp)
        cli_b = _break_ids(cli_cc)

        full_st = str(cc_full.get("overall_status", ""))
        comp_st = str(cc_comp.get("overall_status", ""))
        cli_st = str(cli_cc.get("overall_status", ""))

        full_cnt = _scope_counts(cc_full)
        comp_cnt = _scope_counts(cc_comp)
        cli_cnt = _scope_counts(cli_cc)

        compact_parity = (
            full_b == comp_b and full_st == comp_st and full_cnt == comp_cnt
        )
        cli_parity = (
            full_b == cli_b and full_st == cli_st and full_cnt == cli_cnt
        )

        expected_set = set(spec.expected_breaks)
        tp = len(full_b & expected_set)
        fp = len(full_b - expected_set)
        fn = len(expected_set - full_b)

        if spec.expected_outcome == "confirmed_break":
            outcome_ok = full_b == expected_set and fp == 0 and cli_rc == 1
        elif spec.expected_outcome == "indeterminate":
            outcome_ok = (
                full_st == "indeterminate"
                and full_cnt[1] >= 1
                and not full_b
                and cli_rc == 0
            )
        else:
            outcome_ok = not full_b and cli_rc == 0

        passed = outcome_ok and compact_parity and cli_parity
        row = {
            "id": spec.id,
            "task": spec.task,
            "expected_outcome": spec.expected_outcome,
            "overall_status": full_st,
            "checked_scope_count": full_cnt[0],
            "unknown_scope_count": full_cnt[1],
            "confirmed_break_count": len(full_b),
            "compact_parity": compact_parity,
            "cli_parity": cli_parity,
            "passed": passed,
        }
        return row, tp, fp, fn


def measure_wire_and_schema() -> dict[str, Any]:
    """Measure deterministic payload chars on a temp copy of fullstack_rbac_repo."""
    rbac_src = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "fullstack_rbac_repo"
    with tempfile.TemporaryDirectory(prefix="br_wire_rbac_") as td:
        rbac_copy = Path(td) / "rbac"
        shutil.copytree(rbac_src, rbac_copy)
        full_res = run_get_blast_radius("backend/app/deps.py", 29, repo_path=str(rbac_copy))
        comp_res = run_get_blast_radius(
            "backend/app/deps.py", 29, repo_path=str(rbac_copy), output_profile="compact"
        )
    full_schema = measure_mcp_schema_overhead()
    core_srv = create_mcp_server(profile="core", output_profile="compact")
    core_tools = list(core_srv._tool_manager.list_tools())
    core_payload = json.dumps(
        [
            {"description": t.description, "inputSchema": t.parameters, "name": t.name}
            for t in sorted(core_tools, key=lambda x: x.name)
        ],
        sort_keys=True,
    )
    return {
        "full_payload_chars": len(json.dumps(full_res, sort_keys=True, separators=(",", ":"))),
        "compact_payload_chars": len(json.dumps(comp_res, sort_keys=True, separators=(",", ":"))),
        "full_schema": full_schema,
        "core_schema": {
            "tool_count": len(core_tools),
            "chars": len(core_payload),
            "est_tokens": math.ceil(len(core_payload) / 3.8),
        },
    }


def run_v13_contract_suite() -> dict[str, Any]:
    """Run all 8 deterministic Task 4 & Task 5 scenarios across full, compact, and CLI."""
    scenarios: list[dict[str, Any]] = []
    tp_total = 0
    fp_total = 0
    fn_total = 0

    for spec in get_v13_contract_scenarios():
        row, tp, fp, fn = _eval_scenario(spec)
        scenarios.append(row)
        tp_total += tp
        fp_total += fp
        fn_total += fn

    precision = round(tp_total / (tp_total + fp_total), 4) if (tp_total + fp_total) > 0 else 0.0
    recall = round(tp_total / (tp_total + fn_total), 4) if (tp_total + fn_total) > 0 else 0.0
    indet_cnt = sum(1 for s in scenarios if s["overall_status"] == "indeterminate")
    indet_rate = round(indet_cnt / len(scenarios), 4) if scenarios else 0.0

    return {
        "confirmed_break_precision": precision,
        "seeded_break_recall": recall,
        "indeterminate_rate": indet_rate,
        "compact_delivery_parity": all(bool(s["compact_parity"]) for s in scenarios),
        "cli_delivery_parity": all(bool(s["cli_parity"]) for s in scenarios),
        "scenario_count": len(scenarios),
        "all_passed": all(bool(s["passed"]) for s in scenarios),
        "scenarios": scenarios,
    }
