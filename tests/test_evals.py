"""Tests validating SKILL.md eval cases and running all eval graders."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EVALS_DIR = ROOT / "evals"


def test_trigger_eval_counts_and_balance() -> None:
    """Verify trigger evals include balanced positive and negative near-misses."""
    data = json.loads((EVALS_DIR / "trigger-evals" / "cases.json").read_text(encoding="utf-8"))
    assert len(data["positive"]) >= 12
    assert len(data["negative"]) >= 12
    assert len(data["positive"]) == len(data["negative"])


def test_all_task_eval_graders_pass() -> None:
    """Run every task eval grader against fixture repositories."""
    graders = sorted(EVALS_DIR.glob("*/graders/grade.py"))
    assert len(graders) >= 6
    for grader_path in graders:
        case_name = grader_path.parent.parent.name
        assert (grader_path.parent.parent / "prompt.md").is_file()
        assert (grader_path.parent.parent / "case.yaml").is_file()
        spec = importlib.util.spec_from_file_location(f"test_grader_{case_name}", grader_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.grade(ROOT) is True, f"Eval grader failed: {case_name}"
