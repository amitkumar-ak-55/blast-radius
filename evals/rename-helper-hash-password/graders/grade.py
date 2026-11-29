"""Grader for rename-helper-hash-password task eval."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from blastradius.server import run_get_blast_radius


def grade(repo_root: Path) -> bool:
    """Assert BlastRadius returns direct and via-import dependents of hash_password."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_root = Path(tmp) / "mini_repo"
        shutil.copytree(repo_root / "tests" / "fixtures" / "mini_repo", copy_root)
        res = run_get_blast_radius("utils.py", "5-11", repo_path=str(copy_root))

    affected = {(a["file"], a["function"], a["confidence"]) for a in res["affected"]}
    expected = {
        ("auth.py", "create_user", "direct"),
        ("auth.py", "validate_token", "direct"),
        ("routes.py", "handle_login", "via-import"),
        ("cli.py", "main", "via-import"),
    }
    tests = {t["file"] for t in res["test_files"]}
    return expected.issubset(affected) and {"tests/test_auth.py", "tests/test_routes.py"} <= tests
