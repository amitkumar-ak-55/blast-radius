"""Schema and sanity tests for Phase 4 benchmark definitions and committed results."""

from __future__ import annotations

import json
from pathlib import Path

BENCHMARKS_DIR = Path(__file__).resolve().parent.parent / "benchmarks"


def test_repos_and_tasks_config_valid() -> None:
    """Verify benchmarks/repos.json and 18-task benchmarks/tasks/tasks.json structure."""
    repos = json.loads((BENCHMARKS_DIR / "repos.json").read_text(encoding="utf-8"))
    assert len(repos) == 3
    for _name, info in repos.items():
        assert len(info["commit"]) == 40
        assert info["url"].startswith("https://")
        assert info["test_command"]

    tasks = json.loads((BENCHMARKS_DIR / "tasks" / "tasks.json").read_text(encoding="utf-8"))
    assert 15 <= len(tasks) <= 20
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids))

    for task in tasks:
        assert task["repo"] in repos
        assert task["filepath"]
        assert task["modified_lines"]
        assert task["symbol"]
        assert task["prompt"]
        assert task["expected_caller_files"]
        assert task["expected_test_files"]
        assert task["test_command"]


def test_committed_static_eval_matches_tasks() -> None:
    """Verify committed static_eval.json covers all tasks with n=3 runs."""
    tasks = json.loads((BENCHMARKS_DIR / "tasks" / "tasks.json").read_text(encoding="utf-8"))
    static_eval = json.loads(
        (BENCHMARKS_DIR / "results" / "static_eval.json").read_text(encoding="utf-8")
    )
    assert static_eval["mode"] == "static"
    assert static_eval["task_count"] == len(tasks)
    assert static_eval["runs_per_task"] == 3
    assert len(static_eval["tasks"]) == len(tasks)
    assert static_eval["summary"]["caller_file_recall"]["median"] == 1.0
    assert static_eval["summary"]["confirmed_caller_precision"]["median"] == 1.0


def test_ts_repos_tasks_and_committed_static_eval() -> None:
    """Verify benchmarks/repos_ts.json, tasks_ts.json, and static_eval_ts.json."""
    repos = json.loads((BENCHMARKS_DIR / "repos_ts.json").read_text(encoding="utf-8"))
    assert len(repos) == 2
    for _name, info in repos.items():
        assert len(info["commit"]) == 40
        assert info["url"].startswith("https://")
        assert info["test_command"]

    tasks = json.loads((BENCHMARKS_DIR / "tasks" / "tasks_ts.json").read_text(encoding="utf-8"))
    assert len(tasks) >= 6
    ids = [t["id"] for t in tasks]
    assert len(ids) == len(set(ids))
    for task in tasks:
        assert task["repo"] in repos
        assert task["filepath"]
        assert task["modified_lines"]
        assert task["symbol"]
        assert task["prompt"]
        assert task["expected_caller_files"]
        assert task["expected_test_files"]
        assert task["test_command"]

    ts_eval = json.loads(
        (BENCHMARKS_DIR / "results" / "static_eval_ts.json").read_text(encoding="utf-8")
    )
    assert ts_eval["mode"] == "static"
    assert ts_eval["task_count"] == len(tasks)
    assert ts_eval["runs_per_task"] == 3
    assert len(ts_eval["tasks"]) == len(tasks)
    assert ts_eval["summary"]["caller_file_recall"]["median"] == 1.0
    assert ts_eval["summary"]["confirmed_caller_precision"]["median"] == 1.0
