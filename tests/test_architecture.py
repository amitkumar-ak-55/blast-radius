"""Tests for v0.3 architecture views (`get_architecture_view`)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any

from blastradius.server import (
    _graph_cache,
    get_architecture_view as mcp_get_architecture_view,
    mcp,
    run_get_architecture_view,
)

MINI_REPO = Path(__file__).parent / "fixtures" / "mini_repo"
MINI_TS_REPO = Path(__file__).parent / "fixtures" / "mini_ts_repo"


def test_summary_view_python_mini_repo() -> None:
    res = run_get_architecture_view(view="summary", repo_path=str(MINI_REPO))
    assert "error" not in res
    assert res["view"] == "summary"
    assert res["scope"] == "repo"
    assert isinstance(res["truncated"], bool)
    counts = res["counts"]
    assert counts["core_modules"] > 0
    assert counts["entry_points"] > 0
    assert counts["shared_utilities"] > 0
    assert counts["layers"] > 0


def test_summary_view_ts_mini_repo() -> None:
    res = run_get_architecture_view(view="summary", repo_path=str(MINI_TS_REPO))
    assert "error" not in res
    assert res["view"] == "summary"
    assert res["counts"]["core_modules"] > 0


def test_entry_points_and_shared_utilities() -> None:
    entries = run_get_architecture_view(view="entry_points", repo_path=str(MINI_REPO))
    assert "error" not in entries
    assert entries["view"] == "entry_points"
    assert all(not item["file"].startswith("tests/") for item in entries["items"])

    shared = run_get_architecture_view(view="shared_utilities", repo_path=str(MINI_REPO))
    assert "error" not in shared
    assert shared["view"] == "shared_utilities"
    counts = [item["caller_count"] for item in shared["items"]]
    assert counts == sorted(counts, reverse=True)


def test_entry_decorator_precision_and_self_recursion(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='dec'\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "def widget(fn):\n"
        "    return fn\n\n"
        "def app_get(path):\n"
        "    return lambda fn: fn\n\n"
        "@widget\n"
        "def helper(n: int) -> int:\n"
        "    if n <= 0:\n"
        "        return 0\n"
        "    return helper(n - 1)\n\n"
        "@app_get('/ping')\n"
        "def ping_route():\n"
        "    return helper(1)\n",
        encoding="utf-8",
    )
    # Give @app.get syntax explicitly on another function
    (tmp_path / "web.py").write_text(
        "class Router:\n"
        "    def get(self, p): return lambda f: f\n"
        "router = Router()\n\n"
        "@router.get('/users')\n"
        "def list_users():\n"
        "    return 1\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    entries = run_get_architecture_view(view="entry_points", repo_path=str(tmp_path))
    by_name = {item["name"]: item for item in entries["items"]}

    # @widget must NOT be treated as a route decorator; helper has external caller ping_route
    assert "app.helper" not in by_name
    # @router.get IS an entry decorator
    assert "decorator" in by_name["web.list_users"]["reason"]

    # Recursive self-call in helper must not inflate shared_utilities (only 1 external caller)
    shared = run_get_architecture_view(view="shared_utilities", repo_path=str(tmp_path))
    shared_by_name = {item["name"]: item for item in shared["items"]}
    assert shared_by_name["app.helper"]["caller_count"] == 1


def test_core_modules_and_critical_paths() -> None:
    core = run_get_architecture_view(view="core_modules", repo_path=str(MINI_REPO))
    assert "error" not in core
    inbound = [item["inbound_modules"] for item in core["items"]]
    assert inbound == sorted(inbound, reverse=True)

    paths = run_get_architecture_view(view="critical_paths", repo_path=str(MINI_REPO))
    assert "error" not in paths
    assert paths["view"] == "critical_paths"
    for item in paths["items"]:
        assert item["hops"] == len(item["path"]) - 1
        assert item["hops"] >= 1


def test_circular_dependencies_boundaries_and_layer_violations(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='arch'\n", encoding="utf-8")
    (tmp_path / "api").mkdir()
    (tmp_path / "db").mkdir()
    (tmp_path / "cycle").mkdir()

    (tmp_path / "api" / "handler.py").write_text(
        "from db.repo import fetch_user\n\ndef handle():\n    return fetch_user()\n",
        encoding="utf-8",
    )
    (tmp_path / "db" / "repo.py").write_text(
        "from api.handler import handle\n\ndef fetch_user():\n    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "cycle" / "a.py").write_text(
        "from cycle.b import fb\n\ndef fa():\n    return fb()\n",
        encoding="utf-8",
    )
    (tmp_path / "cycle" / "b.py").write_text(
        "from cycle.a import fa\n\ndef fb():\n    return fa()\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    cycles = run_get_architecture_view(view="circular_dependencies", repo_path=str(tmp_path))
    assert "error" not in cycles
    assert cycles["total"] >= 2
    cycle_files = [item["files"] for item in cycles["items"]]
    assert ["cycle/a.py", "cycle/b.py"] in cycle_files

    boundaries = run_get_architecture_view(view="module_boundaries", repo_path=str(tmp_path))
    assert "error" not in boundaries
    pairs = {(b["source_boundary"], b["target_boundary"]) for b in boundaries["items"]}
    assert ("api", "db") in pairs
    assert ("db", "api") in pairs

    layers = run_get_architecture_view(
        view="layers",
        repo_path=str(tmp_path),
        layer_rules={"order": ["api", "db"]},
    )
    assert "error" not in layers
    assert layers["configured"] is True
    assert layers["total_violations"] == 1
    assert layers["violations"][0]["from"] == "db/repo.py"
    assert layers["violations"][0]["to"] == "api/handler.py"

    scoped = run_get_architecture_view(
        view="core_modules",
        scope="cycle",
        repo_path=str(tmp_path),
    )
    assert scoped["scope"] == "cycle"
    assert all(item["file"].startswith("cycle/") for item in scoped["items"])


def _run_coro_sync(coro: Any) -> Any:
    """Drive a non-blocking coroutine to completion without spawning an OS socket loop."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Expected coroutine to complete without yielding")


def test_truncation_errors_mcp_registration_and_deterministic_json() -> None:
    truncated = run_get_architecture_view(
        view="core_modules",
        repo_path=str(MINI_REPO),
        cap=2,
    )
    assert truncated["truncated"] is True
    assert len(truncated["items"]) == 2
    assert truncated["total"] > 2

    invalid = run_get_architecture_view(view="unknown_view", repo_path=str(MINI_REPO))
    assert "error" in invalid
    assert invalid["truncated"] is False
    assert invalid["items"] == []

    bad_scope = run_get_architecture_view(
        view="summary",
        scope="../outside",
        repo_path=str(MINI_REPO),
    )
    assert "error" in bad_scope
    assert bad_scope["truncated"] is False

    bad_cap = run_get_architecture_view(view="summary", repo_path=str(MINI_REPO), cap=0)
    assert "error" in bad_cap
    assert bad_cap["truncated"] is False

    first = json.dumps(run_get_architecture_view(view="summary", repo_path=str(MINI_REPO)))
    second = json.dumps(run_get_architecture_view(view="summary", repo_path=str(MINI_REPO)))
    assert first == second

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mcp_res = _run_coro_sync(
            mcp_get_architecture_view(view="summary", repo_path=str(MINI_REPO))
        )
    assert buf.getvalue() == ""
    assert mcp_res["view"] == "summary"
    assert "get_architecture_view" in {t.name for t in mcp._tool_manager.list_tools()}
