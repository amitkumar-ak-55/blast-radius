"""Core stdio profile and scheduling regressions."""

from __future__ import annotations

from typing import Any

from blastradius import core_stdio, server


def test_core_call_propagates_compact_profile(monkeypatch: Any) -> None:
    captured: dict[str, Any] = {}

    def fake_blast(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"truncated": False}

    monkeypatch.setattr(server, "run_get_blast_radius", fake_blast)
    core_stdio._call("get_blast_radius", {"filepath": "a.py", "modified_lines": 1})
    assert captured["output_profile"] == "compact"
    assert captured["profile"] == "core"
