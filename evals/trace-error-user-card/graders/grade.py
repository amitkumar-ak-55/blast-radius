"""Grader for trace-error-user-card task eval."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from blastradius.server import run_trace_error

TRACEBACK = """TypeError: Cannot read properties of undefined (reading 'toLowerCase')
    at formatEmail (http://localhost:5173/src/utils/format.ts?t=123:3:14)
    at UserCard (webpack-internal:///./src/components/UserCard.tsx:10:17)
    at renderWithHooks (http://localhost:5173/node_modules/react-dom/cjs/react-dom.development.js:120:5)
"""


def grade(repo_root: Path) -> bool:
    """Assert trace_error maps browser/bundler stack frames cleanly and ignores node_modules."""
    with tempfile.TemporaryDirectory() as tmp:
        copy_root = Path(tmp) / "mini_ts_repo"
        shutil.copytree(repo_root / "tests" / "fixtures" / "mini_ts_repo", copy_root)
        res = run_trace_error(TRACEBACK, repo_path=str(copy_root))

    if res["in_repo_frames"] != 2 or res["external_frames"] != 1:
        return False
    frame_defs = {(f["file"], f["enclosing_function"]) for f in res["frames"]}
    if frame_defs != {
        ("src/utils/format.ts", "formatEmail"),
        ("src/components/UserCard.tsx", "UserCard"),
    }:
        return False
    caller_files = {c["file"] for c in res["callers"]}
    test_files = {t["file"] for t in res["test_files"]}
    return "src/pages/ProfilePage.tsx" in caller_files and {
        "src/components/UserCard.test.tsx",
        "src/services/userService.test.ts",
    } <= test_files
