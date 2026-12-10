"""Hidden contracts query and explainable change-risk scoring (v0.4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from blastradius.architecture import _boundary_for_file, _has_entry_decorator
from blastradius.blast import (
    DEFAULT_CAP,
    _compute_blast_radius_full,
    normalize_rel_filepath,
    normalize_scope,
    parse_modified_lines,
)
from blastradius.cache import (
    DEFAULT_FACTOR_MAX_POINTS,
    MIN_CALIBRATION_RUNS,
    compute_calibration_weights,
    load_calibration,
)
from blastradius.graph import BlastGraph, ContractMatch


def _contract_to_dict(match: ContractMatch) -> dict[str, Any]:
    return {
        "confidence": match.confidence,
        "kind": match.kind,
        "name": match.name,
        "sites": match.sites,
    }


def _risk_level_for_score(score: int) -> str:
    if score >= 75:
        return "critical"
    if score >= 50:
        return "high"
    if score >= 25:
        return "medium"
    return "low"


def _matching_contracts_for_change(
    graph: BlastGraph,
    posix_file: str,
    source_defs: list[str],
) -> list[ContractMatch]:
    """Filter contracts to those touching the edited file or its enclosing lines/symbols."""
    all_file_contracts = graph.get_hidden_contracts(scope="repo", filepath=posix_file)
    line_ranges: list[tuple[int, int]] = []
    for qn in source_defs:
        data = graph.get_node_data(qn)
        if data and data.get("kind") != "module":
            line_ranges.append((int(data.get("line_start", 0)), int(data.get("line_end", 0))))
    source_displays = {graph.display_name(qn) for qn in source_defs}

    if not line_ranges:
        return all_file_contracts

    matched: list[ContractMatch] = []
    for c in all_file_contracts:
        touches_def = False
        for site in c.sites:
            if site["file"] != posix_file:
                continue
            ln = int(site["line"])
            if (
                any(start <= ln <= end for start, end in line_ranges)
                or site["symbol"] in source_displays
            ):
                touches_def = True
                break
        if touches_def:
            matched.append(c)
    return matched


def get_hidden_contracts_result(
    graph: BlastGraph,
    filepath: str | None = None,
    scope: str = "repo",
    repo_root: Path | None = None,
    cap: int = DEFAULT_CAP,
) -> dict[str, Any]:
    """Return deterministic hidden coupling contracts filtered by scope/filepath."""
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    norm_file = normalize_rel_filepath(filepath, repo_root) if filepath is not None else None
    norm_scope = normalize_scope(scope, repo_root=repo_root)

    contracts = graph.get_hidden_contracts(scope=norm_scope, filepath=norm_file)
    total = len(contracts)
    truncated = total > cap
    return {
        "contracts": [_contract_to_dict(c) for c in contracts[:cap]],
        "scope": norm_scope,
        "total_contracts": total,
        "truncated": truncated,
    }


def assess_change_risk_result(
    file_path: str,
    modified_lines: int | list[int] | str,
    graph: BlastGraph,
    cap: int = DEFAULT_CAP,
    repo_root: Path | None = None,
    calibrated: bool = False,
) -> dict[str, Any]:
    """Compute explainable risk score, factor breakdown, and hidden contracts for an edit."""
    validate_risk_target(
        normalize_rel_filepath(file_path, repo_root),
        parse_modified_lines(modified_lines),
        graph,
    )
    prediction = _compute_blast_radius_full(
        file_path, modified_lines, graph, repo_root=repo_root
    )
    return score_prediction(prediction, graph, cap, repo_root, calibrated)


def validate_risk_target(file: str, lines: list[int], graph: BlastGraph) -> None:
    """Reject missing files and out-of-range line numbers before scoring."""
    facts = graph._file_facts.get(file)
    if facts is None:
        raise ValueError(f"target file is missing or not indexed: {file}")
    if max(lines) > facts.line_count:
        raise ValueError(f"target line outside {file} (length {facts.line_count})")


def score_prediction(
    prediction: tuple[str, list[str], list[dict[str, Any]], list[Any], list[Any]],
    graph: BlastGraph,
    cap: int,
    repo_root: Path | None,
    calibrated: bool,
) -> dict[str, Any]:
    """Score the full breaking-change prediction before its response is capped."""
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    posix_file, source_defs, source_definitions, affected_objs, test_files = prediction
    contracts = _matching_contracts_for_change(graph, posix_file, source_defs)

    # Factor 1: Blast radius (0..35)
    direct_callers = sum(1 for a in affected_objs if a.confidence == "direct")
    total_affected = len(affected_objs)
    blast_pts = min(20, direct_callers * 4) + min(15, round(total_affected * 1.5))

    # Factor 2: Test coverage (0..20)
    num_tests = len(test_files)
    if num_tests >= 2:
        test_pts = 0
        test_reason = f"{num_tests} affected test files found"
    elif num_tests == 1:
        test_pts = 10
        test_reason = "1 affected test file found"
    else:
        test_pts = 20
        test_reason = "0 affected test files found"

    # Factor 3: Entry point / boundary exposure (0..15)
    has_entry_dec = False
    for qn in source_defs:
        data = graph.get_node_data(qn)
        if data and _has_entry_decorator(list(data.get("decorators") or [])):
            has_entry_dec = True
            break
    has_server_ep = any(
        c.kind == "api_contract"
        and any(s["file"] == posix_file and str(s["role"]).startswith("server:") for s in c.sites)
        for c in contracts
    )
    src_boundary = _boundary_for_file(posix_file)
    crosses_boundary = any(_boundary_for_file(a.file) != src_boundary for a in affected_objs)
    if has_entry_dec or has_server_ep:
        entry_pts = 15
        entry_reason = "touches entry point or server API endpoint"
    elif crosses_boundary:
        entry_pts = 5
        entry_reason = "crosses package boundary"
    else:
        entry_pts = 0
        entry_reason = "internal to boundary"

    # Factor 4: Hidden contracts (0..20)
    state_count = sum(1 for c in contracts if c.kind == "shared_state")
    env_count = sum(1 for c in contracts if c.kind == "shared_env")
    api_count = sum(1 for c in contracts if c.kind == "api_contract")
    db_count = sum(1 for c in contracts if c.kind == "db_table")
    contract_pts = (
        min(10, state_count * 5)
        + min(5, env_count * 2)
        + min(5, api_count * 5)
        + min(10, db_count * 5)
    )
    contract_pts = min(20, contract_pts)
    contract_reason = (
        f"{state_count} shared state, {env_count} shared env, {api_count} API contract(s)"
    )
    if db_count:
        contract_reason = f"{contract_reason}, {db_count} DB table(s)"

    # Factor 5: Static uncertainty (0..10)
    nmo_count = sum(1 for a in affected_objs if a.confidence == "name-match-only") + sum(
        1 for c in contracts if c.confidence == "name-match-only"
    )
    uncertainty_pts = min(10, nmo_count * 2)

    raw_factors: list[dict[str, Any]] = [
        {
            "max_points": 35,
            "name": "blast_radius",
            "points": blast_pts,
            "reason": (
                f"{direct_callers} direct callers, {total_affected} total affected symbols"
            ),
        },
        {
            "max_points": 15,
            "name": "entry_exposure",
            "points": entry_pts,
            "reason": entry_reason,
        },
        {
            "max_points": 20,
            "name": "hidden_contracts",
            "points": contract_pts,
            "reason": contract_reason,
        },
        {
            "max_points": 10,
            "name": "static_uncertainty",
            "points": uncertainty_pts,
            "reason": f"{nmo_count} name-match-only candidates",
        },
        {
            "max_points": 20,
            "name": "test_coverage",
            "points": test_pts,
            "reason": test_reason,
        },
    ]
    factors = sorted(raw_factors, key=lambda f: str(f["name"]))

    warnings: list[str] = []
    calibrated_applied = False
    if calibrated:
        if repo_root is None:
            warnings.append("cannot load calibration without repo_root; using default weights")
        else:
            cal_data, cal_warnings = load_calibration(repo_root)
            warnings.extend(cal_warnings)
            weights, active = compute_calibration_weights(cal_data)
            if active:
                calibrated_applied = True
                for factor in factors:
                    fname = str(factor["name"])
                    default_max = DEFAULT_FACTOR_MAX_POINTS[fname]
                    cal_max = weights[fname]
                    scaled_pts = min(cal_max, round(int(factor["points"]) * cal_max / default_max))
                    factor["points"] = scaled_pts
                    factor["max_points"] = cal_max
            else:
                warnings.append(
                    f"calibration inactive: need at least {MIN_CALIBRATION_RUNS} verified runs "
                    f"(found {cal_data['runs_count']})"
                )

    risk_score = min(100, sum(int(f["points"]) for f in factors))
    total_contracts = len(contracts)
    truncated = (
        total_affected > cap or num_tests > cap or total_contracts > cap
    )

    result: dict[str, Any] = {
        "affected": [
            {
                "confidence": a.confidence,
                "file": a.file,
                "function": a.function,
                "line": a.line,
            }
            for a in affected_objs[:cap]
        ],
        "calibrated": calibrated_applied,
        "factors": factors,
        "hidden_contracts": [_contract_to_dict(c) for c in contracts[:cap]],
        "risk_level": _risk_level_for_score(risk_score),
        "risk_score": risk_score,
        "risk_heuristic": True,
        "source_definitions": source_definitions,
        "test_files": [
            {
                "confidence": tf.confidence,
                "file": tf.file,
                "references": tf.references,
            }
            for tf in test_files[:cap]
        ],
        "total_affected": total_affected,
        "total_contracts": total_contracts,
        "truncated": truncated,
    }
    if warnings:
        result["warnings"] = warnings
    return result
