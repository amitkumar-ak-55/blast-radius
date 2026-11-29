"""Grader for type-contract-user-init task eval."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from blastradius.server import run_get_blast_radius, run_get_type_definition


def grade(repo_root: Path) -> bool:
    """Assert User.__init__ signature and downstream instantiation blast radius."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_root = Path(tmp) / "mini_repo"
        shutil.copytree(repo_root / "tests" / "fixtures" / "mini_repo", copy_root)
        typedef = run_get_type_definition("User.__init__", repo_path=str(copy_root))
        blast = run_get_blast_radius("models/user.py", "7-12", repo_path=str(copy_root))

    sigs = [d["signature"] for d in typedef["definitions"]]
    affected = {(a["file"], a["function"], a["confidence"]) for a in blast["affected"]}
    return (
        sigs == ["def __init__(self, name: str, email: str, password_hash: str) -> None"]
        and {
            ("auth.py", "create_user", "direct"),
            ("routes.py", "handle_register", "via-import"),
            ("workers.py", "send_welcome_email", "via-import"),
        }.issubset(affected)
    )
