#!/usr/bin/env python3
"""Reproducible benchmark harness for BlastRadius (static and live agent A/B)."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
for _p in (str(REPO_ROOT), str(SRC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from blastradius.server import (  # noqa: E402
    _graph_cache,
    run_get_blast_radius,
    run_get_symbol_callers,
    run_get_type_definition,
)

BENCHMARKS_DIR = REPO_ROOT / "benchmarks"
REPOS_CONFIG_PATH = BENCHMARKS_DIR / "repos.json"
TS_REPOS_CONFIG_PATH = BENCHMARKS_DIR / "repos_ts.json"
TASKS_PATH = BENCHMARKS_DIR / "tasks" / "tasks.json"
TS_TASKS_PATH = BENCHMARKS_DIR / "tasks" / "tasks_ts.json"
RESULTS_DIR = BENCHMARKS_DIR / "results"


def _summary_stats(values: list[float]) -> dict[str, float]:
    """Compute min, median, and max for a list of numeric measurements."""
    if not values:
        return {"min": 0.0, "median": 0.0, "max": 0.0}
    ordered = sorted(values)
    return {
        "min": round(ordered[0], 4),
        "median": round(float(statistics.median(ordered)), 4),
        "max": round(ordered[-1], 4),
    }


def _ensure_repo(name: str, info: dict[str, Any], repos_dir: Path) -> Path:
    """Return path to pinned repo checkout, cloning at the pinned SHA if absent."""
    target = repos_dir / name
    if not target.is_dir():
        repos_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--depth", "1", info["url"], str(target)],
            check=True,
        )
    actual_sha = subprocess.check_output(
        ["git", "-C", str(target), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    if actual_sha != info["commit"]:
        subprocess.run(
            ["git", "-C", str(target), "fetch", "--depth", "1", "origin", info["commit"]],
            check=False,
        )
        subprocess.run(
            ["git", "-C", str(target), "checkout", info["commit"]],
            check=True,
        )
    return target


def _clear_blastradius_cache(repo: Path) -> None:
    _graph_cache.clear()
    cache_dir = repo / ".blastradius"
    if cache_dir.is_dir():
        shutil.rmtree(cache_dir, ignore_errors=True)


def run_static_benchmark(
    tasks: list[dict[str, Any]],
    repos_cfg: dict[str, Any],
    repos_dir: Path,
    runs: int,
) -> dict[str, Any]:
    """Run deterministic static accuracy, latency, and context-size benchmarks."""
    repo_paths = {
        name: _ensure_repo(name, cfg, repos_dir)
        for name, cfg in repos_cfg.items()
    }

    task_results: list[dict[str, Any]] = []
    cold_ms_all: list[float] = []
    warm_ms_all: list[float] = []
    caller_recalls: list[float] = []
    test_recalls: list[float] = []
    confirmed_precisions: list[float] = []
    payload_ratios: list[float] = []

    for task in tasks:
        repo_path = repo_paths[task["repo"]]
        cold_times_ms: list[float] = []
        warm_times_ms: list[float] = []
        last_callers: dict[str, Any] = {}
        last_blast: dict[str, Any] = {}
        last_typedef: dict[str, Any] = {}

        for _idx in range(runs):
            _clear_blastradius_cache(repo_path)
            t0 = time.perf_counter()
            last_callers = run_get_symbol_callers(task["symbol"], repo_path=str(repo_path))
            last_blast = run_get_blast_radius(
                task["filepath"], task["modified_lines"], repo_path=str(repo_path)
            )
            last_typedef = run_get_type_definition(task["symbol"], repo_path=str(repo_path))
            cold_times_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            run_get_symbol_callers(task["symbol"], repo_path=str(repo_path))
            run_get_blast_radius(
                task["filepath"], task["modified_lines"], repo_path=str(repo_path)
            )
            run_get_type_definition(task["symbol"], repo_path=str(repo_path))
            warm_times_ms.append((time.perf_counter() - t1) * 1000.0)

        caller_files = {c["file"] for c in last_callers.get("callers", [])}
        affected_files = {a["file"] for a in last_blast.get("affected", [])}
        found_files = caller_files | affected_files
        confirmed_files = {
            c["file"]
            for c in last_callers.get("callers", [])
            if c["confidence"] in ("direct", "via-import")
        }
        name_only_count = sum(
            1
            for c in last_callers.get("callers", [])
            if c["confidence"] == "name-match-only"
        )
        found_tests = {t["file"] for t in last_blast.get("test_files", [])}

        expected_callers = set(task["expected_caller_files"])
        expected_tests = set(task["expected_test_files"])

        c_recall = (
            len(expected_callers & found_files) / len(expected_callers)
            if expected_callers
            else 1.0
        )
        t_recall = (
            len(expected_tests & found_tests) / len(expected_tests)
            if expected_tests
            else 1.0
        )
        # Confirmed precision counts whether direct/via-import caller files match expected callers.
        c_prec = (
            len(confirmed_files & expected_callers) / len(confirmed_files)
            if confirmed_files
            else 1.0
        )

        # Measure BlastRadius bounded JSON size vs reading all expected caller files in full.
        tool_bytes = len(json.dumps(last_callers)) + len(json.dumps(last_blast))
        naive_bytes = sum(
            (repo_path / f).stat().st_size
            for f in (expected_callers | {task["filepath"]})
            if (repo_path / f).is_file()
        )
        ratio = tool_bytes / naive_bytes if naive_bytes > 0 else 1.0

        cold_med = float(statistics.median(cold_times_ms))
        warm_med = float(statistics.median(warm_times_ms))
        cold_ms_all.append(cold_med)
        warm_ms_all.append(warm_med)
        caller_recalls.append(c_recall)
        test_recalls.append(t_recall)
        confirmed_precisions.append(c_prec)
        payload_ratios.append(ratio)

        task_results.append({
            "id": task["id"],
            "repo": task["repo"],
            "symbol": task["symbol"],
            "runs": runs,
            "cold_ms": _summary_stats(cold_times_ms),
            "warm_ms": _summary_stats(warm_times_ms),
            "total_callers": last_callers.get("total_callers", 0),
            "total_affected": last_blast.get("total_affected", 0),
            "name_match_only_callers": name_only_count,
            "caller_file_recall": round(c_recall, 4),
            "test_file_recall": round(t_recall, 4),
            "confirmed_caller_precision": round(c_prec, 4),
            "missed_expected_callers": sorted(expected_callers - found_files),
            "missed_expected_tests": sorted(expected_tests - found_tests),
            "tool_payload_bytes": tool_bytes,
            "naive_full_files_bytes": naive_bytes,
            "payload_to_naive_ratio": round(ratio, 4),
            "truncated_callers": last_callers.get("truncated", False),
            "truncated_blast": last_blast.get("truncated", False),
            "typedef_found": len(last_typedef.get("definitions", [])) > 0,
        })
        _clear_blastradius_cache(repo_path)

    return {
        "mode": "static",
        "repos": repos_cfg,
        "task_count": len(tasks),
        "runs_per_task": runs,
        "summary": {
            "cold_query_ms": _summary_stats(cold_ms_all),
            "warm_query_ms": _summary_stats(warm_ms_all),
            "caller_file_recall": _summary_stats(caller_recalls),
            "test_file_recall": _summary_stats(test_recalls),
            "confirmed_caller_precision": _summary_stats(confirmed_precisions),
            "payload_to_naive_ratio": _summary_stats(payload_ratios),
        },
        "tasks": task_results,
    }


def _build_codex_cmd(work_repo: Path, with_tools: bool, prompt: str) -> list[str]:
    """Build a codex exec command for either baseline or BlastRadius condition."""
    codex_bin = (
        shutil.which("codex")
        or shutil.which("codex.cmd")
        or shutil.which("codex.ps1")
        or "codex"
    )
    cmd = [
        codex_bin,
        "exec",
        "--json",
        "--ephemeral",
        "-s",
        "workspace-write",
        "--skip-git-repo-check",
        "-C",
        str(work_repo),
    ]
    if with_tools:
        py_posix = Path(sys.executable).as_posix()
        src_posix = SRC_DIR.as_posix()
        repo_posix = work_repo.as_posix()
        env_val = f'{{PYTHONPATH="{src_posix}",BLASTRADIUS_REPO_ROOT="{repo_posix}"}}'
        cmd.extend([
            "-c",
            f'mcp_servers.blastradius.command="{py_posix}"',
            "-c",
            'mcp_servers.blastradius.args=["-m","blastradius.server"]',
            "-c",
            f"mcp_servers.blastradius.env={env_val}",
            "-c",
            "mcp_servers.blastradius.startup_timeout_sec=30",
            "-c",
            "mcp_servers.blastradius.required=true",
        ])
    cmd.append("-")
    if codex_bin.lower().endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", *cmd]
    return cmd


def _parse_codex_jsonl(stdout_text: str) -> dict[str, Any]:
    """Extract turns, tool calls, and token usage from codex exec --json output."""
    turns = 0
    cmd_calls = 0
    mcp_calls = 0
    mcp_tool_names: list[str] = []
    last_message = ""
    errors: list[str] = []
    usage = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }

    for line in stdout_text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = evt.get("type")
        if etype == "turn.started":
            turns += 1
        elif etype == "error":
            errors.append(str(evt.get("message", evt)))
        elif etype == "turn.completed":
            u = evt.get("usage") or {}
            for k in usage:
                usage[k] += int(u.get(k, 0) or 0)
        elif etype == "item.completed":
            item = evt.get("item") or {}
            itype = item.get("type")
            if itype == "command_execution":
                cmd_calls += 1
            elif itype == "mcp_tool_call":
                mcp_calls += 1
                mcp_tool_names.append(str(item.get("tool", "")))
            elif itype == "agent_message":
                last_message = str(item.get("text", ""))

    return {
        "turns": turns,
        "command_executions": cmd_calls,
        "mcp_tool_calls": mcp_calls,
        "total_tool_calls": cmd_calls + mcp_calls,
        "mcp_tool_names": mcp_tool_names,
        "last_message": last_message[:500],
        "agent_errors": errors[:5],
        **usage,
    }


def _verify_task_edit(
    work_repo: Path, task: dict[str, Any], repo_cfg: dict[str, Any]
) -> dict[str, Any]:
    """Run task test_command and inspect git diff to verify edit completeness."""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    py_rel = repo_cfg.get("pythonpath")
    if py_rel:
        env["PYTHONPATH"] = str(work_repo / py_rel)

    test_command = task.get("test_command")
    if test_command:
        test_proc = subprocess.run(
            test_command,
            cwd=str(work_repo),
            env=env,
            shell=True,
            capture_output=True,
            text=True,
        )
        tests_passed = test_proc.returncode == 0
    else:
        # No acceptance command configured (e.g. frontend task without vitest):
        # do not fail the trial on a missing test runner.
        tests_passed = True
        test_proc = None  # type: ignore[assignment]

    changed_out = subprocess.check_output(
        ["git", "-C", str(work_repo), "status", "--porcelain"],
        text=True,
    )
    changed_files: list[str] = []
    for line in changed_out.splitlines():
        if not line.strip():
            continue
        rel = line[3:].strip().replace("\\", "/")
        if rel.startswith((".blastradius", ".pytest_cache")) or "__pycache__" in rel:
            continue
        changed_files.append(rel)

    # Check edit applied on target filepath
    target_changed = task["filepath"] in changed_files

    # Check stale occurrences of old_symbol for rename tasks
    stale_files: list[str] = []
    kind = task.get("kind") or ""
    if kind.startswith("rename_"):
        pattern = re.compile(rf"\b{re.escape(task['old_symbol'])}\b")
        for rel in [task["filepath"], *task["expected_caller_files"]]:
            fpath = work_repo / rel
            if fpath.is_file() and pattern.search(fpath.read_text(encoding="utf-8")):
                stale_files.append(rel)

    allowed_files = {
        task["filepath"],
        *task["expected_caller_files"],
        *task["expected_test_files"],
    }
    # __init__.py re-exports are expected targets too
    unexpected_edits = [
        f for f in changed_files
        if f not in allowed_files and not f.endswith("__init__.py")
    ]

    passed = tests_passed and target_changed and not stale_files
    if test_proc is not None:
        test_tail = ((test_proc.stdout or "") + "\n" + (test_proc.stderr or ""))[-400:]
    else:
        test_tail = "no acceptance command configured"
    return {
        "passed": passed,
        "tests_passed": tests_passed,
        "test_output_tail": "" if tests_passed else test_tail,
        "target_changed": target_changed,
        "stale_files": stale_files,
        "changed_files": sorted(changed_files),
        "unexpected_edits": sorted(unexpected_edits),
    }


def _run_single_agent_trial(
    task: dict[str, Any],
    condition: str,
    run_idx: int,
    src_repo: Path,
    repo_cfg: dict[str, Any],
    timeout_s: int,
) -> dict[str, Any]:
    """Execute one isolated Codex trial for (task, condition, run_idx)."""
    with_tools = condition == "with_tools"
    tmp = Path(tempfile.mkdtemp(prefix="br_bench_"))
    try:
        work_repo = tmp / task["repo"]
        shutil.copytree(
            src_repo,
            work_repo,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".blastradius", "*.pyc"),
        )
        _clear_blastradius_cache(work_repo)

        if with_tools:
            prompt = (
                "Before editing any shared Python symbol, use the blastradius MCP "
                "tools (`get_blast_radius` and `get_symbol_callers`) to locate all "
                "callers, re-exports, and affected tests. Treat `name-match-only` "
                "results as candidates to verify rather than proof.\n\n"
                f"Task: {task['prompt']}"
            )
        else:
            prompt = task["prompt"]

        cmd = _build_codex_cmd(work_repo, with_tools=with_tools, prompt=prompt)
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
            timed_out = False
            metrics = _parse_codex_jsonl(proc.stdout)
            stderr_tail = (proc.stderr or "")[-400:]
            exit_code = proc.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            metrics = _parse_codex_jsonl(exc.stdout or "")
            stderr_tail = (exc.stderr or "")[-400:]
            exit_code = -1
        wall_s = round(time.perf_counter() - t0, 3)

        verdict = _verify_task_edit(work_repo, task, repo_cfg)
        return {
            "task_id": task["id"],
            "repo": task["repo"],
            "condition": condition,
            "run": run_idx,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "wall_time_s": wall_s,
            "stderr_tail": stderr_tail,
            **metrics,
            **verdict,
        }
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def run_agent_benchmark(
    tasks: list[dict[str, Any]],
    repos_cfg: dict[str, Any],
    repos_dir: Path,
    runs: int,
    timeout_s: int,
    workers: int = 1,
    checkpoint_path: Path | None = None,
) -> dict[str, Any]:
    """Run live A/B agent evaluation (without_tools vs with_tools) via codex exec."""
    repo_paths = {
        name: _ensure_repo(name, cfg, repos_dir)
        for name, cfg in repos_cfg.items()
    }

    conditions = ("without_tools", "with_tools")
    jobs = [
        (task, condition, run_idx)
        for task in tasks
        for condition in conditions
        for run_idx in range(1, runs + 1)
    ]

    raw_runs: list[dict[str, Any]] = []
    lock = threading.Lock()

    def _summarize(items: list[dict[str, Any]]) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        for cond in conditions:
            subset = [r for r in items if r["condition"] == cond]
            pass_count = sum(1 for r in subset if r["passed"])
            summary[cond] = {
                "runs": len(subset),
                "passed": pass_count,
                "pass_rate": round(pass_count / len(subset), 4) if subset else 0.0,
                "wall_time_s": _summary_stats([float(r["wall_time_s"]) for r in subset]),
                "turns": _summary_stats([float(r["turns"]) for r in subset]),
                "total_tool_calls": _summary_stats([float(r["total_tool_calls"]) for r in subset]),
                "input_tokens": _summary_stats([float(r["input_tokens"]) for r in subset]),
                "output_tokens": _summary_stats([float(r["output_tokens"]) for r in subset]),
                "wrong_edit_count": sum(len(r["unexpected_edits"]) for r in subset),
            }
        return {
            "mode": "agent",
            "runner": "codex-exec",
            "repos": sorted({t["repo"] for t in tasks}),
            "task_count": len(tasks),
            "runs_per_condition": runs,
            "summary": summary,
            "runs": items,
        }

    def _run_job(job: tuple[dict[str, Any], str, int]) -> dict[str, Any]:
        task, condition, run_idx = job
        res = _run_single_agent_trial(
            task,
            condition,
            run_idx,
            repo_paths[task["repo"]],
            repos_cfg[task["repo"]],
            timeout_s,
        )
        with lock:
            raw_runs.append(res)
            print(
                f"[{len(raw_runs)}/{len(jobs)}] {res['task_id']} {condition} r{run_idx}: "
                f"passed={res['passed']} wall={res['wall_time_s']}s "
                f"calls={res['total_tool_calls']} mcp={res['mcp_tool_calls']} "
                f"in={res['input_tokens']} out={res['output_tokens']}",
                file=sys.stderr,
                flush=True,
            )
            if checkpoint_path is not None:
                checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                checkpoint_path.write_text(
                    json.dumps(_summarize(raw_runs), indent=2) + "\n",
                    encoding="utf-8",
                )
        return res

    if workers <= 1:
        for job in jobs:
            _run_job(job)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_run_job, jobs))

    raw_runs.sort(key=lambda r: (r["task_id"], r["condition"], r["run"]))
    return _summarize(raw_runs)


def main() -> int:
    """CLI entry point for BlastRadius benchmarks."""
    parser = argparse.ArgumentParser(description="Run BlastRadius benchmarks.")
    parser.add_argument(
        "--suite",
        choices=["python", "typescript", "fullstack", "v13_contracts"],
        default="python",
        help="Benchmark suite: pinned Python repos, TS repos, fullstack RBAC, or v1.3 contracts.",
    )
    parser.add_argument(
        "--mode",
        choices=["static", "agent", "git-replay"],
        default="static",
        help="Benchmark mode: static AST/recall/latency, git-replay, or live agent A/B.",
    )
    parser.add_argument(
        "--repos-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "blastradius-benchmark-repos",
        help="Directory holding pinned benchmark repository clones.",
    )
    parser.add_argument("--runs", type=int, default=3, help="Runs per task/condition.")
    parser.add_argument("--task-ids", nargs="*", default=None, help="Optional subset of task IDs.")
    parser.add_argument(
        "--timeout", type=int, default=180, help="Per-run agent timeout in seconds."
    )
    parser.add_argument(
        "--workers", type=int, default=1, help="Parallel worker threads for agent mode."
    )
    parser.add_argument(
        "--max-commits",
        type=int,
        default=15,
        help="Maximum code-only commits evaluated in git-replay mode.",
    )
    parser.add_argument("--out", type=Path, default=None, help="Output JSON path.")
    args = parser.parse_args()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    if args.mode == "git-replay":
        from benchmarks.eval_modes import run_git_replay_benchmark

        out_path = args.out or (RESULTS_DIR / "git_replay_eval.json")
        report = run_git_replay_benchmark(
            REPO_ROOT, runs=args.runs, max_commits=args.max_commits
        )
    elif args.suite == "v13_contracts":
        from benchmarks.v13_contract_suite import measure_wire_and_schema, run_v13_contract_suite

        report = {
            "contract_suite": run_v13_contract_suite(),
            "wire_and_schema": measure_wire_and_schema(),
        }
        out_path = args.out or (RESULTS_DIR / "v13_contracts_eval.json")
    elif args.suite == "fullstack" and args.mode == "static":
        from benchmarks.eval_modes import run_fullstack_benchmark

        fs_tasks = json.loads(
            (BENCHMARKS_DIR / "tasks" / "tasks_fullstack.json").read_text(encoding="utf-8")
        )
        if args.task_ids:
            wanted = set(args.task_ids)
            fs_tasks = [t for t in fs_tasks if t["id"] in wanted]
        fs_repo = REPO_ROOT / "tests" / "fixtures" / "fullstack_rbac_repo"
        report = run_fullstack_benchmark(fs_tasks, fs_repo, runs=args.runs)
        out_path = args.out or (RESULTS_DIR / "fullstack_eval.json")
    elif args.suite == "fullstack" and args.mode == "agent":
        from benchmarks.fullstack_agent import run_fullstack_agent_benchmark

        fs_tasks = json.loads(
            (BENCHMARKS_DIR / "tasks" / "tasks_fullstack.json").read_text(encoding="utf-8")
        )
        if args.task_ids:
            wanted = set(args.task_ids)
            fs_tasks = [t for t in fs_tasks if t["id"] in wanted]
        fs_repo = REPO_ROOT / "tests" / "fixtures" / "fullstack_rbac_repo"
        report = run_fullstack_agent_benchmark(
            fs_tasks,
            fs_repo,
            runs=args.runs,
            timeout_s=args.timeout,
            workers=args.workers,
            checkpoint_path=args.out,
        )
        out_path = args.out or (RESULTS_DIR / "agent_ab_eval.json")
    else:
        repos_cfg_path = (
            TS_REPOS_CONFIG_PATH if args.suite == "typescript" else REPOS_CONFIG_PATH
        )
        tasks_cfg_path = TS_TASKS_PATH if args.suite == "typescript" else TASKS_PATH
        repos_cfg = json.loads(repos_cfg_path.read_text(encoding="utf-8"))
        tasks = json.loads(tasks_cfg_path.read_text(encoding="utf-8"))
        if args.task_ids:
            wanted = set(args.task_ids)
            tasks = [t for t in tasks if t["id"] in wanted]

        if args.mode == "static":
            report = run_static_benchmark(tasks, repos_cfg, args.repos_dir, runs=args.runs)
            default_name = (
                "static_eval_ts.json" if args.suite == "typescript" else "static_eval.json"
            )
            out_path = args.out or (RESULTS_DIR / default_name)
        else:
            default_name = (
                "agent_eval_ts.json" if args.suite == "typescript" else "agent_eval.json"
            )
            out_path = args.out or (RESULTS_DIR / default_name)
            report = run_agent_benchmark(
                tasks,
                repos_cfg,
                args.repos_dir,
                runs=args.runs,
                timeout_s=args.timeout,
                workers=args.workers,
                checkpoint_path=out_path,
            )

    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote benchmark results to {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
