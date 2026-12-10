#!/usr/bin/env python3
"""Run all BlastRadius task eval graders and validate trigger-eval cases."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path


def main() -> int:
    """Execute all graders under evals/*/graders/grade.py."""
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    from blastradius.setup.resources import ROUTING_RULE

    for rel in ("SKILL.md", "references/output-schema.md"):
        packaged = src_dir / "blastradius/resources" / rel
        if (repo_root / rel).read_bytes() != packaged.read_bytes():
            raise ValueError(f"Packaged resource differs: {rel}")
    if ROUTING_RULE not in (repo_root / "SKILL.md").read_text(encoding="utf-8"):
        raise ValueError("Installed routing policy is missing from the skill")

    trigger_file = repo_root / "evals" / "trigger-evals" / "cases.json"
    triggers = json.loads(trigger_file.read_text(encoding="utf-8"))
    if len(triggers["positive"]) < 10 or len(triggers["negative"]) < 10:
        print(
            "ERROR: expected at least 10 positive and 10 negative trigger prompts",
            file=sys.stderr,
        )
        return 1

    graders = sorted((repo_root / "evals").glob("*/graders/grade.py"))
    if len(graders) < 5:
        print(f"ERROR: expected >= 5 task eval graders, found {len(graders)}", file=sys.stderr)
        return 1

    failed = 0
    for grader_path in graders:
        case_name = grader_path.parent.parent.name
        spec = importlib.util.spec_from_file_location(f"grader_{case_name}", grader_path)
        if spec is None or spec.loader is None:
            print(f"FAIL: cannot load {grader_path}", file=sys.stderr)
            failed += 1
            continue
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        ok = bool(mod.grade(repo_root))
        status = "PASS" if ok else "FAIL"
        print(f"[{status}] {case_name}", file=sys.stderr)
        if not ok:
            failed += 1

    print(
        f"Eval summary: {len(graders) - failed}/{len(graders)} task evals passed, "
        f"{len(triggers['positive'])}+{len(triggers['negative'])} trigger cases.",
        file=sys.stderr,
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
