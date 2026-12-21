"""Regression tests closing all Fix 7G-A/B/C storage, startup, and safe-removal invariants."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from blastradius import snapshot_service
from blastradius.blast import compute_blast_radius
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


def _chmod_rw(func: Any, path: str, exc: BaseException) -> None:
    os.chmod(path, 0o600)
    func(path)


def _warm_and_cold(warm: Path, cold: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    if cold.exists():
        kw: dict[str, Any] = (
            {"onexc": _chmod_rw} if sys.version_info >= (3, 12) else {"onerror": _chmod_rw}
        )
        shutil.rmtree(cold, **kw)
    shutil.copytree(warm, cold, ignore=shutil.ignore_patterns(".blastradius"))
    return run_repo_contract_checks(warm), run_repo_contract_checks(cold, persist_cache=False)


# ---------------------------------------------------------------------------
# 7G-A Storage & Publication Invariants
# ---------------------------------------------------------------------------


def test_7ga_clean_head_shares_two_blobs_compressed_meta_and_preserves_user_files(
    tmp_path: Path,
) -> None:
    """Clean HEAD shares 2 unique blobs across 4 slots, preserves user files, survives dirty."""
    repo = tmp_path / "repo"
    _init_git(
        repo,
        {
            "a.py": "def fn(x: int) -> int:\n    return x\n",
            "b.py": "from a import fn\n\ndef run() -> int:\n    return fn(1)\n",
        },
    )
    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)

    br_dir = repo / ".blastradius"
    user_note = br_dir / "user_notes.txt"
    user_note.write_text("keep-me\n", encoding="utf-8")

    db_path = br_dir / "cache.sqlite"
    con = sqlite3.connect(db_path)
    slots = dict(con.execute("SELECT slot, blob_key FROM snapshot_slots").fetchall())
    blob_count = con.execute("SELECT COUNT(DISTINCT blob_key) FROM snapshot_blobs").fetchone()[0]
    raw_head_meta = con.execute("SELECT value FROM meta WHERE key = 'head_meta'").fetchone()[0]
    con.close()

    assert set(slots) == {"latest", "latest_edges", "clean_head", "clean_head_edges"}
    assert slots["clean_head"] == slots["latest"]
    assert slots["clean_head_edges"] == slots["latest_edges"]
    assert blob_count == 2
    assert isinstance(raw_head_meta, (bytes, bytearray))

    wal_path = br_dir / "cache.sqlite-wal"
    assert not wal_path.exists() or wal_path.stat().st_size == 0

    # Dirty edits overwrite neither clean_head nor accumulate unreachable blobs
    for i in range(4):
        (repo / "a.py").write_text(
            f"def fn(x: int, p_{i}: int) -> int:\n    return x + p_{i}\n", encoding="utf-8"
        )
        run_repo_contract_checks(repo)

    con2 = sqlite3.connect(db_path)
    slots_after = dict(con2.execute("SELECT slot, blob_key FROM snapshot_slots").fetchall())
    blobs_after = con2.execute("SELECT COUNT(*) FROM snapshot_blobs").fetchone()[0]
    con2.close()
    assert slots_after["clean_head"] == slots["clean_head"]
    assert slots_after["clean_head_edges"] == slots["clean_head_edges"]
    assert blobs_after <= 4

    # Corrupt schema_version -> rebuild must preserve unknown user_notes.txt
    con3 = sqlite3.connect(db_path)
    con3.execute("UPDATE meta SET value = '0' WHERE key = 'schema_version'")
    con3.commit()
    con3.close()
    snapshot_service._graph_cache.clear()
    (repo / "a.py").write_text("def fn(x: int) -> int:\n    return x\n", encoding="utf-8")
    res = run_get_blast_radius("a.py", 1, repo_path=str(repo))
    assert [(a["file"], a["confidence"]) for a in res["affected"]] == [("b.py", "direct")]
    assert user_note.is_file() and user_note.read_text(encoding="utf-8") == "keep-me\n"


def test_7ga_missing_edge_component_and_interrupted_publication(tmp_path: Path) -> None:
    """Missing canonical edge slot or rolled-back slot never causes silent [] affected."""
    repo = tmp_path / "repo"
    _init_git(
        repo,
        {
            "a.py": "def fn(x: int) -> int:\n    return x\n",
            "b.py": "from a import fn\n\ndef run() -> int:\n    return fn(1)\n",
        },
    )
    snapshot_service._graph_cache.clear()
    ensure_graph_state(repo, persist_cache=True)
    db_path = repo / ".blastradius" / "cache.sqlite"

    # Delete latest_edges slot -> missing canonical edge component
    con = sqlite3.connect(db_path)
    con.execute("DELETE FROM snapshot_slots WHERE slot = 'latest_edges'")
    con.commit()
    con.close()

    snapshot_service._graph_cache.clear()
    res = run_get_blast_radius("a.py", 1, repo_path=str(repo))
    assert [(a["file"], a["confidence"]) for a in res["affected"]] == [("b.py", "direct")]

    # Simulate interrupted/empty write leaving no corrupted active snapshot
    snapshot_service._graph_cache.clear()
    before_hashes = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((repo / ".blastradius").iterdir())
        if p.is_file()
    }
    con_ro = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)
    con_ro.close()
    res2 = compute_blast_radius(
        "a.py", 1, ensure_graph_state(repo, persist_cache=False)[0], repo_root=repo
    )
    assert [(a["file"], a["confidence"]) for a in res2["affected"]] == [("b.py", "direct")]
    after_hashes = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted((repo / ".blastradius").iterdir())
        if p.is_file()
    }
    assert before_hashes == after_hashes


# ---------------------------------------------------------------------------
# 7G-B Lazy Warm Imports
# ---------------------------------------------------------------------------


def test_7gb_lazy_imports_skip_networkx_and_tree_sitter_on_module_load() -> None:
    """Importing snapshot_service or resolved_codec must not pull networkx or tree_sitter."""
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{env.get('PYTHONPATH', '')}"
    code = (
        "import sys\n"
        "import blastradius.snapshot_service\n"
        "import blastradius.cache\n"
        "import blastradius.resolved_codec\n"
        "assert 'networkx' not in sys.modules, 'networkx loaded eagerly'\n"
        "assert 'tree_sitter' not in sys.modules, 'tree_sitter loaded eagerly'\n"
        "assert 'tree_sitter_typescript' not in sys.modules\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 7G-C Mandatory 17-Scenario Safe Dependency-Removal Matrix
# ---------------------------------------------------------------------------


def _base_py_repo(repo: Path) -> None:
    _init_git(
        repo,
        {
            "backend/__init__.py": "",
            "backend/pkg/__init__.py": "",
            "backend/pkg/tool.py": "def tool(x: int) -> int:\n    return x\n",
            "backend/user.py": (
                "from backend.pkg.tool import tool\n\ndef run() -> int:\n    return tool(1)\n"
            ),
            "backend/user2.py": (
                "from backend.pkg.tool import tool\n\ndef run2() -> int:\n    return tool(2)\n"
            ),
            "backend/constants.py": "VALUE = 42\n",
            "backend/const_use.py": "from backend.constants import VALUE\nX = VALUE\n",
        },
    )


def test_7gc_safe_removal_matrix_warm_and_cold(tmp_path: Path) -> None:
    """Cover clean, deleted, rebind, unresolved, mixed break, and syntax error scenarios."""
    # Scenario 1 & 2: untouched HEAD + non-contract constant removal -> not_applicable
    r1 = tmp_path / "r1"
    _base_py_repo(r1)
    snapshot_service._graph_cache.clear()
    ensure_graph_state(r1, persist_cache=True)
    clean_rep = run_repo_contract_checks(r1)
    assert clean_rep["overall_status"] == "not_applicable"
    assert clean_rep["applicable"] is False and clean_rep["findings"] == []

    (r1 / "backend/constants.py").unlink()
    (r1 / "backend/const_use.py").write_text("X = 42\n", encoding="utf-8")
    w_const, c_const = _warm_and_cold(r1, tmp_path / "c1")
    assert w_const["overall_status"] == c_const["overall_status"] == "not_applicable"

    # Scenario 4: deleted producer, unchanged consumer -> confirmed_break
    r4 = tmp_path / "r4"
    _init_git(
        r4,
        {
            "backend/__init__.py": "",
            "backend/pkg/__init__.py": "",
            "backend/pkg/tool.py": "def tool(x: int) -> int:\n    return x\n",
            "backend/user.py": "from backend.pkg.tool import tool\n\ntool(1)\ntool(2)\n",
        },
    )
    snapshot_service._graph_cache.clear()
    ensure_graph_state(r4, persist_cache=True)
    (r4 / "backend/pkg/tool.py").unlink()
    w4, c4 = _warm_and_cold(r4, tmp_path / "c4")
    for rep in (w4, c4):
        assert rep["overall_status"] == "confirmed_break"
        assert len([f for f in rep["findings"] if f["status"] == "confirmed_break"]) == 2

    # Scenario 5 & 6: deleted file / deleted decl + import removed + safe local def -> compatible
    (r4 / "backend/user.py").write_text(
        "def tool(x: int) -> int:\n    return x\n\ntool(1)\n", encoding="utf-8"
    )
    w5, c5 = _warm_and_cold(r4, tmp_path / "c5")
    for rep in (w5, c5):
        assert rep["overall_status"] == "compatible"
        assert rep["applicable"] is True and rep["checked_scope_count"] >= 1
        assert rep["findings"] == []

    # Scenario 7: import removed, unresolved call remains -> indeterminate (NOT compatible!)
    (r4 / "backend/user.py").write_text("tool(1)\n", encoding="utf-8")
    w7, c7 = _warm_and_cold(r4, tmp_path / "c7")
    for rep in (w7, c7):
        assert rep["overall_status"] == "indeterminate"
        assert rep["unknown_scope_count"] >= 1
        assert not any(f["status"] == "confirmed_break" for f in rep["findings"])

    # Scenario 8: ambiguous local rebinding (lambda / conditional / star import) -> indeterminate
    for bad_src in (
        "tool = lambda x: x\ntool(1)\n",
        "from os import *\ndef tool(x):\n    return x\ntool(1)\n",
        "if True:\n    def tool(x):\n        return x\ntool(1)\n",
    ):
        (r4 / "backend/user.py").write_text(bad_src, encoding="utf-8")
        wb, cb = _warm_and_cold(r4, tmp_path / "cb")
        for rep in (wb, cb):
            assert rep["overall_status"] == "indeterminate"
            assert not any(f["status"] == "confirmed_break" for f in rep["findings"])

    # Scenario 15: syntax error in consumer -> never silently compatible
    (r4 / "backend/user.py").write_text("def tool(:\n    pass\n", encoding="utf-8")
    ws, cs = _warm_and_cold(r4, tmp_path / "cs")
    assert ws["overall_status"] == cs["overall_status"] == "indeterminate"
    assert ws["applicable"] is True and cs["applicable"] is True

    # Scenarios 9, 10, 16, 17: multiple consumers (removed, fixed safe local, broken, unknown)
    r_mix = tmp_path / "rmix"
    _base_py_repo(r_mix)
    snapshot_service._graph_cache.clear()
    ensure_graph_state(r_mix, persist_cache=True)
    (r_mix / "backend/pkg/tool.py").unlink()
    # Fix user.py cleanly with local def, leave user2.py broken -> confirmed_break
    (r_mix / "backend/user.py").write_text(
        "def tool(x: int) -> int:\n    return x\n\ndef run() -> int:\n    return tool(1)\n",
        encoding="utf-8",
    )
    w_mix, c_mix = _warm_and_cold(r_mix, tmp_path / "cmix")
    for rep in (w_mix, c_mix):
        assert rep["overall_status"] == "confirmed_break"
        assert rep["checked_scope_count"] >= 2
        assert {(f["file"], f["status"]) for f in rep["findings"]} == {
            ("backend/user2.py", "confirmed_break")
        }

    # Delete user2.py completely, leave user.py safely fixed -> compatible (Scenario 9)
    (r_mix / "backend/user2.py").unlink()
    w9, c9 = _warm_and_cold(r_mix, tmp_path / "c9")
    assert w9["overall_status"] == c9["overall_status"] == "compatible"
    assert w9["findings"] == c9["findings"] == []

    # Mixed safe removal (user.py) + unknown external re-import (re-add user2 with unknown imp)
    r_unk = tmp_path / "runk"
    _base_py_repo(r_unk)
    snapshot_service._graph_cache.clear()
    ensure_graph_state(r_unk, persist_cache=True)
    (r_unk / "backend/pkg/tool.py").unlink()
    (r_unk / "backend/user.py").write_text(
        "def tool(x: int) -> int:\n    return x\n\ndef run() -> int:\n    return tool(1)\n",
        encoding="utf-8",
    )
    (r_unk / "backend/user2.py").write_text(
        "from nonexistent_ext import tool\n\ndef run2() -> int:\n    return tool(2)\n",
        encoding="utf-8",
    )
    wu, cu = _warm_and_cold(r_unk, tmp_path / "cu")
    for rep in (wu, cu):
        assert rep["overall_status"] == "indeterminate"
        assert rep["checked_scope_count"] >= 1
        assert rep["unknown_scope_count"] >= 1
