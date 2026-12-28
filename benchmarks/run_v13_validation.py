#!/usr/bin/env python3
"""Unified v1.3 validation runner: offline Task 4 & 5 contract suite + read-only probes."""

from __future__ import annotations

import argparse
import ast
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _ast_route_depends_oracle(
    backend_dir: Path, symbol_name: str = "require_permission"
) -> set[tuple[str, int]]:
    """Independent AST scan of backend route files for Depends(<symbol>(...)) sites."""
    oracle: set[tuple[str, int]] = set()
    for py_file in sorted(backend_dir.rglob("*.py")):
        rel = py_file.relative_to(backend_dir).as_posix()
        if "routes" not in rel:
            continue
        try:
            tree = ast.parse(py_file.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            is_dep = (isinstance(fn, ast.Name) and fn.id == "Depends") or (
                isinstance(fn, ast.Attribute) and fn.attr == "Depends"
            )
            if not is_dep or not node.args:
                continue
            arg0 = node.args[0]
            if isinstance(arg0, ast.Call):
                inner_fn = arg0.func
                if (isinstance(inner_fn, ast.Name) and inner_fn.id == symbol_name) or (
                    isinstance(inner_fn, ast.Attribute) and inner_fn.attr == symbol_name
                ):
                    oracle.add((f"backend/{rel}", int(getattr(arg0, "lineno", node.lineno))))
    return oracle


def _in_memory_direct_route_sites(
    root: Path, target_file: str, line: int, prefix_dir: str = ""
) -> tuple[set[tuple[str, int]], set[tuple[str, str]]]:
    """Run pure in-memory index -> resolve -> graph -> blast without touching .blastradius/."""
    from blastradius.blast import compute_blast_radius
    from blastradius.mounted_routes import mounted_server_endpoints
    from blastradius.graph import build_graph
    from blastradius.indexer import index_repo
    from blastradius.resolver import resolve_references

    facts = index_repo(root)
    res = resolve_references(facts, repo_root=root)
    graph = build_graph(res, facts, repo_root=root)
    blast = compute_blast_radius(target_file, [line], graph, repo_root=root)

    sites_out: set[tuple[str, int]] = set()
    for entry in blast.get("affected", []):
        if not isinstance(entry, dict):
            continue
        for site in entry.get("sites", []):
            if not isinstance(site, dict):
                continue
            sf = str(site.get("file", entry.get("file", "")))
            if "routes" in sf and site.get("confidence") == "direct":
                norm_f = f"{prefix_dir}/{sf}" if prefix_dir else sf
                sites_out.add((norm_f, int(site.get("line", entry.get("line", 0)))))

    mounted_routes = {
        (ep.method.upper(), ep.path)
        for ep in mounted_server_endpoints(facts.values(), res.resolved_routes)
    }
    return sites_out, mounted_routes


def _run_watch_fortress_readonly(wf_root: Path, expected_commit: str) -> dict[str, Any]:
    """Run strictly read-only in-memory oracle checks on Watch-Fortress (zero disk writes)."""
    from blastradius.ts_project_scope import resolve_ts_projects_for_files

    mono_sites, mounted_routes = _in_memory_direct_route_sites(
        wf_root, "backend/auth/security.py", 95
    )
    back_sites, _ = _in_memory_direct_route_sites(
        wf_root / "backend", "auth/security.py", 95, prefix_dir="backend"
    )
    ast_oracle = _ast_route_depends_oracle(wf_root / "backend")

    assets_get_mounted = ("GET", "/api/assets") in mounted_routes
    assets_prefix_mounted = any(
        m == "GET" and p.startswith("/api/assets") for m, p in mounted_routes
    )
    assets_rel = "frontend/src/pages/AssetsPage.tsx"
    ts_scope = resolve_ts_projects_for_files(wf_root, [assets_rel])
    matched_leaves = ts_scope.get("matched_leaves")
    unverified = ts_scope.get("unverified_files")
    ts_strict_ok = (
        matched_leaves == ("frontend/tsconfig.app.json",) and unverified == ()
    )

    try:
        actual_commit = subprocess.check_output(
            ["git", "-c", f"safe.directory={wf_root}", "-C", str(wf_root),
             "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        actual_commit = "unknown"

    cache_exists = (wf_root / ".blastradius").exists()
    sites_exact = mono_sites == back_sites == ast_oracle and len(mono_sites) == 28
    passed = (
        sites_exact and assets_get_mounted and actual_commit == expected_commit
        and ts_strict_ok and not cache_exists
    )
    return {
        "monorepo_root_direct_route_sites": len(mono_sites),
        "backend_root_direct_route_sites": len(back_sites),
        "ast_oracle_sites": len(ast_oracle),
        "exact_site_set_match": sites_exact,
        "assets_get_mounted": assets_get_mounted,
        "assets_prefix_mounted": assets_prefix_mounted,
        "assets_page_tsconfig": list(matched_leaves) if isinstance(matched_leaves, tuple) else [],
        "assets_page_unverified": list(unverified) if isinstance(unverified, tuple) else [],
        "actual_commit": actual_commit,
        "commit_matches_manifest": actual_commit == expected_commit,
        "blastradius_dir_exists": cache_exists,
        "passed": passed,
    }


def _wrapper_counts(root: Path) -> dict[str, Any]:
    """Count adapter calls using in-memory facts and exclude raw fetch observations."""
    from collections import Counter

    from blastradius.http_wrapper_trace import trace_http_wrapper_calls
    from blastradius.indexer import index_repo
    from blastradius.resolver import _resolve_ts_module_file

    facts = index_repo(root)
    calls = trace_http_wrapper_calls(
        facts, lambda f, m: _resolve_ts_module_file(f, m, facts, []), root,
    )
    wrappers = [c for c in calls if c.receiver != "fetch"]
    return {
        "resolved": sum(c.status == "resolved" for c in wrappers),
        "indeterminate": sum(c.status == "indeterminate" for c in wrappers),
        "resolved_methods": dict(sorted(Counter(
            c.method for c in wrappers if c.status == "resolved"
        ).items())),
    }


def _evaluate_all_gates(
    contract_suite: dict[str, Any],
    wire_and_schema: dict[str, Any],
    manifest: dict[str, Any],
    wf_res: dict[str, Any] | None = None,
) -> bool:
    """Fail-closed gate evaluator across manifest IDs, suite metrics, schema, and WF oracle."""
    expected_ids = {
        s
        for tid in ("task4_cross_layer_prefix", "task5_signature_counterexample")
        for s in manifest["tasks"][tid]["scenarios"]
    }
    scenarios = contract_suite.get("scenarios", [])
    actual_ids = {str(s.get("id")) for s in scenarios}
    full_schema = wire_and_schema.get("full_schema", {})

    checks = [
        expected_ids == actual_ids,
        bool(scenarios) and all(bool(s.get("passed")) for s in scenarios),
        contract_suite.get("confirmed_break_precision") == 1.0,
        contract_suite.get("seeded_break_recall") == 1.0,
        contract_suite.get("compact_delivery_parity") is True,
        contract_suite.get("cli_delivery_parity") is True,
        full_schema.get("tool_count") == 5,
        int(full_schema.get("est_tokens", 999999)) <= 964,
        True if wf_res is None else bool(wf_res.get("passed")),
    ]
    return all(checks)


def _build_live_pilot_plan(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return quota-safe minimal paired pilot plan with per-task provenance."""
    from benchmarks.v13_telemetry import (
        RunProvenance,
        TrialTelemetry,
        UsageMetrics,
        VerificationRecord,
    )

    from blastradius import __version__

    contrasts = [
        ("task4_cross_layer_prefix", "plain", "v13_compact"),
        ("task5_signature_counterexample", "plain", "v13_compact"),
        ("task2_jsx_rename", "plain", "routing_only"),
    ]
    templates: list[dict[str, Any]] = []
    for task_id, _arm_a, arm_b in contrasts:
        t_cfg = manifest["tasks"][task_id]
        repo_name = str(t_cfg.get("repo", ""))
        repo_commit = (
            str(manifest["watch_fortress_commit"])
            if repo_name == "Watch-Fortress"
            else "unavailable"
        )
        templates.append(
            TrialTelemetry(
                task_id=task_id,
                pair_index=0,
                provenance=RunProvenance(
                    repo_commit=repo_commit,
                    fixture_source=repo_name,
                    execution_root=str(t_cfg.get("execution_root", ".")),
                    app_root=str(t_cfg.get("app_root", ".")),
                    blastradius_version=(
                        __version__ if arm_b == "v13_compact"
                        else str(manifest["baseline_blastradius_version"])
                    ),
                    arm=arm_b,
                    mcp_profile=str(manifest["arms"][arm_b]["mcp_profile"]),
                    output_profile=str(manifest["arms"][arm_b]["output_profile"]),
                    cache_state="cold",
                ),
                usage=UsageMetrics(),
                verification=VerificationRecord(agent_checks=[], grader_checks=[]),
            ).to_dict()
        )
    return {
        "status": "pilot_plan_only",
        "pairs_per_contrast": 3,
        "total_paired_sessions": len(contrasts) * 3 * 2,
        "contrasts": [
            {"task_id": t, "arm_a": a, "arm_b": b, "pairs": 3} for t, a, b in contrasts
        ],
        "telemetry_templates": templates,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for v1.3 validation."""
    parser = argparse.ArgumentParser(description="Run BlastRadius v1.3 validation suite.")
    parser.add_argument("--out", type=Path, default=None, help="Output JSON file path.")
    parser.add_argument(
        "--watch-fortress",
        type=Path,
        default=None,
        help="Optional read-only Watch-Fortress repo root for two-root acceptance checks.",
    )
    parser.add_argument(
        "--live-plan",
        action="store_true",
        help="Print quota-safe paired pilot plan without spending API quota.",
    )
    args = parser.parse_args(argv)

    manifest_path = REPO_ROOT / "benchmarks" / "v13_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    if args.live_plan:
        payload = _build_live_pilot_plan(manifest)
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if args.out is not None:
            args.out.write_text(text, encoding="utf-8")
        else:
            print(text, end="")
        return 0

    from benchmarks.v13_contract_suite import measure_wire_and_schema, run_v13_contract_suite

    contract_suite = run_v13_contract_suite()
    wire_and_schema = measure_wire_and_schema()

    report: dict[str, Any] = {
        "manifest_version": manifest["manifest_version"],
        "contract_suite": contract_suite,
        "wire_and_schema": wire_and_schema,
    }

    wf_res: dict[str, Any] | None = None
    if args.watch_fortress is not None:
        wf_res = _run_watch_fortress_readonly(
            args.watch_fortress, str(manifest["watch_fortress_commit"])
        )
        wf_res["wrapper_calls"] = _wrapper_counts(args.watch_fortress)
        wf_res["passed"] = wf_res["passed"] and wf_res["wrapper_calls"]["resolved"] > 0
        report["watch_fortress_readonly"] = wf_res

    all_ok = _evaluate_all_gates(contract_suite, wire_and_schema, manifest, wf_res=wf_res)
    report["all_gates_passed"] = all_ok

    out_text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.out is not None:
        args.out.write_text(out_text, encoding="utf-8")
    else:
        print(out_text, end="")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
