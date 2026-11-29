"""Grader for signature-change-create-user task eval."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from blastradius.server import run_get_blast_radius


def grade(repo_root: Path) -> bool:
    """Assert BlastRadius returns expected direct/via-import affected symbols and tests."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_root = Path(tmp) / "mini_repo"
        shutil.copytree(repo_root / "tests" / "fixtures" / "mini_repo", copy_root)
        res = run_get_blast_radius("auth.py", "5-11", repo_path=str(copy_root))

    affected = {(a["file"], a["function"], a["confidence"]) for a in res["affected"]}
    expected = {
        ("routes.py", "handle_register", "direct"),
        ("workers.py", "send_welcome_email", "direct"),
        ("cli.py", "main", "via-import"),
    }
    tests = {t["file"] for t in res["test_files"]}
    return expected.issubset(affected) and {"tests/test_auth.py", "tests/test_routes.py"} <= tests
