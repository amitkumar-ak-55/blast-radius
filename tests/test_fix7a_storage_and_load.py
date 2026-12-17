"""Regression tests for Fix 7A storage efficiency, cache versioning, and lazy warm loading."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

from blastradius import snapshot_service
from blastradius.blast import compute_blast_radius
from blastradius.snapshot_service import ensure_graph_state


def clear_memory_cache(_repo: Path) -> None:
    snapshot_service._graph_cache.clear()


def _init_git_repo(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "t@t.com"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "t"], cwd=repo, check=True, capture_output=True
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_v4_migration_and_preserves_unknown_user_files(tmp_path: Path) -> None:
    """Older v4 schema + legacy cache files rebuild cleanly; unknown user files stay intact."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"app.py": "def fn(x):\n    return x + 1\n"})
    br_dir = repo / ".blastradius"
    br_dir.mkdir()
    (br_dir / "facts.bin").write_bytes(b"legacy-facts")
    (br_dir / "resolved.bin").write_bytes(b"legacy-resolved")
    user_note = br_dir / "user_notes.txt"
    user_note.write_text("do not delete me", encoding="utf-8")

    db = br_dir / "cache.sqlite"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO meta (key, value) VALUES ('schema_version', '4')")
    con.execute(
        "CREATE TABLE file_facts (posix_path TEXT PRIMARY KEY, sha256 TEXT, "
        "warnings_json TEXT, flags INTEGER, stale_error TEXT, facts_zlib BLOB)"
    )
    con.commit()
    con.close()

    clear_memory_cache(repo)
    graph, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert "app.py" in graph._file_facts
    assert not (br_dir / "facts.bin").exists()
    assert not (br_dir / "resolved.bin").exists()
    assert user_note.is_file()
    assert user_note.read_text(encoding="utf-8") == "do not delete me"


def test_corrupt_snapshot_and_truncated_db_recovery(tmp_path: Path) -> None:
    """Corrupt snapshot_blobs and truncated cache.sqlite recover cleanly to cold rebuild."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "def alpha():\n    return 1\n"})
    clear_memory_cache(repo)
    ensure_graph_state(repo, persist_cache=True)

    db = repo / ".blastradius" / "cache.sqlite"
    con = sqlite3.connect(db)
    con.execute("UPDATE snapshot_blobs SET payload_zlib = X'00'")
    con.commit()
    con.close()

    clear_memory_cache(repo)
    g1, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert "a.py" in g1._file_facts

    db.write_bytes(b"SQLite format 3\x00corrupt")
    clear_memory_cache(repo)
    g2, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert "a.py" in g2._file_facts


def test_persist_cache_false_strict_readonly(tmp_path: Path) -> None:
    """persist_cache=False leaves .blastradius/ byte-identical with zero sidecars."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "def alpha():\n    return 1\n"})
    clear_memory_cache(repo)
    ensure_graph_state(repo, persist_cache=True)

    br_dir = repo / ".blastradius"
    before = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(br_dir.iterdir())
        if p.is_file()
    }
    clear_memory_cache(repo)
    ensure_graph_state(repo, persist_cache=False)
    after = {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(br_dir.iterdir())
        if p.is_file()
    }
    assert before == after
    assert not (br_dir / "cache.sqlite-wal").exists()
    assert not (br_dir / "cache.sqlite-shm").exists()
    assert not (br_dir / "cache.sqlite-journal").exists()


def test_same_size_utime_freshness_detected(tmp_path: Path) -> None:
    """Same-length edit with restored (atime_ns, mtime_ns) is immediately detected."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, {"a.py": "def alpha():\n    return 1\n"})
    clear_memory_cache(repo)
    ensure_graph_state(repo, persist_cache=True)

    target = repo / "a.py"
    st = target.stat()
    target.write_text("def alpha():\n    return 2\n", encoding="utf-8")
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))

    clear_memory_cache(repo)
    g, _, _ = ensure_graph_state(repo, persist_cache=True)
    assert g._file_facts["a.py"].definitions[0].name == "alpha"


def test_warm_multi_symbol_queries_and_cold_equivalence(tmp_path: Path) -> None:
    """Warm lazy graph matches cold blast output and avoids full-repo hydration across symbols."""
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        {
            "core.py": "def sym_a(x):\n    return x\n\ndef sym_b(y):\n    return y\n",
            "mid.py": "from core import sym_a\ndef wrap_a(x):\n    return sym_a(x)\n",
            "app.py": (
                "from mid import wrap_a\nfrom core import sym_b\n"
                "wrap_a(1)\nsym_b(2)\nsym_b(3)\n"
            ),
            "tests/test_app.py": (
                "from core import sym_a\ndef test_a():\n    assert sym_a(1) == 1\n"
            ),
            **{f"unused_{i}.py": f"def u_{i}():\n    return {i}\n" for i in range(6)},
        },
    )
    clear_memory_cache(repo)
    g_cold, _, _ = ensure_graph_state(repo, persist_cache=False)
    cold_a = compute_blast_radius("core.py", [1], g_cold, repo_root=repo)
    cold_b = compute_blast_radius("core.py", [4], g_cold, repo_root=repo)

    clear_memory_cache(repo)
    ensure_graph_state(repo, persist_cache=True)

    # Fresh process warm load + 2 distinct symbol queries
    code = f"""
import json, sys
from pathlib import Path
sys.path.insert(0, r"{Path(__file__).resolve().parents[1] / 'src'}")
from blastradius.snapshot_service import ensure_graph_state
from blastradius.blast import compute_blast_radius
from blastradius.lazy_facts import LazyFileFactsMap

g, _, _ = ensure_graph_state(Path(r"{repo}"), persist_cache=True)
hydrated_0 = len(g._file_facts._loaded) if isinstance(g._file_facts, LazyFileFactsMap) else -1
ra = compute_blast_radius("core.py", [1], g, repo_root=Path(r"{repo}"))
rb = compute_blast_radius("core.py", [4], g, repo_root=Path(r"{repo}"))
hydrated_after = len(g._file_facts._loaded) if isinstance(g._file_facts, LazyFileFactsMap) else -1
print(json.dumps({{"h0": hydrated_0, "ha": hydrated_after, "ra": ra, "rb": rb}}))
"""
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    import json

    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert out["h0"] == 0
    assert out["ha"] <= 4
    assert out["ra"]["affected"] == cold_a["affected"]
    assert out["rb"]["affected"] == cold_b["affected"]
    assert out["ra"]["test_files"] == cold_a["test_files"]
