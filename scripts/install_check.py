#!/usr/bin/env python3
"""Verify BlastRadius installs, stays silent on stdout, and passes a stdio MCP handshake."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def _verify_stdio_mcp(repo_root: Path, sample_repo: Path) -> bool:
    """Spawn blastradius.server over stdio and verify initialize, tools/list, and tools/call."""
    src_dir = repo_root / "src"
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    env["BLASTRADIUS_REPO_ROOT"] = str(sample_repo)

    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "install_check", "version": "0.1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "get_blast_radius",
                "arguments": {
                    "filepath": "core.py",
                    "modified_lines": 1,
                    "repo_path": str(sample_repo),
                },
            },
        },
    ]

    proc = subprocess.Popen(
        [sys.executable, "-m", "blastradius.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    responses: dict[int, dict] = {}
    try:
        for req in requests:
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            if "id" in req:
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    print(f"ERROR: non-JSON output on MCP stdout: {line!r}", file=sys.stderr)
                    return False
                if "id" in msg:
                    responses[msg["id"]] = msg
        proc.stdin.close()
        proc.wait(timeout=15)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    if proc.returncode != 0:
        err_text = proc.stderr.read() if proc.stderr else ""
        print(f"ERROR: stdio server exited with {proc.returncode}: {err_text}", file=sys.stderr)
        return False

    tools = {
        t["name"]
        for t in responses.get(2, {}).get("result", {}).get("tools", [])
    }
    expected_tools = {
        "get_symbol_callers",
        "get_blast_radius",
        "get_type_definition",
        "trace_error",
        "get_architecture_view",
        "assess_change_risk",
        "get_hidden_contracts",
        "verify_edit_impact",
        "get_calibration_status",
    }
    if not expected_tools.issubset(tools):
        print(f"ERROR: stdio tools/list missing {expected_tools - tools}", file=sys.stderr)
        return False

    if 3 not in responses:
        print("ERROR: missing response for stdio get_blast_radius call", file=sys.stderr)
        return False

    call_res = responses[3].get("result", {})
    if call_res.get("isError"):
        print(f"ERROR: stdio get_blast_radius returned error: {call_res}", file=sys.stderr)
        return False

    return True


def main() -> int:
    """Run end-to-end installation, smoke query, and optional stdio MCP handshake."""
    parser = argparse.ArgumentParser(description="Verify BlastRadius installation.")
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="Also spawn blastradius.server over stdio and verify JSON-RPC handshake.",
    )
    args = parser.parse_args()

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

    if hasattr(mcp, "_tool_manager"):
        tool_names = set(mcp._tool_manager._tools.keys())
    else:
        tool_names = set()
    expected_tools = {
        "get_symbol_callers",
        "get_blast_radius",
        "get_type_definition",
        "trace_error",
        "get_architecture_view",
        "assess_change_risk",
        "get_hidden_contracts",
        "verify_edit_impact",
        "get_calibration_status",
    }
    if tool_names and not expected_tools.issubset(tool_names):
        print(f"ERROR: missing MCP tools: {expected_tools - tool_names}", file=sys.stderr)
        return 1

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

        if args.stdio and not _verify_stdio_mcp(repo_root, sample):
            return 1

    print("Install check passed.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
