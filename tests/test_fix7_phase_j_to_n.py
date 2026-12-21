"""Regression tests for Fix 7 phases 7J through 7N."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zlib
from pathlib import Path

from blastradius.cache import load_pre_edit_snapshot, record_pre_edit_snapshot
from blastradius.indexer import parse_python_source
from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.resolved_codec import deserialize_resolved_snapshot
from blastradius.server import run_get_blast_radius
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state
from blastradius.sqlite_cache import load_sqlite_index_status, save_sqlite_delta
from blastradius.sqlite_errors import CacheCorruptionError
from blastradius.verify import verify_edit_impact_result


def _w(root: Path, rel: str, text: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_7j_lock_preserves_cache_and_corruption_recovers(tmp_path: Path) -> None:
    """7J: Live SQLite lock preserves rows; truncated payload raises CacheCorruptionError."""
    _w(tmp_path, "pyproject.toml", '[project]\nname = "jtest"\n')
    _w(tmp_path, "a.py", "def f(x):\n    return x\n")
    _w(tmp_path, "b.py", "from a import f\ndef g():\n    return f(1)\n")

    ensure_graph_state(tmp_path)
    db_path = tmp_path / ".blastradius" / "cache.sqlite"
    assert db_path.is_file()

    # Hold exclusive SQLite lock from another connection so save_sqlite_delta hits contention.
    holder = sqlite3.connect(str(db_path), timeout=0.05)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        new_facts = parse_python_source("c.py", "x = 1\n", ["x = 1"])
        ok = save_sqlite_delta(
            tmp_path,
            changed_facts={"c.py": ("deadbeef", new_facts)},
            facts_digest="newdigest",
        )
        assert ok is False
    finally:
        holder.rollback()
        holder.close()

    assert db_path.is_file()
    status, locked = load_sqlite_index_status(tmp_path)
    assert not locked and status is not None and len(status[0]) == 2

    # Truncated canonical payload must raise CacheCorruptionError, never IndexError.
    bad = zlib.compress(json.dumps({"edge_rows": [[0]]}).encode("utf-8"))
    try:
        deserialize_resolved_snapshot(bad, "f", "c")
        raise AssertionError("expected CacheCorruptionError")
    except CacheCorruptionError:
        pass

    # Corrupting persisted snapshot blob recovers cleanly on query.
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("UPDATE snapshot_blobs SET payload_zlib = ? WHERE rowid = 1", (bad,))
        conn.commit()
    invalidate_cached_graph_state(tmp_path)
    blast = run_get_blast_radius("a.py", 1, repo_path=str(tmp_path))
    assert any(c["file"] == "b.py" for c in blast.get("affected", []))


def test_7k_incremental_http_and_reexport_parity(tmp_path: Path) -> None:
    """7K: Incremental edits preserve HTTP api_contract direction & prune stale re-exports."""
    _w(tmp_path, "pyproject.toml", '[project]\nname = "ktest"\n')
    _w(
        tmp_path,
        "backend/app.py",
        "from fastapi import FastAPI\napp = FastAPI()\n@app.get('/items')\ndef items():\n"
        "    return []\n",
    )
    _w(tmp_path, "web/api.ts", "export function load() { return fetch('/items'); }\n")
    _w(tmp_path, "pkg/__init__.py", "from .core import fn\n")
    _w(tmp_path, "pkg/core.py", "def fn(x):\n    return x\n")
    _w(tmp_path, "use.py", "from pkg import fn\ndef run():\n    return fn(1)\n")

    ensure_graph_state(tmp_path)
    _w(tmp_path, "pkg/__init__.py", "# re-export removed\n")
    _w(tmp_path, "use.py", "def fn(x):\n    return x\ndef run():\n    return fn(1)\n")
    inc_graph, _, _ = ensure_graph_state(tmp_path)
    inc_edges = {
        (e.source_file, e.target_file, e.edge_type) for e in inc_graph.resolution.edges
    }

    invalidate_cached_graph_state(tmp_path)
    shutil.rmtree(tmp_path / ".blastradius", ignore_errors=True)
    cold_graph, _, _ = ensure_graph_state(tmp_path)
    cold_edges = {
        (e.source_file, e.target_file, e.edge_type) for e in cold_graph.resolution.edges
    }
    assert inc_edges == cold_edges
    assert not any(s == "use.py" and t == "pkg/core.py" for s, t, _ in inc_edges)


def test_7l_adversarial_python_removal_soundness(tmp_path: Path) -> None:
    """7L: Unsafe dynamic/binding patterns must not return compatible."""
    unsafe_cases = [
        "class C:\n    def __init__(self, x=tool(1)):\n        pass\ndef tool(x): pass\n",
        "def dec(f): return f\n@dec(tool(1))\ndef g(): pass\ndef tool(x): pass\n",
        "sorted([1], key=lambda x: tool(x))\ndef tool(x): pass\n",
        "list(map(lambda x: tool(x), [1]))\ndef tool(x): pass\n",
        "with ctx() as tool:\n    pass\ntool(1)\n",
        "def f():\n    tool(1)\n    tool = 2\nf()\n",
        "import asyncio\nasync def f():\n    await tool(1)\ndef tool(x): pass\nasyncio.run(f())\n",
        "def tool(x=missing_ref):\n    pass\ntool()\n",
    ]
    base_sources = {
        "pkg/tool.py": "def tool(x):\n    return x\n",
        "user.py": "from pkg.tool import tool\ntool(1)\n",
    }
    for idx, cons_src in enumerate(unsafe_cases):
        repo = tmp_path / f"case_{idx}"
        _w(repo, "pyproject.toml", f'[project]\nname = "l_{idx}"\n')
        _w(repo, "user.py", cons_src)
        res = run_repo_contract_checks(repo, baseline_sources=base_sources, persist_cache=False)
        assert res["overall_status"] != "compatible", f"case {idx} was falsely compatible: {res}"

    safe_repo = tmp_path / "safe"
    _w(safe_repo, "pyproject.toml", '[project]\nname = "lsafe"\n')
    _w(safe_repo, "user.py", "def tool(x):\n    return x\ntool(1)\n")
    safe_res = run_repo_contract_checks(
        safe_repo, baseline_sources=base_sources, persist_cache=False
    )
    assert safe_res["overall_status"] == "compatible"
    assert safe_res["findings"] == []


def test_7m_outgoing_python_http_and_jsx_barrels(tmp_path: Path) -> None:
    """7M: Catch aliased/dotted Python, param/method HTTP, and barrel/namespace TSX breaks."""
    _w(tmp_path, "pyproject.toml", '[project]\nname = "mtest"\n')
    _w(
        tmp_path,
        "tsconfig.json",
        '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["./*"]}}}',
    )
    _w(tmp_path, "pkg/mod.py", "def greet(name: str) -> str:\n    return name\n")
    old_py_user = (
        "from pkg.mod import greet as g\nimport pkg.mod as m\n"
        "def helper(g):\n    return g()\ndef run():\n    return g('a') + m.greet('b')\n"
    )
    new_py_user = (
        "from pkg.mod import greet as g\nimport pkg.mod as m\n"
        "def helper(g):\n    return g()\ndef run():\n    return g() + m.greet()\n"
    )
    _w(tmp_path, "user.py", new_py_user)

    _w(
        tmp_path,
        "backend/app.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.post('/items/{item_id}')\ndef update_item(item_id: str):\n    return {}\n",
    )
    old_page = (
        "export function p(id: string) { return fetch(`/items/${id}`, { method: 'POST' }); }\n"
    )
    new_page = (
        "export function p(id: string) { "
        "return fetch(`/items/${id}/v2`, { method: 'POST' }); }\n"
    )
    _w(tmp_path, "web/page.tsx", new_page)

    _w(tmp_path, "web/types.ts", "export interface BtnProps { label: string; }\n")
    _w(tmp_path, "web/barrel.ts", "export * from './types';\nexport { Button } from './Button';\n")
    _w(
        tmp_path,
        "web/Button.tsx",
        "import type { BtnProps } from './barrel';\n"
        "export function Button({ label }: BtnProps) { return <button>{label}</button>; }\n",
    )
    old_app = (
        "import * as UI from '@/web/Button';\n"
        "export function App() { return <UI.Button label='hi' />; }\n"
    )
    new_app = (
        "import * as UI from '@/web/Button';\n"
        "export function App() { return <UI.Button bad='1' />; }\n"
    )
    _w(tmp_path, "web/App.tsx", new_app)

    res = run_repo_contract_checks(
        tmp_path,
        changed_files={"user.py", "web/page.tsx", "web/App.tsx"},
        baseline_sources={
            "user.py": old_py_user,
            "web/page.tsx": old_page,
            "web/App.tsx": old_app,
        },
        persist_cache=False,
    )
    assert res["overall_status"] == "confirmed_break"
    broken_files = {f["file"] for f in res["findings"] if f["status"] == "confirmed_break"}
    assert {"user.py", "web/page.tsx", "web/App.tsx"}.issubset(broken_files)


def test_7n_301_file_prediction_recall_and_session_cap(tmp_path: Path) -> None:
    """7N: Uncapped predicted_files preserves 1.0 recall while keeping session < 200 KB."""
    facts = parse_python_source(
        "core.py", "def target(x):\n    return x\n", ["def target(x):", "    return x"]
    )
    files = [f"pkg/mod_{i:03d}.py" for i in range(301)]
    sites = [
        {
            "file": f,
            "line": 2,
            "confidence": "direct",
            "depth": 1,
            "function": "use",
            "qualified_name": f"{f}:use",
        }
        for f in files
    ]
    ok = record_pre_edit_snapshot(
        tmp_path,
        "core.py",
        "abc123",
        facts,
        modified_lines=list(range(1, 5000)),
        change_type="signature",
        mutation_kind="breaking_change",
        target_symbols=["core.target"],
        predicted_sites=sites,
        predicted_tests=[],
        breaking_files=files,
        risk_factors=[],
        predicted_files=files,
        total_predicted_sites=301,
    )
    assert ok is True
    sess_file = tmp_path / ".blastradius" / "sessions" / f"session_{os.getpid()}.json"
    assert sess_file.stat().st_size < 200_000
    snap = load_pre_edit_snapshot(tmp_path, "core.py")
    assert snap is not None and len(snap["predicted_files"]) == 301

    _w(tmp_path, "pyproject.toml", '[project]\nname = "ntest"\n')
    _w(tmp_path, "core.py", "def target(x):\n    return x\n")
    graph, _, _ = ensure_graph_state(tmp_path)
    diff_lines = "".join(
        f"diff --git a/{f} b/{f}\n--- a/{f}\n+++ b/{f}\n@@ -1,1 +1,1 @@\n-use()\n+use(1)\n"
        for f in files
    )
    res = verify_edit_impact_result(
        graph,
        tmp_path,
        filepath="core.py",
        modified_lines=1,
        diff_text=diff_lines,
        record_calibration=False,
        run_typecheck=False,
    )
    assert res["file_recall"] == 1.0
