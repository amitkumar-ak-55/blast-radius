"""Phase 2 tests: symbol/route target resolution and ``view="plan"`` brief."""

from __future__ import annotations

import json
from pathlib import Path

from blastradius.core_stdio import _call, _tools
from blastradius.plan_format import build_plan_payload
from blastradius.server import run_get_blast_radius


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_fullstack_repo(tmp_path: Path) -> Path:
    _write(
        tmp_path / "backend" / "routes.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n\n"
        "def helper(x: int) -> int:\n"
        "    return x + 1\n\n"
        "@router.get('/api/items')\n"
        "def list_items():\n"
        "    return helper(1)\n",
    )
    _write(
        tmp_path / "backend" / "service.py",
        "from backend.routes import helper\n\n"
        "def run_service() -> int:\n"
        "    return helper(2)\n",
    )
    _write(
        tmp_path / "frontend" / "index.ts",
        "export { useItems } from './hooks';\n",
    )
    _write(
        tmp_path / "frontend" / "hooks.ts",
        "export async function useItems() {\n"
        "  return fetch('/api/items');\n"
        "}\n",
    )
    _write(
        tmp_path / "tests" / "test_routes.py",
        "from backend.routes import helper\n\n"
        "def test_helper():\n"
        "    assert helper(1) == 2\n",
    )
    return tmp_path


def test_symbol_and_route_resolution_and_plan_view(tmp_path: Path) -> None:
    repo = _make_fullstack_repo(tmp_path)

    # 1. Symbol-only lookup without filepath or modified_lines
    plan_res = run_get_blast_radius(
        symbol="helper",
        repo_path=str(repo),
        output_profile="compact",
        view="plan",
    )
    assert plan_res["view"] == "plan"
    assert plan_res["target"]["file"] == "backend/routes.py"
    assert "sites_by_file" not in plan_res
    stages = [s["stage"] for s in plan_res["plan"]["edit_order"]]
    assert stages == ["backend", "barrel_shared", "frontend", "tests"]
    assert plan_res["plan"]["scan_summary"]["indexed_files"] == 5
    assert plan_res["plan"]["scan_summary"]["snippet_mode"] == "window"
    assert "snippet" in plan_res["plan"]["edit_order"][0]["files"][0]["sites"][0]

    # 2. HTTP route lookup without filepath or modified_lines
    route_res = run_get_blast_radius(
        symbol="GET /api/items",
        repo_path=str(repo),
        output_profile="compact",
        view="plan",
    )
    assert route_res["target"]["file"] == "backend/routes.py"
    assert any(
        f["file"] == "frontend/hooks.ts"
        for s in route_res["plan"]["edit_order"]
        for f in s["files"]
    )

    # 3. filepath alone without modified_lines or symbol returns validation error
    err_res = run_get_blast_radius(
        filepath="backend/routes.py",
        repo_path=str(repo),
        output_profile="compact",
    )
    assert "error" in err_res
    assert err_res["total_affected"] == 0


def test_ambiguous_symbol_disambiguation(tmp_path: Path) -> None:
    _write(tmp_path / "a.py", "def dup():\n    return 1\n")
    _write(tmp_path / "b.py", "def dup():\n    return 2\n")
    res = run_get_blast_radius(
        symbol="dup",
        repo_path=str(tmp_path),
        output_profile="compact",
        view="plan",
    )
    assert res["ambiguous"] is True
    assert len(res["candidates"]) == 2
    assert res["truncated"] is False


def test_adaptive_snippet_compression_tiers(tmp_path: Path) -> None:
    for n, expected_mode in ((5, "window"), (15, "one_line"), (35, "location")):
        sites = [
            {
                "file": f"pkg/mod_{i}.py",
                "line": i + 1,
                "qualified_name": f"pkg.mod_{i}.fn",
                "confidence": "direct",
                "snippet": f"helper({i})",
            }
            for i in range(n)
        ]
        plan, trunc, omitted = build_plan_payload(
            {"affected": sites, "test_files": [], "blind_spots": []},
            tmp_path,
            indexed_files=100,
        )
        assert plan["scan_summary"]["snippet_mode"] == expected_mode
        assert plan["scan_summary"]["direct"] == n
        assert trunc is False
        assert omitted == 0


def test_core_stdio_supports_plan_and_version(tmp_path: Path) -> None:
    from blastradius import __version__

    repo = _make_fullstack_repo(tmp_path)
    tools = _tools()
    get_tool = next(t for t in tools if t["name"] == "get_blast_radius")
    assert get_tool["inputSchema"]["required"] == []
    assert "plan" in get_tool["inputSchema"]["properties"]["view"]["enum"]
    assert "symbol" in get_tool["inputSchema"]["properties"]
    assert len(json.dumps(tools, sort_keys=True, separators=(",", ":"))) < 2600

    out = _call("get_blast_radius", {"symbol": "helper", "view": "plan", "repo_path": str(repo)})
    assert "structuredContent" not in out
    payload = json.loads(out["content"][0]["text"])
    assert payload["view"] == "plan"
    assert isinstance(__version__, str) and __version__
