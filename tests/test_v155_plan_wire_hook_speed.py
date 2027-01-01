"""Tests for v1.5.5 plan completeness signal, single-copy wire, and Stop Hook scoping."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from benchmarks.live_pilot.transcript_parser import parse_transcript
from blastradius.core_stdio import _call
from blastradius.incremental_check import prepare_graphless_check_state
from blastradius.plan_format import build_plan_payload
from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.server import ensure_graph_state


def test_direct_callers_complete_vs_direct_dropped() -> None:
    """Overflow-only trimming keeps truncated=False; dropping direct sets truncated=True."""
    overflow_sites = [
        {
            "file": "app/caller.py",
            "line": 10,
            "symbol": "app.caller.use_it",
            "confidence": "direct",
            "snippet": "",
        },
        *[
            {
                "file": f"app/via_{i}.py",
                "line": i + 1,
                "symbol": f"app.via_{i}.f",
                "confidence": "via-import",
                "snippet": "",
            }
            for i in range(60)
        ],
    ]
    plan, trunc, omitted = build_plan_payload(
        {"affected": overflow_sites, "test_files": [], "blind_spots": []},
        None,
        indexed_files=61,
        max_tokens=300,
    )
    assert omitted == 0
    assert trunc is False
    assert plan["scan_summary"]["direct_callers_complete"] is True
    assert plan["scan_summary"]["overflow_omitted_count"] > 0

    direct_heavy = [
        {
            "file": f"app/dir_{i}.py",
            "line": i + 1,
            "symbol": f"app.dir_{i}.f",
            "confidence": "direct",
            "snippet": "",
        }
        for i in range(60)
    ]
    plan_d, trunc_d, omitted_d = build_plan_payload(
        {"affected": direct_heavy, "test_files": [], "blind_spots": []},
        None,
        indexed_files=60,
        max_tokens=300,
    )
    assert omitted_d > 0
    assert trunc_d is True
    assert plan_d["scan_summary"]["direct_callers_complete"] is False


def test_core_stdio_single_copy_wire_and_transcript_parser(tmp_path: Path) -> None:
    """core_stdio omits structuredContent and transcript_parser reads content[0].text."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='r'\nversion='0.1'\n", encoding="utf-8"
    )
    (tmp_path / "a.py").write_text("def target(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("from a import target\n\ny = target(1)\n", encoding="utf-8")

    out = _call(
        "get_blast_radius", {"symbol": "target", "view": "plan", "repo_path": str(tmp_path)}
    )
    assert "structuredContent" not in out
    assert out["isError"] is False
    payload = json.loads(out["content"][0]["text"])
    assert payload["direct_callers_complete"] is True
    assert payload["truncated"] is False

    ev = json.dumps({
        "type": "item.completed",
        "item": {
            "id": "call_1",
            "type": "mcp_tool_call",
            "status": "completed",
            "result": out,
        },
    })
    parsed = parse_transcript(ev)
    assert parsed["mcp_plan_delivered_calls"] == 1
    assert parsed["mcp_failed_calls"] == 0
    assert parsed["mcp_payload_chars"] > 0


def test_non_code_dirty_files_keep_fast_path_and_catch_breaks(tmp_path: Path) -> None:
    """Non-code dirty files do not disable mixed_http_only or hide real contract breaks."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='r'\nversion='0.1'\n", encoding="utf-8"
    )
    (tmp_path / "api.py").write_text(
        'from fastapi import APIRouter\n'
        'router = APIRouter(prefix="/user/pats")\n'
        '@router.get("")\n'
        'def list_pats(): return []\n',
        encoding="utf-8",
    )
    (tmp_path / "client.ts").write_text(
        'export async function listPats() { return fetch("/user/pats"); }\n',
        encoding="utf-8",
    )
    (tmp_path / ".test_durations").write_text("test_a 0.1\n", encoding="utf-8")

    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    ensure_graph_state(tmp_path)

    # Break route in api.py + modify non-code .test_durations, leave client.ts stale
    (tmp_path / "api.py").write_text(
        'from fastapi import APIRouter\n'
        'router = APIRouter(prefix="/user/pats-v2")\n'
        '@router.get("")\n'
        'def list_pats(): return []\n',
        encoding="utf-8",
    )
    (tmp_path / ".test_durations").write_text("test_a 0.2\n", encoding="utf-8")

    gl = prepare_graphless_check_state(
        tmp_path,
        {"api.py", ".test_durations"},
        lambda r, rel: subprocess.check_output(
            ["git", "-C", str(r), "show", f"HEAD:{rel}"], text=True
        ),
        status_verified=True,
    )
    assert gl is not None
    chk = run_repo_contract_checks(tmp_path)
    assert chk["overall_status"] == "confirmed_break"
    assert any(f.get("status") == "confirmed_break" for f in chk.get("findings", []))
