"""Phase 3 tests: PreToolUse GPS hook, session dedup, init --agent --prepare, and uninstall."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from blastradius import snapshot_service as snapshots
from blastradius.hooks.claude_pre_edit import evaluate_hook_payload
from blastradius.server import run_get_blast_radius


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_repo(tmp_path: Path) -> Path:
    _write(
        tmp_path / "pkg" / "core.py",
        "def dec(fn):\n"
        "    return fn\n\n"
        "@dec\n"
        "def compute(x: int) -> int:\n"
        "    return x + 1\n",
    )
    _write(
        tmp_path / "pkg" / "caller.py",
        "from pkg.core import compute\n\n"
        "def run() -> int:\n"
        "    return compute(5)\n",
    )
    return tmp_path


def test_pre_tool_use_edit_write_multiedit_and_dedup(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    snapshots.ensure_graph_state(repo, persist_cache=True)

    # 1. Read and Grep are ignored cleanly
    for ignored in ("Read", "Grep", "Glob"):
        assert (
            evaluate_hook_payload(
                {
                    "hook_event_name": "PreToolUse",
                    "tool_name": ignored,
                    "tool_input": {"file_path": str(repo / "pkg" / "core.py")},
                },
                cwd=repo,
            )
            is None
        )

    # 2. Edit on @dec decorator maps to compute() and returns caller context
    out = evaluate_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(repo / "pkg" / "core.py"),
                "old_string": "@dec\ndef compute(x: int) -> int:",
            },
        },
        cwd=repo,
    )
    assert out is not None
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "pkg/caller.py:4 [direct]" in ctx
    assert "return compute(5)" in ctx

    # 3. Second PreToolUse on same symbol is deduplicated silently
    out2 = evaluate_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(repo / "pkg" / "core.py"),
                "old_string": "return x + 1",
            },
        },
        cwd=repo,
    )
    assert out2 is None


def test_mcp_to_hook_dedup(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    snapshots.ensure_graph_state(repo, persist_cache=True)
    run_get_blast_radius(
        symbol="compute", repo_path=str(repo), output_profile="compact", view="plan"
    )

    out = evaluate_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(repo / "pkg" / "core.py"),
                "old_string": "return x + 1",
            },
        },
        cwd=repo,
    )
    assert out is None


def test_init_agent_prepare_doctor_and_uninstall_sqlite(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "blastradius.cli",
            "init",
            "--agent",
            "claude",
            "--repo",
            str(repo),
            "--yes",
            "--prepare",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert (repo / ".blastradius" / "cache.sqlite").is_file()
    settings = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert "PreToolUse" in settings["hooks"]
    assert settings["hooks"]["PreToolUse"][0]["matcher"] == "Edit|Write|MultiEdit"
    assert "Stop" in settings["hooks"]

    doc = subprocess.run(
        [sys.executable, "-m", "blastradius.cli", "doctor", "--repo", str(repo), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert doc.returncode == 0, doc.stdout
    doc_json = json.loads(doc.stdout)
    assert doc_json["healthy"] is True
    assert doc_json["cache"]["cache_sqlite_exists"] is True

    un = subprocess.run(
        [
            sys.executable,
            "-m",
            "blastradius.cli",
            "uninstall",
            "--repo",
            str(repo),
            "--yes",
            "--remove-cache",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert un.returncode == 0, un.stderr
    assert not (repo / ".blastradius" / "cache.sqlite").exists()
