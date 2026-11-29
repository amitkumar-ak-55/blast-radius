"""Grader for modify-method-user-save task eval."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from blastradius.server import run_get_blast_radius, run_get_symbol_callers


def grade(repo_root: Path) -> bool:
    """Assert User.save callers and transitive blast radius resolve accurately."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_root = Path(tmp) / "mini_repo"
        shutil.copytree(repo_root / "tests" / "fixtures" / "mini_repo", copy_root)
        callers = run_get_symbol_callers("User.save", repo_path=str(copy_root))
        blast = run_get_blast_radius("models/user.py", "14-20", repo_path=str(copy_root))

    caller_pairs = {
        (c["file"], c["enclosing_function"], c["confidence"])
        for c in callers["callers"]
    }
    affected = {(a["file"], a["function"]) for a in blast["affected"]}
    tests = {t["file"] for t in blast["test_files"]}
    return (
        ("auth.py", "create_user", "direct") in caller_pairs
        and ("routes.py", "handle_register") in affected
        and {"tests/test_auth.py", "tests/test_routes.py"} <= tests
    )
