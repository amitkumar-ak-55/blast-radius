"""Tests for v0.4 hidden contracts and explainable risk scoring."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any

from blastradius.cache import _CACHE_VERSION, load_cache
from blastradius.server import (
    _graph_cache,
    get_blast_radius as mcp_get_blast_radius,
    mcp,
    run_assess_change_risk,
    run_get_blast_radius,
    run_get_hidden_contracts,
)


def _run_coro_sync(coro: Any) -> Any:
    """Drive a non-blocking coroutine to completion without spawning an OS socket loop."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Expected coroutine to complete without yielding")


def test_python_hidden_contracts_and_cache_roundtrip(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='contracts'\n", encoding="utf-8")
    (tmp_path / "auth.py").write_text(
        "import os\n\n"
        "TOKEN_CACHE = {}\n\n"
        "def issue_token(user_id: str) -> str:\n"
        "    secret = os.environ['JWT_SECRET']\n"
        "    TOKEN_CACHE[user_id] = secret\n"
        "    return secret\n",
        encoding="utf-8",
    )
    (tmp_path / "worker.py").write_text(
        "import os\n\n"
        "def verify_worker() -> str:\n"
        "    return os.getenv('JWT_SECRET', '')\n",
        encoding="utf-8",
    )
    (tmp_path / "api.py").write_text(
        "class App:\n"
        "    def get(self, p): return lambda f: f\n"
        "app = App()\n\n"
        "@app.get('/api/items')\n"
        "def list_items():\n"
        "    return []\n",
        encoding="utf-8",
    )
    (tmp_path / "client.py").write_text(
        "import requests\n\n"
        "def fetch_items():\n"
        "    return requests.get('/api/items')\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    first = run_get_hidden_contracts(repo_path=str(tmp_path))
    assert "error" not in first
    assert first["truncated"] is False
    kinds = {(c["kind"], c["name"]) for c in first["contracts"]}
    assert ("shared_env", "JWT_SECRET") in kinds
    assert ("shared_state", "auth.TOKEN_CACHE") in kinds
    assert ("api_contract", "GET /api/items") in kinds

    from blastradius.cache_codec import CACHE_MAGIC, decode_binary_payload

    raw_bytes = (tmp_path / ".blastradius" / "cache.bin").read_bytes()
    cache_raw = decode_binary_payload(raw_bytes, CACHE_MAGIC, _CACHE_VERSION)
    assert cache_raw is not None
    assert _CACHE_VERSION == 12
    assert len(load_cache(tmp_path)) >= 4

    _graph_cache.clear()
    second = run_get_hidden_contracts(repo_path=str(tmp_path))
    assert json.dumps(first) == json.dumps(second)


def test_ts_hidden_contracts_env_state_and_endpoints(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='ts_contracts'\n", encoding="utf-8")
    (tmp_path / "server.ts").write_text(
        "const store = new Map<string, string>();\n"
        "const router = { post: (_p: string, _fn: unknown) => {} };\n"
        "export function saveOrder(id: string) {\n"
        "  const key = process.env.API_KEY;\n"
        "  store.set(id, key || '');\n"
        "}\n"
        "router.post('/api/orders', saveOrder);\n",
        encoding="utf-8",
    )
    (tmp_path / "client.ts").write_text(
        "export async function submitOrder() {\n"
        "  const key = import.meta.env.API_KEY;\n"
        "  return fetch('/api/orders?dry=1', { headers: { Authorization: key } });\n"
        "}\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    res = run_get_hidden_contracts(repo_path=str(tmp_path))
    assert "error" not in res
    kinds = {(c["kind"], c["name"]) for c in res["contracts"]}
    assert ("shared_env", "API_KEY") in kinds
    assert ("shared_state", "server.store") in kinds
    assert ("api_contract", "POST /api/orders") in kinds


def test_assess_change_risk_invariants_and_cap_independence(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='risk'\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "tests").mkdir()

    (tmp_path / "pkg" / "core.py").write_text(
        "import os\n"
        "GLOBAL_STATE = {}\n\n"
        "class App:\n"
        "    def post(self, p): return lambda f: f\n"
        "app = App()\n\n"
        "@app.post('/api/pay')\n"
        "def charge(x: int) -> int:\n"
        "    secret = os.environ['PAY_KEY']\n"
        "    GLOBAL_STATE['last'] = x\n"
        "    return len(secret) + x\n\n"
        "def leaf_helper(n: int) -> int:\n"
        "    return n + 1\n",
        encoding="utf-8",
    )
    (tmp_path / "caller1.py").write_text(
        "import os\n"
        "from pkg.core import charge\n\n"
        "def run_a():\n"
        "    _ = os.getenv('PAY_KEY')\n"
        "    return charge(1)\n",
        encoding="utf-8",
    )
    (tmp_path / "caller2.py").write_text(
        "from pkg.core import charge\n\n"
        "def run_b():\n"
        "    return charge(2)\n",
        encoding="utf-8",
    )
    (tmp_path / "dynamic_caller.py").write_text(
        "def run_c(obj):\n"
        "    return obj.charge(3)\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_leaf.py").write_text(
        "from pkg.core import leaf_helper\n\n"
        "def test_leaf_a():\n"
        "    assert leaf_helper(1) == 2\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_leaf_more.py").write_text(
        "from pkg.core import leaf_helper\n\n"
        "def test_leaf_b():\n"
        "    assert leaf_helper(2) == 3\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    risky_full = run_assess_change_risk("pkg/core.py", 9, repo_path=str(tmp_path), cap=50)
    risky_capped = run_assess_change_risk("pkg/core.py", 9, repo_path=str(tmp_path), cap=1)
    leaf = run_assess_change_risk("pkg/core.py", 15, repo_path=str(tmp_path), cap=50)

    assert "error" not in risky_full
    assert risky_full["risk_score"] >= 50
    assert risky_full["risk_level"] in ("high", "critical")
    assert leaf["risk_score"] < 25
    assert leaf["risk_level"] == "low"

    # Cap must not change score or factors
    assert risky_capped["truncated"] is True
    assert risky_capped["risk_score"] == risky_full["risk_score"]
    assert risky_capped["factors"] == risky_full["factors"]

    # Factors sum matches score and respects bounds
    factor_sum = sum(f["points"] for f in risky_full["factors"])
    assert min(100, factor_sum) == risky_full["risk_score"]
    for f in risky_full["factors"]:
        assert 0 <= f["points"] <= f["max_points"]

    # Low-confidence candidate is preserved, never dropped
    assert any(a["confidence"] == "name-match-only" for a in risky_full["affected"])


def test_crlf_bom_containment_and_mcp_wiring(tmp_path: Path) -> None:
    lf_repo = tmp_path / "lf_repo"
    crlf_repo = tmp_path / "crlf_repo"
    for r, nl in ((lf_repo, "\n"), (crlf_repo, "\r\n")):
        r.mkdir()
        (r / "pyproject.toml").write_text("[project]\nname='parity'\n", encoding="utf-8")
        content_a = (
            "import os\n\n"
            "def read_a():\n"
            "    return os.getenv('SHARED_KEY')\n"
        ).replace("\n", nl)
        content_b = (
            "import os\n\n"
            "def read_b():\n"
            "    return os.getenv('SHARED_KEY')\n"
        ).replace("\n", nl)
        if r == crlf_repo:
            (r / "a.py").write_bytes(b"\xef\xbb\xbf" + content_a.encode("utf-8"))
            (r / "b.py").write_bytes(b"\xef\xbb\xbf" + content_b.encode("utf-8"))
        else:
            (r / "a.py").write_bytes(content_a.encode("utf-8"))
            (r / "b.py").write_bytes(content_b.encode("utf-8"))

    _graph_cache.clear()
    lf_contracts = json.dumps(run_get_hidden_contracts(repo_path=str(lf_repo)))
    _graph_cache.clear()
    crlf_contracts = json.dumps(run_get_hidden_contracts(repo_path=str(crlf_repo)))
    assert lf_contracts == crlf_contracts

    bad_path = run_assess_change_risk("../escape.py", 1, repo_path=str(lf_repo))
    assert "error" in bad_path and bad_path["truncated"] is False
    bad_scope = run_get_hidden_contracts(scope="../escape", repo_path=str(lf_repo))
    assert "error" in bad_scope and bad_scope["truncated"] is False

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mcp_b = _run_coro_sync(mcp_get_blast_radius("a.py", 3, repo_path=str(lf_repo)))
    assert buf.getvalue() == ""
    assert mcp_b["total_contracts"] == 1
    assert "risk_score" in mcp_b
    assert "contracts" in mcp_b

    sync_b = run_get_blast_radius("a.py", 3, repo_path=str(lf_repo))
    assert sync_b["total_contracts"] == 1

    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert "get_blast_radius" in tool_names
