"""Regression tests for BlastRadius v1.5.1 audit-gap fixes (Fixes 1-5)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from blastradius import __version__, snapshot_service as snapshots
from blastradius.hooks.claude_pre_edit import evaluate_hook_payload
from blastradius.plan_format import build_plan_payload
from blastradius.server import run_get_blast_radius
from blastradius.sqlite_target_index import read_target_index_row


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git_init(repo: Path) -> None:
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"],
        cwd=repo, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Tester"],
        cwd=repo, check=True, capture_output=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_fix1_plan_omits_name_match_noise_when_confirmed_exist(tmp_path: Path) -> None:
    """Confirmed sites stay lossless while name_match_only noise is summarized."""
    _write(tmp_path / "a.py", "def fn():\n    return 1\n")
    _write(tmp_path / "b.py", "from a import fn\n\ndef caller():\n    return fn()\n")
    affected = [
        {
            "file": "b.py",
            "line": 4,
            "qualified_name": "b.caller",
            "confidence": "direct",
            "snippet": "fn()",
        },
        *[
            {
                "file": f"noise_{i}.py",
                "line": i + 1,
                "qualified_name": f"noise_{i}.x",
                "confidence": "name-match-only",
                "snippet": "fn()",
            }
            for i in range(60)
        ],
    ]
    plan, truncated, omitted = build_plan_payload(
        {"truncated": True, "omitted_direct_sites": 0},
        tmp_path,
        indexed_files=62,
        max_tokens=2000,
        affected_objs=affected,
    )
    assert truncated is False
    assert omitted == 0
    assert plan["scan_summary"]["direct"] == 1
    assert plan["scan_summary"]["name_match_only"] == 60
    assert len(plan["edit_order"]) == 1
    assert plan["edit_order"][0]["files"] == [
        {
            "file": "b.py",
            "sites": [
                {
                    "line": 4,
                    "symbol": "b.caller",
                    "confidence": "direct",
                    "snippet": "3: def caller():\n4:     return fn()",
                }
            ],
        }
    ]


def test_fix1_name_match_only_does_not_propagate_transitively(tmp_path: Path) -> None:
    """Unconfirmed name-match-only edges must not fan out to depth >= 2 callers."""
    _write(
        tmp_path / "models.py",
        "class Item:\n    @classmethod\n    def from_model(cls, x):\n        return x\n",
    )
    _write(
        tmp_path / "untyped.py",
        "def helper(obj):\n    return obj.from_model(1)\n",
    )
    _write(
        tmp_path / "deep_caller.py",
        "from untyped import helper\n\ndef top():\n    return helper(None)\n",
    )
    res = run_get_blast_radius(
        symbol="Item.from_model",
        repo_path=str(tmp_path),
        view="plan",
        output_profile="compact",
        profile="core",
    )
    assert res["truncated"] is False
    assert res["plan"]["scan_summary"]["name_match_only"] <= 1


def test_fix2_pretooluse_http_route_callers_and_verb_isolation(tmp_path: Path) -> None:
    """HTTP api_contract consumers appear in target_index and respect HTTP verb boundaries."""
    _write(tmp_path / "backend" / "__init__.py", "")
    _write(
        tmp_path / "backend" / "main.py",
        "from fastapi import FastAPI\nfrom backend.api import router\n\n"
        "app = FastAPI()\napp.include_router(router)\n",
    )
    _write(
        tmp_path / "backend" / "api.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/manage/admin/discord-bot')\n\n"
        "@router.get('/config')\n"
        "def get_bot_config():\n"
        "    return {}\n\n"
        "@router.post('/config')\n"
        "def create_bot_request():\n"
        "    return {}\n",
    )
    _write(
        tmp_path / "web" / "lib.ts",
        "export async function fetchCfg() {\n"
        "  return fetch('/manage/admin/discord-bot/config');\n"
        "}\n",
    )
    _write(
        tmp_path / "web" / "post.ts",
        "export async function saveCfg() {\n"
        "  return fetch('/manage/admin/discord-bot/config', { method: 'POST' });\n"
        "}\n",
    )
    snapshots.ensure_graph_state(tmp_path, persist_cache=True)
    row = read_target_index_row(tmp_path / ".blastradius" / "cache.sqlite", "backend/api.py")
    assert row is not None
    assert "backend.api.get_bot_config" in row["callers"]

    out = evaluate_hook_payload(
        {
            "hook_event_name": "PreToolUse",
            "tool_name": "Edit",
            "tool_input": {
                "file_path": str(tmp_path / "backend" / "api.py"),
                "old_string": "@router.get('/config')",
            },
        },
        cwd=tmp_path,
    )
    assert out is not None
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert "web/lib.ts:2 [direct]" in ctx
    assert "web/post.ts" not in ctx


def test_fix3_check_json_omits_indeterminate_by_default(tmp_path: Path) -> None:
    """check --json omits indeterminate rows by default and restores with flag."""
    _write(
        tmp_path / "web" / "client.ts",
        "export function callDynamic(url: string) {\n"
        "  return fetch(url);\n"
        "}\n",
    )
    _git_init(tmp_path)
    _write(
        tmp_path / "web" / "client.ts",
        "export function callDynamic(url: string, x: number) {\n"
        "  return fetch(url);\n"
        "}\n",
    )

    p_def = subprocess.run(
        [sys.executable, "-m", "blastradius.cli", "--repo", str(tmp_path), "check", "--json"],
        capture_output=True, text=True, check=False,
    )
    d_def = json.loads(p_def.stdout)
    assert d_def["indeterminate_count"] >= 1
    assert d_def["omitted_indeterminate_count"] == d_def["indeterminate_count"]
    assert all(f["status"] != "indeterminate" for f in d_def["findings"])

    p_inc = subprocess.run(
        [
            sys.executable, "-m", "blastradius.cli", "--repo", str(tmp_path),
            "check", "--json", "--include-indeterminate",
        ],
        capture_output=True, text=True, check=False,
    )
    d_inc = json.loads(p_inc.stdout)
    assert d_inc["omitted_indeterminate_count"] == 0
    assert any(f["status"] == "indeterminate" for f in d_inc["findings"])


def test_fix4_prewarm_hydrates_snap_adjacency_and_symbol_indexes(tmp_path: Path) -> None:
    """prewarm_cached_graph leaves snap_view adjacency and symbol indexes ready."""
    _write(tmp_path / "a.py", "def target_fn():\n    return 1\n")
    _write(tmp_path / "b.py", "from a import target_fn\n\ndef run():\n    return target_fn()\n")
    snapshots.ensure_graph_state(tmp_path, persist_cache=True)
    snapshots.invalidate_cached_graph_state(tmp_path)

    assert snapshots.prewarm_cached_graph(tmp_path) is True
    entry = snapshots._graph_cache[str(tmp_path.resolve())]
    graph = entry[0]
    if getattr(graph, "_snap_view", None) is not None:
        assert graph._snap_view._in_adj is not None
        assert graph._snap_indexes_built is True


def test_fix5_serve_profile_core_and_full_report_version(tmp_path: Path) -> None:
    """Both `blastradius serve --profile core` and `blastradius serve` report __version__."""
    init_req = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    }) + "\n"

    for args in (
        [
            sys.executable, "-m", "blastradius.cli",
            "--repo", str(tmp_path), "serve", "--profile", "core",
        ],
        [sys.executable, "-m", "blastradius.cli", "--repo", str(tmp_path), "serve"],
    ):
        proc = subprocess.run(
            args, input=init_req, capture_output=True, text=True, timeout=15, check=False
        )
        lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        init_resp = next(item for item in lines if item.get("id") == 1)
        assert init_resp["result"]["serverInfo"]["version"] == __version__
