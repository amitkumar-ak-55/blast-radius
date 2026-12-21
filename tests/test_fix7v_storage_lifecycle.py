"""Permanent regression tests for Fix 7V (SQLite storage lifecycle and bounds)."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

from blastradius.blast import compute_blast_radius
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state


def _git_init_commit(rp: Path) -> None:
    subprocess.run(["git", "-C", str(rp), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(rp), "config", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "-C", str(rp), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(rp), "add", "."], check=True)
    subprocess.run(["git", "-C", str(rp), "commit", "-q", "-m", "init"], check=True)


def test_7v_thirty_dirty_revert_cycles_bounded_storage(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    prod = tmp_path / "pkg" / "prod.py"
    orig = "def fn(x: int) -> int:\n    return x\n"
    prod.write_text(orig, encoding="utf-8")
    for idx in range(20):
        (tmp_path / "pkg" / f"cons_{idx}.py").write_text(
            f"from pkg.prod import fn\n\ndef c{idx}() -> int:\n    return fn({idx})\n",
            encoding="utf-8",
        )
    _git_init_commit(tmp_path)

    ensure_graph_state(tmp_path)
    br_dir = tmp_path / ".blastradius"
    db_path = br_dir / "cache.sqlite"
    base_size = db_path.stat().st_size

    peak_size = base_size
    cycle_5_size = 0
    for cycle in range(30):
        prod.write_text(orig + f"# cycle {cycle}\n", encoding="utf-8")
        invalidate_cached_graph_state(tmp_path)
        g, _, _ = ensure_graph_state(tmp_path)
        res = compute_blast_radius("pkg/prod.py", "1", g, repo_root=tmp_path)
        assert len(res["affected"]) == 20
        peak_size = max(peak_size, sum(p.stat().st_size for p in br_dir.iterdir() if p.is_file()))

        prod.write_text(orig, encoding="utf-8")
        invalidate_cached_graph_state(tmp_path)
        g_rev, _, _ = ensure_graph_state(tmp_path)
        res_rev = compute_blast_radius("pkg/prod.py", "1", g_rev, repo_root=tmp_path)
        assert len(res_rev["affected"]) == 20
        cur_size = sum(p.stat().st_size for p in br_dir.iterdir() if p.is_file())
        peak_size = max(peak_size, cur_size)
        if cycle == 5:
            cycle_5_size = cur_size

    settled_size = sum(p.stat().st_size for p in br_dir.iterdir() if p.is_file())
    assert peak_size <= base_size + 65_536
    assert settled_size <= cycle_5_size + 8192

    conn = sqlite3.connect(str(db_path))
    try:
        blobs = conn.execute("SELECT COUNT(*) FROM snapshot_blobs").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        conn.close()
    assert blobs == 2
    assert freelist <= 4
