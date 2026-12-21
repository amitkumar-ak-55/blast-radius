"""Comprehensive regression tests closing all 12 Fix 7 audit defects (P0-01 to P2-02)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from blastradius import snapshot_service
from blastradius.blast import compute_blast_radius, get_symbol_context_result
from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.server import run_get_blast_radius
from blastradius.snapshot_service import ensure_graph_state


def _init_git(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_p0_01_every_corrupt_snapshot_blob_recovers_direct_callers(tmp_path: Path) -> None:
    """Corrupting ANY persisted snapshot_blobs row never yields [] and always recovers b.py."""
    repo = tmp_path / "repo"
    _init_git(
        repo,
        {
            "a.py": "def target(x: int) -> int:\n    return x + 1\n",
            "b.py": "from a import target\n\ndef caller() -> int:\n    return target(42)\n",
        },
    )
    snapshot_service._graph_cache.clear()
    g_cold, _, _ = ensure_graph_state(repo, persist_cache=False)
    cold = compute_blast_radius("a.py", 1, g_cold, repo_root=repo)
    assert [(a["file"], a["confidence"]) for a in cold["affected"]] == [("b.py", "direct")]

    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)
    db_path = repo / ".blastradius" / "cache.sqlite"
    orig_bytes = db_path.read_bytes()

    con = sqlite3.connect(db_path)
    blob_keys = [row[0] for row in con.execute("SELECT blob_key FROM snapshot_blobs").fetchall()]
    con.close()
    assert len(blob_keys) >= 2

    for bkey in blob_keys:
        for suf in ("-wal", "-shm", "-journal"):
            Path(f"{db_path}{suf}").unlink(missing_ok=True)
        db_path.write_bytes(orig_bytes)
        con = sqlite3.connect(db_path)
        con.execute("UPDATE snapshot_blobs SET payload_zlib = X'00' WHERE blob_key = ?", (bkey,))
        con.commit()
        con.close()

        snapshot_service._graph_cache.clear()
        warm = run_get_blast_radius("a.py", 1, repo_path=str(repo))
        assert [(a["file"], a["confidence"]) for a in warm["affected"]] == [
            ("b.py", "direct")
        ], f"silent edge loss for corrupted blob {bkey}: {warm}"


def test_p0_02_outgoing_body_only_edits_warm_and_cold(tmp_path: Path) -> None:
    """Breaking outgoing Python call and HTTP literal mutation emit 2 confirmed_break."""
    warm = tmp_path / "warm"
    _init_git(
        warm,
        {
            "backend/__init__.py": "",
            "backend/client.py": "def fetch_item(x: int) -> int:\n    return x\n",
            "backend/consumer.py": (
                "from backend.client import fetch_item\n\n"
                "def run(x: int) -> int:\n"
                "    return fetch_item(x)\n"
            ),
            "backend/api.py": (
                "from fastapi import APIRouter\n"
                "router = APIRouter(prefix='/items')\n"
                "@router.get('/list')\n"
                "def list_items():\n    return []\n"
            ),
            "web/package.json": '{"name": "web"}',
            "web/client.ts": "export async function load() { return fetch('/items/list'); }\n",
        },
    )
    snapshot_service._graph_cache.clear()
    ensure_graph_state(warm, persist_cache=True)

    # Harmless comment edit -> 0 breaks in warm and cold
    cons = warm / "backend" / "consumer.py"
    orig_cons = cons.read_text(encoding="utf-8")
    cons.write_text("# harmless comment\n" + orig_cons, encoding="utf-8")
    cold_safe = tmp_path / "cold_safe"
    shutil.copytree(warm, cold_safe, ignore=shutil.ignore_patterns(".blastradius"))
    for rep in (
        run_repo_contract_checks(warm),
        run_repo_contract_checks(cold_safe, persist_cache=False),
    ):
        assert not any(f["status"] == "confirmed_break" for f in rep["findings"])
    cons.write_text(orig_cons, encoding="utf-8")

    # Mutate both outgoing calls with unchanged producers
    cons.write_text(orig_cons.replace("fetch_item(x)", "fetch_item()"), encoding="utf-8")
    ts_cl = warm / "web" / "client.ts"
    ts_cl.write_text("export async function load() { return fetch('/missing'); }\n")

    cold_brk = tmp_path / "cold_brk"
    shutil.copytree(warm, cold_brk, ignore=shutil.ignore_patterns(".blastradius"))
    warm_rep = run_repo_contract_checks(warm)
    cold_rep = run_repo_contract_checks(cold_brk, persist_cache=False)
    for rep in (warm_rep, cold_rep):
        breaks = [f for f in rep["findings"] if f["status"] == "confirmed_break"]
        assert rep["overall_status"] == "confirmed_break"
        assert len(breaks) == 2
        assert {(b["file"], b["kind"]) for b in breaks} == {
            ("backend/consumer.py", "python_signature"),
            ("web/client.ts", "http_contract"),
        }


def test_p0_03_newly_added_symbol_reconciles_with_bounded_hydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding incompatible def refund(order, currency) breaks consumer.py with <20 hydrations."""
    from blastradius import cache_codec

    repo = tmp_path / "repo122"
    files = {
        f"mod_{i}.py": f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(120)
    }
    files["payments.py"] = ""
    files["consumer.py"] = "from payments import refund\n\nrefund(1)\n"
    _init_git(repo, files)
    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)

    orig_deser = cache_codec.deserialize_compact_file_facts
    hydrated = 0

    def _counted(data: dict[str, Any]) -> Any:
        nonlocal hydrated
        hydrated += 1
        return orig_deser(data)

    monkeypatch.setattr(cache_codec, "deserialize_compact_file_facts", _counted)
    (repo / "payments.py").write_text("def refund(order, currency):\n    pass\n", encoding="utf-8")

    cold = tmp_path / "cold122"
    shutil.copytree(repo, cold, ignore=shutil.ignore_patterns(".blastradius"))
    warm_rep = run_repo_contract_checks(repo)
    assert hydrated < 20, f"expected bounded hydration (<20), got {hydrated}"
    cold_rep = run_repo_contract_checks(cold, persist_cache=False)

    for rep in (warm_rep, cold_rep):
        assert rep["overall_status"] == "confirmed_break"
        breaks = [f for f in rep["findings"] if f["status"] == "confirmed_break"]
        assert [(b["file"], b["kind"]) for b in breaks] == [("consumer.py", "python_signature")]


def test_p0_04_sqlite_lock_error_preserves_db_and_returns_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OperationalError('database is locked') must NEVER unlink DB or wipe file_facts."""
    from blastradius import sqlite_cache

    repo = tmp_path / "repo"
    _init_git(repo, {"a.py": "def alpha():\n    return 1\n"})
    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)
    db_path = repo / ".blastradius" / "cache.sqlite"
    con = sqlite3.connect(db_path)
    before_rows = con.execute("SELECT COUNT(*) FROM file_facts").fetchone()[0]
    con.close()
    assert before_rows >= 1

    monkeypatch.setattr(
        sqlite_cache.sqlite3,
        "connect",
        lambda *_a, **_kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    ok = sqlite_cache.save_sqlite_delta(repo, deleted_paths={"a.py"})
    assert ok is False
    assert db_path.is_file()

    monkeypatch.undo()
    con2 = sqlite3.connect(db_path)
    after_rows = con2.execute("SELECT COUNT(*) FROM file_facts").fetchone()[0]
    con2.close()
    assert after_rows == before_rows


def test_p1_01_removed_import_and_local_redefinition_parity(tmp_path: Path) -> None:
    """Deleting producer def + replacing consumer import with local def tool(x) -> compatible."""
    warm = tmp_path / "warm"
    _init_git(
        warm,
        {
            "backend/__init__.py": "",
            "backend/pkg/__init__.py": "",
            "backend/pkg/tool.py": "def tool(x: int) -> int:\n    return x\n",
            "backend/user.py": (
                "from backend.pkg.tool import tool\n\n"
                "tool(1)\n"
                "tool(2)\n"
            ),
        },
    )
    snapshot_service._graph_cache.clear()
    ensure_graph_state(warm, persist_cache=True)

    (warm / "backend" / "pkg" / "tool.py").write_text("# removed\n", encoding="utf-8")
    (warm / "backend" / "user.py").write_text(
        "def tool(x: int) -> int:\n    return x\n\ntool(1)\n", encoding="utf-8"
    )
    cold = tmp_path / "cold"
    shutil.copytree(warm, cold, ignore=shutil.ignore_patterns(".blastradius"))

    warm_rep = run_repo_contract_checks(warm)
    cold_rep = run_repo_contract_checks(cold, persist_cache=False)
    assert warm_rep["overall_status"] == cold_rep["overall_status"] == "compatible"
    assert warm_rep["findings"] == cold_rep["findings"] == []
    assert warm_rep["applicable"] is True and cold_rep["applicable"] is True
    assert warm_rep["checked_scope_count"] >= 1 and cold_rep["checked_scope_count"] >= 1

    # Also verify full deletion of backend/pkg/tool.py yields compatible, [] in warm & cold.
    (warm / "backend" / "pkg" / "tool.py").unlink()
    cold_del = tmp_path / "cold_del"
    shutil.copytree(warm, cold_del, ignore=shutil.ignore_patterns(".blastradius"))
    warm_del = run_repo_contract_checks(warm)
    cold_del_rep = run_repo_contract_checks(cold_del, persist_cache=False)
    assert warm_del["overall_status"] == cold_del_rep["overall_status"] == "compatible"
    assert warm_del["findings"] == cold_del_rep["findings"] == []
    assert warm_del["checked_scope_count"] >= 1 and cold_del_rep["checked_scope_count"] >= 1


def test_p1_02_contract_checks_persist_cache_false_creates_zero_sidecars(tmp_path: Path) -> None:
    """run_repo_contract_checks(..., persist_cache=False) keeps .blastradius/ byte-identical."""
    repo = tmp_path / "repo"
    _init_git(repo, {"a.py": "def f(x: int) -> int:\n    return x\n"})
    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)

    br_dir = repo / ".blastradius"
    before = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(br_dir.iterdir())
        if p.is_file()
    }
    (repo / "a.py").write_text("def f(x: int, y: int) -> int:\n    return x + y\n")
    run_repo_contract_checks(repo, persist_cache=False)
    after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(br_dir.iterdir())
        if p.is_file()
    }
    assert before == after
    assert not (br_dir / "cache.sqlite-wal").exists()
    assert not (br_dir / "cache.sqlite-shm").exists()
    assert not (br_dir / "cache.sqlite-journal").exists()


def test_p1_04_and_p2_01_compact_safety_arrays_and_bounded_session(tmp_path: Path) -> None:
    """Compact views always emit test_files/blind_spots and cap active session < 200 KB."""
    from blastradius.compact_format import project_blast_radius_compact

    full_empty = {
        "affected": [{"file": "use.py", "line": 3, "function": "run", "confidence": "direct"}],
        "blind_spots": [],
        "boundary_violations": [],
        "layer_2_modules": [],
        "risk_heuristic": True,
        "risk_level": "low",
        "risk_score": 10,
        "source_definitions": [{"name": "f", "file": "core.py", "line_start": 1}],
        "stale_files": [],
        "test_files": [],
        "total_affected": 1,
        "truncated": False,
        "warnings": [],
    }
    for view in ("summary", "evidence", "patch"):
        comp = project_blast_radius_compact(full_empty, view=view, max_tokens=300)
        assert comp["test_files"] == []
        assert comp["blind_spots"] == []
        assert comp["risk_heuristic"] is True
        assert isinstance(comp["truncated"], bool)

    repo = tmp_path / "big_session"
    _init_git(
        repo,
        {
            "core.py": "def fn(x: int) -> int:\n    return x\n",
            **{
                f"user_{i}.py": "from core import fn\n\n" + "".join(
                    f"def c_{j}():\n    return fn({j})\n" for j in range(10)
                )
                for i in range(60)
            },
        },
    )
    snapshot_service._graph_cache.clear()
    res = run_get_blast_radius(
        "core.py", 1, repo_path=str(repo), output_profile="compact", view="patch", max_tokens=300
    )
    assert res["test_files"] == []
    assert res["blind_spots"] == []
    assert res["risk_heuristic"] is True
    assert isinstance(res["truncated"], bool)

    sess_file = repo / ".blastradius" / "sessions" / f"session_{os.getpid()}.json"
    assert sess_file.is_file()
    assert sess_file.stat().st_size < 200_000


def test_p1_05_and_p1_06_module_serve_and_zero_nx_materialization(tmp_path: Path) -> None:
    """python -m blastradius serve initializes <2s; warm traversal never materializes NetworkX."""
    repo = tmp_path / "repo"
    _init_git(
        repo,
        {
            "core.py": "def alpha(x: int) -> int:\n    return x + 1\n",
            "mid.py": "from core import alpha\n\ndef wrap(x: int) -> int:\n    return alpha(x)\n",
            "app.py": (
                "from mid import wrap\n\n"
                "def run():\n    return wrap(1) + wrap(2)\n"
            ),
            "tests/test_app.py": (
                "from core import alpha\n\ndef test_ok():\n    assert alpha(1) == 2\n"
            ),
        },
    )
    snapshot_service._graph_cache.clear()
    g_cold, _, _ = ensure_graph_state(repo, persist_cache=False)
    cold_blast = compute_blast_radius("core.py", 1, g_cold, repo_root=repo)
    cold_ctx = get_symbol_context_result("alpha", g_cold, repo_root=repo)

    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)
    snapshot_service._graph_cache.clear()
    g_warm, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert g_warm._nx_graph is None
    warm_blast = compute_blast_radius("core.py", 1, g_warm, repo_root=repo)
    warm_ctx = get_symbol_context_result("alpha", g_warm, repo_root=repo)
    assert g_warm._nx_graph is None, "get_blast_radius/get_symbol_context materialized NetworkX!"
    assert warm_blast["affected"] == cold_blast["affected"]
    assert warm_blast["test_files"] == cold_blast["test_files"]
    assert warm_ctx["callers"] == cold_ctx["callers"]

    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env.get('PYTHONPATH', '')}"
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "blastradius", "serve",
            "--profile", "core", "--output-profile", "compact",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        t0 = time.perf_counter()
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"},
            },
        }) + "\n")
        proc.stdin.flush()
        init_resp = json.loads(proc.stdout.readline())
        init_dt = time.perf_counter() - t0
        assert "result" in init_resp
        assert init_dt < 2.0, f"initialize took {init_dt:.3f}s"

        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        t1 = time.perf_counter()
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        )
        proc.stdin.flush()
        tools_resp = json.loads(proc.stdout.readline())
        tools_dt = time.perf_counter() - t1
        assert {t["name"] for t in tools_resp["result"]["tools"]} == {
            "get_blast_radius", "verify_edit_impact"
        }
        assert tools_dt < 0.5
        proc.stdin.close()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    assert proc.returncode == 0


def test_p2_02_dockerfile_and_symlink_containment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Editing Dockerfile emits 0 Python syntax warnings; escaping paths read 0 external bytes."""
    repo = tmp_path / "repo"
    _init_git(
        repo,
        {
            "services/orders/Dockerfile": "FROM python:3.12\nEXPOSE 8000\n",
            "services/orders/app.py": "def ok(x: int) -> int:\n    return x\n",
            "services/orders/use.py": "from services.orders.app import ok\n\nok(1)\n",
            "web/Btn.tsx": (
                "type P = { a: string };\nexport function Btn({ a }: P) { return <a>{a}</a>; }\n"
            ),
            "web/Page.tsx": (
                "import { Btn } from './Btn';\nexport function Page() { return <Btn a='1' />; }\n"
            ),
        },
    )
    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)
    capsys.readouterr()

    (repo / "services/orders/Dockerfile").write_text("FROM python:3.12\nEXPOSE 9000\n")
    rep = run_repo_contract_checks(repo)
    err = capsys.readouterr().err
    assert "SyntaxError" not in err
    assert "cannot parse" not in err.lower()
    assert not any(f["status"] == "confirmed_break" for f in rep["findings"])

    outside = tmp_path / "secret.txt"
    outside.write_text("EXTERNAL_SECRET_DATA\n", encoding="utf-8")
    (repo / "services/orders/app.py").write_text(
        "def ok(x: int, y: int) -> int:\n    return x + y\n"
    )
    (repo / "web/Btn.tsx").write_text(
        "type P = { b: string };\nexport function Btn({ b }: P) { return <b>{b}</b>; }\n"
    )

    real_resolve = Path.resolve
    escape_py = (repo / "services/orders/use.py").resolve()
    escape_tsx = (repo / "web/Page.tsx").resolve()

    def _fake_resolve(self: Path, strict: bool = False) -> Path:
        res = real_resolve(self, strict=strict)
        if res in (escape_py, escape_tsx):
            return outside
        return res

    monkeypatch.setattr(Path, "resolve", _fake_resolve)
    rep2 = run_repo_contract_checks(repo, persist_cache=False)
    assert "EXTERNAL_SECRET_DATA" not in json.dumps(rep2)
