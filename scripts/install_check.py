#!/usr/bin/env python3
"""Verify BlastRadius installs, stays silent on stdout, and indexes a repo cleanly."""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
from pathlib import Path


def main() -> int:
    """Run end-to-end installation and smoke checks."""
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    try:
        import blastradius
        from blastradius.server import (
            mcp,
            run_get_blast_radius,
            run_get_symbol_callers,
            run_get_type_definition,
        )
    except ImportError as exc:
        print(f"ERROR: failed to import blastradius: {exc}", file=sys.stderr)
        return 1

    print(f"blastradius {blastradius.__version__} imported", file=sys.stderr)

    # Verify MCP server exposes all three expected tool names.
    if hasattr(mcp, "_tool_manager"):
        tool_names = set(mcp._tool_manager._tools.keys())
    else:
        tool_names = set()
    expected_tools = {"get_symbol_callers", "get_blast_radius", "get_type_definition"}
    if tool_names and not expected_tools.issubset(tool_names):
        print(f"ERROR: missing MCP tools: {expected_tools - tool_names}", file=sys.stderr)
        return 1

    # Smoke-test indexing and all three tools on a temporary copy/repo, verifying zero stdout.
    with tempfile.TemporaryDirectory() as tmp:
        sample = Path(tmp)
        (sample / "pyproject.toml").write_text('[project]\nname = "smoke"\n', encoding="utf-8")
        (sample / "core.py").write_text(
            'def greet(name: str) -> str:\n    """Return greeting."""\n    return f"hi {name}"\n',
            encoding="utf-8",
        )
        (sample / "app.py").write_text(
            "from core import greet\n\ndef run() -> str:\n    return greet('world')\n",
            encoding="utf-8",
        )
        (sample / "test_app.py").write_text(
            "from app import run\n\ndef test_run() -> None:\n    assert run() == 'hi world'\n",
            encoding="utf-8",
        )

        captured_stdout = io.StringIO()
        with contextlib.redirect_stdout(captured_stdout):
            callers = run_get_symbol_callers("greet", repo_path=str(sample))
            blast = run_get_blast_radius("core.py", 1, repo_path=str(sample))
            typedef = run_get_type_definition("greet", repo_path=str(sample))

        if captured_stdout.getvalue():
            print("ERROR: tool execution wrote to stdout (breaks MCP stdio)!", file=sys.stderr)
            return 1

        if callers["total_callers"] != 1:
            print(f"ERROR: expected 1 caller, got {callers}", file=sys.stderr)
            return 1
        if not any(t["file"] == "test_app.py" for t in blast["test_files"]):
            print(f"ERROR: expected test_app.py in test_files, got {blast}", file=sys.stderr)
            return 1
        if typedef["definitions"][0]["signature"] != "def greet(name: str) -> str":
            print(f"ERROR: unexpected signature: {typedef}", file=sys.stderr)
            return 1

    print("Install check passed.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
