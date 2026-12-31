"""Tests for v1.5.3 route normalization, plan ranking, RSS compaction, and pilot parser."""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.live_pilot.run_pilot import _render_report
from benchmarks.live_pilot.transcript_parser import parse_transcript
from blastradius.blast import resolve_blast_target
from blastradius.lazy_graph_view import ColumnarEdgeTable
from blastradius.plan_format import build_plan_payload
from blastradius.server import ensure_graph_state, run_get_blast_radius


def test_http_and_api_route_normalization(tmp_path: Path) -> None:
    """Resolve 'HTTP /user/pats' and 'GET /api/manage/discord-bot/config' cleanly."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='r'\nversion='0.1'\n", encoding="utf-8"
    )
    pat = tmp_path / "backend" / "pat" / "api.py"
    pat.parent.mkdir(parents=True)
    pat.write_text(
        'from fastapi import APIRouter\n'
        'router = APIRouter(prefix="/user/pats")\n'
        '@router.get("")\n'
        'def list_tokens(): return []\n'
        '@router.post("")\n'
        'def create_token(): return {}\n',
        encoding="utf-8",
    )
    bot = tmp_path / "backend" / "discord_bot" / "api.py"
    bot.parent.mkdir(parents=True)
    bot.write_text(
        'from fastapi import APIRouter\n'
        'router = APIRouter(prefix="/manage/admin/discord-bot")\n'
        '@router.get("/config")\n'
        'def get_bot_config(): return {}\n'
        '@router.post("/config")\n'
        'def set_bot_config(): return {}\n',
        encoding="utf-8",
    )
    web = tmp_path / "web" / "pat_view.tsx"
    web.parent.mkdir(parents=True)
    web.write_text(
        'const k = "/api/user/pats";\n'
        'export function usePats() { return fetch("/api/user/pats", { method: "POST" }); }\n',
        encoding="utf-8",
    )

    graph, _, _ = ensure_graph_state(tmp_path)
    r_http = resolve_blast_target(graph, tmp_path, symbol="HTTP /user/pats")
    assert r_http["ambiguous"] is True
    assert len(r_http["candidates"]) == 2

    r_api = resolve_blast_target(graph, tmp_path, symbol="GET /api/manage/discord-bot/config")
    assert r_api["ok"] is True
    assert r_api["resolved_route"]["path"] == "/manage/admin/discord-bot/config"

    plan = run_get_blast_radius(
        symbol="GET /user/pats", view="plan", repo_path=str(tmp_path),
        output_profile="compact", profile="core",
    )
    files = {
        f["file"]
        for st in plan["plan"]["edit_order"]
        for f in st["files"]
    }
    assert "web/pat_view.tsx" in files


def test_direct_first_round_robin_preserves_all_direct_files() -> None:
    """High-fanout file must not crowd out other direct files under tight max_tokens."""
    sites = [
        {
            "file": "a_noisy.py", "line": i + 1, "symbol": f"fn_{i}",
            "confidence": "direct", "snippet": "",
        }
        for i in range(40)
    ] + [
        {
            "file": "z_caller.py", "line": 10, "symbol": "z_fn",
            "confidence": "direct", "snippet": "",
        },
    ]
    plan, trunc, _ = build_plan_payload(
        {"affected": sites, "test_files": [], "blind_spots": []},
        None,
        indexed_files=2,
        max_tokens=300,
    )
    assert trunc is True
    files = {f["file"] for st in plan["edit_order"] for f in st["files"]}
    assert "a_noisy.py" in files
    assert "z_caller.py" in files


def test_columnar_edge_table_sequence_contract() -> None:
    """ColumnarEdgeTable behaves as a Sequence of 10-tuples."""
    raw = [[0, 1, "call", "direct", 42, "", 0, "foo()", False, 3]]
    tbl = ColumnarEdgeTable(raw)
    assert len(tbl) == 1
    assert tbl[0] == (0, 1, "call", "direct", 42, "", 0, "foo()", False, 3)


def test_transcript_parser_unclosed_and_error_mcp_calls() -> None:
    """Unclosed item.started mcp_tool_call counts as timed out; error JSON is separated."""
    lines = [
        json.dumps({
            "type": "item.completed",
            "item": {
                "id": "i1", "type": "mcp_tool_call", "status": "completed",
                "result": {"content": [{"type": "text", "text": '{"error":"not found"}'}]},
            },
        }),
        json.dumps({
            "type": "item.started",
            "item": {"id": "i2", "type": "mcp_tool_call", "status": "in_progress"},
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"id": "i3", "type": "file_change"},
        }),
    ]
    parsed = parse_transcript("\n".join(lines))
    assert parsed["mcp_error_or_ambiguous_calls"] == 1
    assert parsed["mcp_plan_delivered_calls"] == 0
    assert parsed["mcp_called_before_first_edit"] is False
    assert parsed["mcp_timed_out_calls"] == 1
    assert parsed["mcp_failed_calls"] == 1


def test_render_report_shows_extended_recall() -> None:
    """Report renders bonus_fixed/bonus_total alongside core_fixed/core_total."""
    manifest = {
        "onyx_sha": "abc", "blastradius_version": "1.5.3", "manifest_sha256": "deadbeef",
    }
    row = {
        "run_id": "R01_T1_gps", "task_id": "T1", "arm": "gps", "pass_at_1": 1,
        "core_fixed": 2, "core_total": 2, "core_recall": 1.0,
        "bonus_fixed": 3, "bonus_total": 3, "extended_recall": 1.0,
        "collateral_count": 0, "grep_read_calls": 2, "input_tokens": 10,
        "cache_read_tokens": 5, "output_tokens": 2, "total_tokens": 12,
        "turns": 1, "total_wall_s": 1.0, "blastradius_overhead_s": 0.0,
        "hook_blocks": 0, "mcp_calls": 1, "mcp_called_before_first_edit": True,
    }
    md = _render_report(manifest, [row])
    assert "2/2+3/3 (100%)" in md
