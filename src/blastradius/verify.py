"""Post-edit diff and test-outcome verification plus risk calibration (v0.5)."""

from __future__ import annotations

import re
import ast
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.blast import (
    DEFAULT_CAP,
    normalize_rel_filepath,
    parse_modified_lines,
    resolve_contained_path,
)
from blastradius.cache import (
    DEFAULT_FACTOR_MAX_POINTS,
    FACTOR_NAMES,
    MIN_CALIBRATION_RUNS,
    compute_calibration_weights,
    load_calibration,
    save_calibration,
    verification_baseline,
)
from blastradius.graph import (
    AffectedInfo,
    BlastGraph,
    is_test_file,
)
from blastradius.verify_checks import (
    check_diff_containment,
    reconcile_change_types,
    run_cli_typecheck,
    run_repo_contract_checks,
)

_DIFF_MINUS_RE = re.compile(r"^---\s+(?P<path>.+)$")
_DIFF_PLUS_RE = re.compile(r"^\+\+\+\s+(?P<path>.+)$")
_DIFF_HUNK_RE = re.compile(
    r"^@@\s+-(?P<old>\d+)(?:,(?P<length>\d+))?\s+\+(?P<start>\d+)(?:,(?P<count>\d+))?\s+@@"
)

_PYTEST_STATUS_RE = re.compile(
    r"^\s*(?P<status>PASSED|FAILED|ERROR)\s+(?P<nodeid>[^\s:]+\.py(?:::[^\s]+)*)"
)
_PYTEST_COLLECT_ERR_RE = re.compile(
    r"^\s*ERROR\s+(?:collecting\s+)?(?P<path>[^\s:]+\.py)\b"
)
_JS_TEST_STATUS_RE = re.compile(
    r"^\s*(?P<status>PASS|FAIL|✓|×|❯)\s+(?P<path>[^\s()]+\.(?:[cm]?[jt]sx?))(?:\s|$|\()"
)


@dataclass(frozen=True)
class DiffHunk:
    """Parsed modified/added line locations for a single repository file."""

    file: str
    lines: list[int]
    pre_edit_spans: list[tuple[int, int]]
    is_deleted: bool = False


@dataclass(frozen=True)
class TestOutcomeSummary:
    """Parsed test pass/fail results grouped by file and full test ID."""

    runner: str
    passed_files: list[str]
    failed_files: list[str]
    passed_tests: list[str]
    failed_tests: list[str]
    warnings: list[str]


def _clean_diff_path(raw: str, prefix: str) -> str:
    cleaned = raw.split("\t", 1)[0].strip()
    if cleaned.startswith('"') and cleaned.endswith('"'):
        try:
            decoded = ast.literal_eval(cleaned)
            if re.search(r"\\[0-7]{3}", cleaned):
                decoded = decoded.encode("latin-1").decode("utf-8")
            cleaned = decoded
        except (SyntaxError, ValueError, UnicodeError):
            return ""
    if cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix) :]
    return cleaned


def _contain_rel_file(raw_path: str, repo_root: Path) -> str | None:
    """Resolve raw_path strictly inside repo_root and return POSIX relative path."""
    try:
        resolved = resolve_contained_path(raw_path, repo_root)
        rel = resolved.relative_to(repo_root.resolve()).as_posix()
        return None if rel in ("", ".") else rel
    except (ValueError, OSError):
        return None


def parse_unified_diff(
    diff_text: str,
    repo_root: Path,
) -> tuple[list[DiffHunk], list[str]]:
    """Extract contained relative file paths and modified 1-based lines from unified diff."""
    warnings: list[str] = []
    warned_paths: set[str] = set()
    lines_by_file: dict[str, set[int]] = {}
    pre_edit_spans: dict[str, list[tuple[int, int]]] = {}
    deleted_files: set[str] = set()

    pending_minus: str | None = None
    current_file: str | None = None
    old_remaining = 0
    new_remaining = 0

    normalized = diff_text.replace("\r\n", "\n").replace("\r", "\n")
    for raw_line in normalized.splitlines():
        if raw_line.startswith("diff --git "):
            old_remaining = 0
            new_remaining = 0
            continue
        if old_remaining or new_remaining:
            if raw_line.startswith("+"):
                new_remaining -= 1
            elif raw_line.startswith("-"):
                old_remaining -= 1
            elif raw_line.startswith(" "):
                old_remaining -= 1
                new_remaining -= 1
            continue
        minus_m = _DIFF_MINUS_RE.match(raw_line)
        if minus_m:
            raw_minus = minus_m.group("path").strip()
            pending_minus = None if raw_minus == "/dev/null" else _clean_diff_path(raw_minus, "a/")
            continue

        plus_m = _DIFF_PLUS_RE.match(raw_line)
        if plus_m:
            raw_plus = plus_m.group("path").strip()
            if raw_plus == "/dev/null":
                current_file = None
                if pending_minus:
                    rel_del = _contain_rel_file(pending_minus, repo_root)
                    if rel_del is not None:
                        deleted_files.add(rel_del)
                        lines_by_file.setdefault(rel_del, set()).add(1)
                    elif pending_minus not in warned_paths:
                        warned_paths.add(pending_minus)
                        warnings.append(f"skipping diff path outside repo_root: {pending_minus}")
                continue

            cleaned = _clean_diff_path(raw_plus, "b/")
            rel = _contain_rel_file(cleaned, repo_root)
            if rel is None:
                current_file = None
                if cleaned not in warned_paths:
                    warned_paths.add(cleaned)
                    warnings.append(f"skipping diff path outside repo_root: {cleaned}")
            else:
                current_file = rel
                lines_by_file.setdefault(rel, set())
            continue

        hunk_m = _DIFF_HUNK_RE.match(raw_line)
        if hunk_m and current_file is not None:
            old = int(hunk_m.group("old"))
            length = int(hunk_m.group("length") or 1)
            pre_edit_spans.setdefault(current_file, []).append((old, old + max(1, length) - 1))
            start = max(1, int(hunk_m.group("start")))
            count_str = hunk_m.group("count")
            count = 1 if count_str is None else int(count_str)
            old_remaining = length
            new_remaining = count
            bucket = lines_by_file.setdefault(current_file, set())
            if count == 0:
                bucket.add(start)
            else:
                bucket.update(range(start, start + count))

    hunks = [
        DiffHunk(
            file=fpath,
            lines=sorted(line_set) if line_set else [1],
            pre_edit_spans=pre_edit_spans.get(fpath, []),
            is_deleted=fpath in deleted_files,
        )
        for fpath, line_set in sorted(lines_by_file.items())
    ]
    return hunks, warnings


def collect_git_diff(repo_root: Path) -> tuple[str, list[str]]:
    """Run read-only ``git diff`` against repo_root to collect current edits."""
    git_bin = shutil.which("git")
    if git_bin is None:
        return "", ["git executable not found; provide diff_text explicitly"]

    for args in (
        [git_bin, "-c", "core.quotepath=false", "-C", str(repo_root),
         "diff", "--relative", "--unified=0", "HEAD", "--", "."],
        [git_bin, "-c", "core.quotepath=false", "-C", str(repo_root),
         "diff", "--relative", "--unified=0", "--", "."],
    ):
        try:
            proc = subprocess.run(
                args,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return "", [f"git diff unavailable ({exc}); provide diff_text explicitly"]
        if proc.returncode == 0:
            return proc.stdout, []

    return "", ["git diff unavailable; provide diff_text explicitly"]


def _record_test_entry(
    raw_token: str,
    is_failure: bool,
    repo_root: Path,
    failed_files: set[str],
    passed_files: set[str],
    failed_tests: set[str],
    passed_tests: set[str],
    warnings: list[str],
    warned: set[str],
) -> None:
    file_part = raw_token.split("::", 1)[0].strip()
    rel = _contain_rel_file(file_part, repo_root)
    if rel is None:
        if file_part and file_part not in warned:
            warned.add(file_part)
            warnings.append(f"skipping test path outside repo_root: {file_part}")
        return
    test_id = raw_token.strip()
    if "::" in test_id:
        test_id = f"{rel}::{test_id.split('::', 1)[1]}"
    else:
        test_id = rel
    if is_failure:
        failed_files.add(rel)
        failed_tests.add(test_id)
    else:
        passed_files.add(rel)
        passed_tests.add(test_id)


def parse_test_output(
    test_output: str,
    repo_root: Path,
    failed_tests: list[str] | None = None,
    passed_tests: list[str] | None = None,
) -> TestOutcomeSummary:
    """Parse pytest / vitest / jest outputs and explicit test lists safely."""
    failed_file_set: set[str] = set()
    passed_file_set: set[str] = set()
    failed_test_set: set[str] = set()
    passed_test_set: set[str] = set()
    warnings: list[str] = []
    warned: set[str] = set()
    runners_seen: set[str] = set()

    normalized = test_output.replace("\r\n", "\n").replace("\r", "\n")
    for raw_line in normalized.splitlines():
        line = raw_line.rstrip()
        if not line:
            continue

        py_m = _PYTEST_STATUS_RE.match(line)
        if py_m:
            runners_seen.add("pytest")
            is_fail = py_m.group("status") in ("FAILED", "ERROR")
            _record_test_entry(
                py_m.group("nodeid"),
                is_fail,
                repo_root,
                failed_file_set,
                passed_file_set,
                failed_test_set,
                passed_test_set,
                warnings,
                warned,
            )
            continue

        py_err = _PYTEST_COLLECT_ERR_RE.match(line)
        if py_err:
            runners_seen.add("pytest")
            _record_test_entry(
                py_err.group("path"),
                True,
                repo_root,
                failed_file_set,
                passed_file_set,
                failed_test_set,
                passed_test_set,
                warnings,
                warned,
            )
            continue

        js_m = _JS_TEST_STATUS_RE.match(line)
        if js_m:
            status = js_m.group("status")
            path_str = js_m.group("path")
            # Ignore vitest summary/header tokens unless path looks like a file
            if "/" in path_str or "." in path_str:
                runners_seen.add("vitest_or_jest")
                is_fail = status in ("FAIL", "×", "❯")
                _record_test_entry(
                    path_str,
                    is_fail,
                    repo_root,
                    failed_file_set,
                    passed_file_set,
                    failed_test_set,
                    passed_test_set,
                    warnings,
                    warned,
                )

    for token in failed_tests or []:
        runners_seen.add("explicit")
        _record_test_entry(
            token,
            True,
            repo_root,
            failed_file_set,
            passed_file_set,
            failed_test_set,
            passed_test_set,
            warnings,
            warned,
        )

    for token in passed_tests or []:
        runners_seen.add("explicit")
        _record_test_entry(
            token,
            False,
            repo_root,
            failed_file_set,
            passed_file_set,
            failed_test_set,
            passed_test_set,
            warnings,
            warned,
        )

    # A file with both passing and failing cases is net-failing.
    passed_file_set -= failed_file_set
    non_explicit = runners_seen - {"explicit"}
    if len(non_explicit) > 1:
        runner = "mixed"
    elif len(non_explicit) == 1:
        runner = next(iter(non_explicit))
    elif runners_seen:
        runner = next(iter(runners_seen))
    else:
        runner = "unknown"

    return TestOutcomeSummary(
        runner=runner,
        passed_files=sorted(passed_file_set),
        failed_files=sorted(failed_file_set),
        passed_tests=sorted(passed_test_set),
        failed_tests=sorted(failed_test_set),
        warnings=warnings,
    )


def update_calibration_store(
    cal_data: dict[str, Any],
    factors: list[dict[str, Any]],
    hit_files: set[str],
    failed_test_files: set[str],
    all_affected: list[AffectedInfo],
) -> dict[str, Any]:
    """Update calibration counters in memory from a single verification outcome."""
    cal_data["runs_count"] = int(cal_data.get("runs_count", 0)) + 1
    had_breakage = len(failed_test_files) > 0

    factor_stats: dict[str, dict[str, int]] = cal_data["factor_stats"]
    for factor in factors:
        name = str(factor.get("name", ""))
        if name not in factor_stats:
            continue
        if int(factor.get("points", 0)) > 0:
            factor_stats[name]["triggered_runs"] += 1
            if had_breakage:
                factor_stats[name]["runs_with_breakage"] += 1

    conf_stats: dict[str, dict[str, int]] = cal_data["confidence_stats"]
    for dep in all_affected:
        tier = dep.confidence
        if tier not in conf_stats:
            continue
        conf_stats[tier]["predicted_count"] += 1
        if dep.file in hit_files or dep.file in failed_test_files:
            conf_stats[tier]["confirmed_hits"] += 1

    return cal_data


def verify_edit_impact_result(
    graph: BlastGraph,
    repo_root: Path,
    filepath: str | None = None,
    modified_lines: int | list[int] | str | None = None,
    diff_text: str | None = None,
    test_output: str = "",
    failed_tests: list[str] | None = None,
    passed_tests: list[str] | None = None,
    record_calibration: bool = False,
    run_typecheck: bool = True,
    cap: int = DEFAULT_CAP,
) -> dict[str, Any]:
    """Compare predicted blast radius/risk against actual diff, AST changes, and tests."""
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")

    warnings: list[str] = []
    if diff_text is None:
        raw_diff, diff_warnings = collect_git_diff(repo_root)
        warnings.extend(diff_warnings)
    else:
        raw_diff = diff_text

    diff_hunks, parse_warnings = parse_unified_diff(raw_diff, repo_root)
    warnings.extend(parse_warnings)

    observed = {h.file for h in diff_hunks}
    target = normalize_rel_filepath(filepath, repo_root) if filepath is not None else None
    lines = parse_modified_lines(modified_lines) if modified_lines is not None else None
    candidates = {target} if target is not None else observed
    spans = None
    if lines is None:
        spans = {
            hunk.file: hunk.pre_edit_spans
            for hunk in diff_hunks
            if hunk.file in candidates
        } or None
    with verification_baseline(repo_root, candidates, lines, spans) as (baseline_status, snap):
        if snap is not None:
            target = snap["target_file"]
            snap_lines = list(snap["modified_lines"])
            if not snap_lines and snap.get("modified_line_ranges"):
                snap_lines = [
                    ln
                    for lo, hi in snap["modified_line_ranges"]
                    for ln in range(int(lo), int(hi) + 1)
                ]
            check_targets = [(snap["target_file"], snap_lines)]
        elif target is not None:
            hunk_lines = next((h.lines for h in diff_hunks if h.file == target), [])
            check_targets = [(target, lines or hunk_lines)]
        else:
            check_targets = [(h.file, h.lines) for h in diff_hunks]
        ast_classifications, needs_escalation = reconcile_change_types(check_targets, repo_root)
        containment_checked: set[str] = set()
        diff_containment_warnings = check_diff_containment(
            diff_hunks, check_targets, graph, repo_root, containment_checked
        )

    target_file_set = {target} if target is not None else set()
    all_affected = snap["predicted_sites"] if snap else []
    pred_truncated = bool(snap and snap.get("predictions_truncated"))
    predicted_test_set = (
        set(snap["predicted_test_files"])
        if snap and "predicted_test_files" in snap
        else ({t.file for t in snap["predicted_tests"]} if snap else set())
    )
    raw_pred_files = (
        snap["predicted_files"]
        if snap and "predicted_files" in snap
        else [a.file for a in all_affected]
    )
    predicted_affected_files = {
        f for f in raw_pred_files if not is_test_file(f)
    } - target_file_set

    change_type_mismatch_warnings: list[dict[str, Any]] = []
    reconciled_affected_files: list[str] = []
    if needs_escalation and snap is not None:
        reconciled_affected_files = sorted(
            {f for f in snap["breaking_files"] if not is_test_file(f)}
            - target_file_set - predicted_affected_files
        )
        for cls in ast_classifications:
            if cls.mismatch:
                change_type_mismatch_warnings.append({
                    "actual_change_type": cls.actual_change,
                    "file": cls.file,
                    "message": (
                        f"Pre-edit query used change_type={cls.queried_change_type!r} / "
                        f"mutation_kind={cls.queried_mutation_kind!r}, but AST diff is "
                        f"{cls.actual_change!r}; additional files use pre-edit breaking depth."
                    ),
                    "missed_under_narrow_scope": reconciled_affected_files,
                    "queried_change_type": cls.queried_change_type,
                    "queried_mutation_kind": cls.queried_mutation_kind,
                })

    test_summary = parse_test_output(
        test_output,
        repo_root,
        failed_tests=failed_tests,
        passed_tests=passed_tests,
    )
    warnings.extend(test_summary.warnings)

    if pred_truncated:
        warnings.append(
            "prediction file list exceeded session budget; file recall/precision omitted"
        )
    actual_changed_files = sorted(f for f in observed if not is_test_file(f))
    actual_changed_set = set(actual_changed_files) - target_file_set
    hit_files = sorted(predicted_affected_files & actual_changed_set)
    missed_files = (
        []
        if (not snap or pred_truncated)
        else sorted(actual_changed_set - predicted_affected_files)
    )
    unmodified_predicted_files = sorted(predicted_affected_files - actual_changed_set)

    actual_failed_set = set(test_summary.failed_files)
    actual_passed_set = set(test_summary.passed_files)

    predicted_test_hits = sorted(predicted_test_set & actual_failed_set)
    missed_test_files = (
        [] if (not snap or pred_truncated) else sorted(actual_failed_set - predicted_test_set)
    )
    passed_predicted_tests = sorted(predicted_test_set & actual_passed_set)

    file_recall = (
        round(len(hit_files) / len(actual_changed_set), 4)
        if snap and actual_changed_set and not pred_truncated
        else None
    )
    file_precision = (
        round(len(hit_files) / len(predicted_affected_files), 4)
        if predicted_affected_files and not pred_truncated
        else None
    )
    test_recall = (
        round(len(predicted_test_hits) / len(actual_failed_set), 4)
        if snap and actual_failed_set and not pred_truncated
        else None
    )

    missed_diagnostics: list[dict[str, str]] = [
        {"file": f, "kind": "source_file", "reason": "not_statically_visible"}
        for f in missed_files
    ] + [
        {"file": f, "kind": "test_file", "reason": "not_statically_visible"}
        for f in missed_test_files
    ]
    missed_diagnostics.sort(key=lambda d: (d["kind"], d["file"]))

    calibration_recorded = False
    if record_calibration and snap is not None:
        cal_data, cal_warnings = load_calibration(repo_root)
        warnings.extend(cal_warnings)
        updated = update_calibration_store(
            cal_data,
            snap["risk_factors"],
            set(hit_files),
            actual_failed_set,
            all_affected,
        )
        if save_calibration(repo_root, updated):
            calibration_recorded = True
        else:
            warnings.append("could not persist calibration.json; kept verification in memory")

    relevant_files = target_file_set | observed | predicted_affected_files
    boundary_violations = [
        {
            "client_file": bv.client_file,
            "import_chain": list(bv.import_chain),
            "reason": bv.reason,
            "server_file": bv.server_file,
            "severity": bv.severity,
        }
        for bv in graph._boundary_violations
        if bv.client_file in relevant_files or bv.server_file in relevant_files
    ]
    tc_result = run_cli_typecheck(
        repo_root, relevant_files, enabled=run_typecheck
    )
    contract_checks = run_repo_contract_checks(
        repo_root, changed_files=observed | target_file_set
    )
    typecheck_diagnostics = list(tc_result.diagnostics)
    outside_errors = tc_result.outside_prediction_errors
    outside_sample_cap = min(cap, 5)
    warnings.extend(tc_result.failures)

    all_lists = (
        actual_changed_files,
        test_summary.failed_files,
        hit_files,
        missed_files,
        missed_test_files,
        missed_diagnostics,
        passed_predicted_tests,
        predicted_test_hits,
        unmodified_predicted_files,
        typecheck_diagnostics,
    )
    truncated = (
        any(len(lst) > cap for lst in all_lists) or len(outside_errors) > outside_sample_cap
    )

    result: dict[str, Any] = {
        "actual_changed_files": actual_changed_files[:cap],
        "actual_failed_files": test_summary.failed_files[:cap],
        "ast_change_classifications": [
            {
                "actual_change": c.actual_change,
                "file": c.file,
                "mismatch": c.mismatch,
                "source_basis": c.source_basis,
            }
            for c in ast_classifications
        ],
        "baseline_status": baseline_status,
        "boundary_violations": boundary_violations[:cap],
        "calibration_recorded": calibration_recorded,
        "change_type_mismatch_warnings": change_type_mismatch_warnings,
        "contract_checks": contract_checks,
        "applicable": contract_checks["applicable"],
        "checked_scope_count": contract_checks["checked_scope_count"],
        "unknown_scope_count": contract_checks["unknown_scope_count"],
        "checks_summary": {
            **contract_checks["checks_summary"],
            "typecheck": "failed" if tc_result.status == "errors_found" else tc_result.status,
            "tests": ("failed" if actual_failed_set else "passed" if actual_passed_set
                      else "indeterminate" if test_output else "skipped"),
            "change_classification": ("failed" if any(c.mismatch for c in ast_classifications)
                                      else "passed" if ast_classifications else "not_applicable"),
            "diff_containment": ("failed" if diff_containment_warnings else
                                 "passed" if containment_checked else "not_applicable"),
        },
        "diff_containment_warnings": diff_containment_warnings,
        "file_precision": file_precision,
        "file_recall": file_recall,
        "hit_files": hit_files[:cap],
        "missed_diagnostics": missed_diagnostics[:cap],
        "missed_files": missed_files[:cap],
        "missed_test_files": missed_test_files[:cap],
        "passed_predicted_tests": passed_predicted_tests[:cap],
        "predicted_test_hits": predicted_test_hits[:cap],
        "reconciled_affected_files": reconciled_affected_files[:cap],
        "runner": test_summary.runner,
        "target_files": sorted(target_file_set)[:cap],
        "test_recall": test_recall,
        "truncated": truncated,
        "typecheck_checked_scope": list(tc_result.checked_scope),
        "typecheck_diagnostics": typecheck_diagnostics[:cap],
        "typecheck_notes": list(tc_result.notes),
        "typecheck_outside_prediction_errors": {
            "count": len(outside_errors),
            "sample": list(outside_errors[:outside_sample_cap]),
        },
        "typecheck_skipped_scope": list(tc_result.skipped_scope),
        "typecheck_status": tc_result.status,
        "unmodified_predicted_files": unmodified_predicted_files[:cap],
    }
    if warnings:
        result["warnings"] = warnings
    return result


def get_calibration_status_result(repo_root: Path) -> dict[str, Any]:
    """Return current calibration metrics, hit rates, and suggested factor weights."""
    cal_data, warnings = load_calibration(repo_root)
    calibrated_weights, active = compute_calibration_weights(cal_data)

    factor_summary: dict[str, dict[str, Any]] = {}
    for name in FACTOR_NAMES:
        entry = cal_data["factor_stats"][name]
        trig = int(entry["triggered_runs"])
        brk = int(entry["runs_with_breakage"])
        factor_summary[name] = {
            "observed_breakage_rate": round(brk / trig, 4) if trig > 0 else 0.0,
            "runs_with_breakage": brk,
            "triggered_runs": trig,
        }

    conf_summary: dict[str, dict[str, Any]] = {}
    for tier, entry in cal_data["confidence_stats"].items():
        pred = int(entry["predicted_count"])
        hits = int(entry["confirmed_hits"])
        conf_summary[tier] = {
            "confirmed_hits": hits,
            "hit_rate": round(hits / pred, 4) if pred > 0 else 0.0,
            "predicted_count": pred,
        }

    result: dict[str, Any] = {
        "active": active,
        "calibrated_weights": calibrated_weights,
        "confidence_stats": conf_summary,
        "default_weights": dict(DEFAULT_FACTOR_MAX_POINTS),
        "factor_stats": factor_summary,
        "min_runs_required": MIN_CALIBRATION_RUNS,
        "runs_count": int(cal_data["runs_count"]),
        "truncated": False,
    }
    if warnings:
        result["warnings"] = warnings
    return result
