"""Agent-mode A/B benchmark for the ``fullstack_rbac_repo`` fixture.

Compares a Baseline agent (no tools) against a BlastRadius agent (MCP tools
available) using the OpenAI Codex CLI. All subprocesses are local; this module
itself makes no LLM API calls -- those are performed by the ``codex`` binary
and the user's configured LLM.
"""

from __future__ import annotations

import json
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from blastradius.blast import parse_modified_lines
from blastradius.server import ensure_graph_state, run_get_blast_radius
from blastradius.verify import parse_unified_diff
from blastradius.verify_checks import check_diff_containment

from benchmarks.run import _build_codex_cmd, _parse_codex_jsonl, _verify_task_edit
from benchmarks.eval_modes import measure_mcp_schema_overhead

_CONDITIONS: tuple[str, ...] = ("without_tools", "with_tools")

_TOOL_REMINDER = (
    "You have access to the BlastRadius MCP tools (`get_blast_radius`, "
    "`get_symbol_context`, and `verify_edit_impact`). Before editing, call "
    "`get_blast_radius` on the target file/lines (and `get_symbol_context` as "
    "needed) to locate callers, re-exports, and affected tests, then call "
    "`verify_edit_impact` after editing. Treat `name-match-only` results as "
    "candidates to verify rather than proof."
)


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"min": 0.0, "mean": 0.0, "median": 0.0, "max": 0.0}
    ordered = sorted(values)
    return {
        "min": round(float(ordered[0]), 4),
        "mean": round(float(statistics.mean(ordered)), 4),
        "median": round(float(statistics.median(ordered)), 4),
        "max": round(float(ordered[-1]), 4),
    }


def _median_int(values: list[int]) -> float:
    if not values:
        return 0
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return float(ordered[mid])
    return round((ordered[mid - 1] + ordered[mid]) / 2.0, 2)


def _git_init_baseline(repo: Path) -> None:
    """Initialize a throwaway git repo and commit the fixture as a baseline."""
    subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=False)
    subprocess.run(
        ["git", "config", "user.email", "bench@example.com"],
        cwd=str(repo), capture_output=True, check=False,
    )
    subprocess.run(
        ["git", "config", "user.name", "bench"],
        cwd=str(repo), capture_output=True, check=False,
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), capture_output=True, check=False)
    subprocess.run(
        ["git", "commit", "-q", "-m", "baseline"],
        cwd=str(repo), capture_output=True, check=False,
    )


def _edit_scope_targets(
    repo_root: Path, task: dict[str, Any]
) -> tuple[list[tuple[str, list[int]]], dict[str, Any]]:
    """Return (targets, edit_scope) for the task's target file/lines.

    The edit scope is captured on the pristine baseline copy so line-level
    containment is measured against the pre-edit target span.
    """
    blast = run_get_blast_radius(
        task["filepath"],
        task["modified_lines"],
        repo_path=str(repo_root),
        change_type=task.get("change_type", "signature"),
    )
    scope: dict[str, Any] = blast.get("edit_scope") or {}
    lines = parse_modified_lines(task["modified_lines"])
    targets: list[tuple[str, list[int]]] = [(task["filepath"], lines)]
    return targets, scope


def _line_level_containment(
    repo_root: Path, targets: list[tuple[str, list[int]]]
) -> tuple[int, list[dict[str, Any]]]:
    """Count out-of-scope changed lines vs. the target edit scope."""
    diff_proc = subprocess.run(
        ["git", "diff", "--unified=0", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    diff_hunks, _ = parse_unified_diff(diff_proc.stdout, repo_root)
    graph, _, _ = ensure_graph_state(repo_root)
    warnings = check_diff_containment(diff_hunks, targets, graph, repo_root)
    out_of_scope = sum(len(w.get("out_of_scope_lines", [])) for w in warnings)
    return out_of_scope, warnings


def _summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
    passed = sum(1 for r in items if r.get("passed"))
    return {
        "runs": len(items),
        "passed": passed,
        "pass_rate": round(passed / len(items), 4) if items else 0.0,
        "wall_time_s": _stats([float(r["wall_time_s"]) for r in items]),
        "turns": _stats([float(r["turns"]) for r in items]),
        "total_tool_calls": _stats([float(r["total_tool_calls"]) for r in items]),
        "input_tokens": _stats([float(r["input_tokens"]) for r in items]),
        "output_tokens": _stats([float(r["output_tokens"]) for r in items]),
        "wrong_edit_count": sum(len(r.get("unexpected_edits", [])) for r in items),
        "median_out_of_scope_lines": _median_int(
            [int(r.get("out_of_scope_lines", 0)) for r in items]
        ),
    }


def run_fullstack_agent_benchmark(
    tasks: list[dict[str, Any]],
    fs_repo: Path,
    runs: int = 1,
    timeout_s: int = 180,
    workers: int = 1,
    checkpoint_path: Path | None = None,
) -> dict[str, Any]:
    """Run Baseline vs. BlastRadius A/B agent evaluation on ``fullstack_rbac_repo``.

    Each task is copied to a throwaway git repo, committed as a baseline, then
    edited by Codex in both the ``without_tools`` and ``with_tools`` conditions.
    Results are aggregated per condition and written to ``checkpoint_path`` if
    provided.
    """
    results: list[dict[str, Any]] = []

    for task in tasks:
        task_id = str(task["id"])
        for run_idx in range(1, runs + 1):
            for condition in _CONDITIONS:
                tmp = Path(tempfile.mkdtemp(prefix="brfs_bench_"))
                work_repo = tmp / "rbac"
                try:
                    shutil.copytree(
                        fs_repo,
                        work_repo,
                        ignore=shutil.ignore_patterns(
                            "__pycache__", ".pytest_cache", ".blastradius", "*.pyc"
                        ),
                    )
                    _git_init_baseline(work_repo)

                    # Capture the pre-edit target scope on the pristine baseline.
                    targets, _scope = _edit_scope_targets(work_repo, task)

                    prompt = str(task.get("agent_prompt") or task.get("prompt") or "")
                    if condition == "with_tools":
                        prompt = _TOOL_REMINDER + "\n\nTask: " + prompt

                    cmd = _build_codex_cmd(
                        work_repo, with_tools=(condition == "with_tools"), prompt=prompt
                    )
                    t0 = time.perf_counter()
                    try:
                        proc = subprocess.run(
                            cmd,
                            input=prompt,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=timeout_s,
                        )
                        timed_out = False
                        metrics = _parse_codex_jsonl(proc.stdout or "")
                        stderr_tail = (proc.stderr or "")[-400:]
                        exit_code = proc.returncode
                    except subprocess.TimeoutExpired as exc:
                        timed_out = True
                        metrics = _parse_codex_jsonl(exc.stdout or "")
                        stderr_tail = (exc.stderr or "")[-400:]
                        exit_code = -1
                    wall_s = round(time.perf_counter() - t0, 3)

                    verdict = _verify_task_edit(work_repo, task, {})
                    out_of_scope, containment_warnings = _line_level_containment(
                        work_repo, targets
                    )

                    result: dict[str, Any] = {
                        "task_id": task_id,
                        "repo": "fullstack_rbac_repo",
                        "condition": condition,
                        "run": run_idx,
                        "exit_code": exit_code,
                        "timed_out": timed_out,
                        "wall_time_s": wall_s,
                        "stderr_tail": stderr_tail,
                        **metrics,
                        **verdict,
                        "out_of_scope_lines": out_of_scope,
                        "diff_containment_warnings": containment_warnings,
                    }
                    results.append(result)

                    if checkpoint_path is not None:
                        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                        checkpoint_path.write_text(
                            json.dumps(
                                {
                                    "summary": {
                                        cond: _summarize(
                                            [r for r in results if r["condition"] == cond]
                                        )
                                        for cond in _CONDITIONS
                                    }
                                },
                                indent=2,
                            )
                            + "\n",
                            encoding="utf-8",
                        )
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)

    summary = {
        cond: _summarize([r for r in results if r["condition"] == cond])
        for cond in _CONDITIONS
    }
    return {
        "mode": "agent_fullstack",
        "runner": "codex-exec",
        "fixture": "tests/fixtures/fullstack_rbac_repo",
        "schema_overhead": measure_mcp_schema_overhead(),
        "task_count": len(tasks),
        "runs_per_condition": runs,
        "summary": summary,
        "runs": results,
    }
