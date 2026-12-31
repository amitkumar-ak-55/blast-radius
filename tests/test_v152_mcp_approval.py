"""Tests for v1.5.2 MCP read-only annotations across core_stdio and server profiles."""

from __future__ import annotations

import asyncio
import io
import json
import sys

from blastradius import core_stdio
from blastradius.server import create_mcp_server

EXPECTED_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def test_core_stdio_tools_list_emits_read_only_annotations(monkeypatch) -> None:
    """Every tool in core_stdio tools/list exposes all 4 read-only annotations."""
    reqs = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    ]) + "\n"
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(reqs))
    monkeypatch.setattr(sys, "stdout", buf)
    core_stdio.run()

    lines = [json.loads(ln) for ln in buf.getvalue().splitlines() if ln.strip()]
    tools_resp = next(item for item in lines if item.get("id") == 2)
    tools = tools_resp["result"]["tools"]
    assert [t["name"] for t in tools] == ["get_blast_radius", "verify_edit_impact"]
    for tool in tools:
        assert tool["annotations"] == EXPECTED_ANNOTATIONS


def test_server_profiles_emit_read_only_annotations() -> None:
    """Every tool in server.py (full and compact profiles) exposes all 4 read-only annotations."""
    for profile, output_profile, expected_count in (
        ("full", "full", 5),
        ("full", "compact", 5),
        ("core", "compact", 2),
    ):
        srv = create_mcp_server(profile=profile, output_profile=output_profile)
        tools = asyncio.run(srv.list_tools())
        assert len(tools) == expected_count
        for t in tools:
            ann = t.annotations.model_dump(by_alias=True) if t.annotations is not None else {}
            for k, v in EXPECTED_ANNOTATIONS.items():
                assert ann.get(k) is v
