"""Differential, freshness, and structural performance tests for Fix 7S."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from blastradius.blast import _enrich_occurrence_spans, compute_blast_radius
from blastradius.graph import AffectedInfo, CallSiteRecord, build_graph
from blastradius.graph_snapshot import restore_graph_from_snapshot, serialize_prebuilt_graph
from blastradius.indexer import index_repo
from blastradius.lazy_graph_view import IndexedSnapView
from blastradius.resolver import resolve_references
from blastradius.server import run_get_blast_radius, run_verify_edit_impact
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_fixture_repo(root: Path) -> None:
    _write(
        root / "pkg" / "__init__.py",
        "from pkg.core import target_fn\n__all__ = ['target_fn']\n",
    )
    _write(
        root / "pkg" / "core.py",
        "def target_fn(x: int) -> int:\n    return x + 1\n",
    )
    _write(
        root / "pkg" / "mid.py",
        "from pkg import target_fn\n\n"
        "def mid_caller(v: int) -> int:\n"
        "    return target_fn(v) + target_fn(v + 1)\n",
    )
    _write(
        root / "pkg" / "top.py",
        "from pkg.mid import mid_caller\n\n"
        "def top_caller(v: int) -> int:\n"
        "    return mid_caller(v)\n",
    )
    _write(
        root / "pkg" / "cyc_a.py",
        "from pkg.cyc_b import b_fn\n\n"
        "def a_fn(n: int) -> int:\n"
        "    return b_fn(n - 1) if n > 0 else 0\n",
    )
    _write(
        root / "pkg" / "cyc_b.py",
        "from pkg.cyc_a import a_fn\nfrom pkg.core import target_fn\n\n"
        "def b_fn(n: int) -> int:\n"
        "    return a_fn(n) + target_fn(n)\n",
    )
    _write(
        root / "tests" / "test_core.py",
        "from pkg.top import top_caller\n\n"
        "def test_top() -> None:\n"
        "    assert top_caller(1) >= 0\n",
    )


def test_traversal_equivalence_snap_vs_nx(tmp_path: Path) -> None:
    """Lazy IndexedSnapView traversal must match full NetworkX BlastGraph."""
    _build_fixture_repo(tmp_path)
    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    nx_graph = build_graph(res, facts, tmp_path)
    snap = serialize_prebuilt_graph(nx_graph)

    snap_graph = build_graph(res, facts, tmp_path)
    snap_graph._nx_graph = None
    restore_graph_from_snapshot(snap_graph, snap)
    assert snap_graph._nx_graph is None
    assert snap_graph._snap_view is not None

    expected = compute_blast_radius("pkg/core.py", 1, nx_graph, repo_root=tmp_path)
    actual = compute_blast_radius("pkg/core.py", 1, snap_graph, repo_root=tmp_path)
    assert actual == expected
    assert snap_graph._nx_graph is None


def test_ensure_adj_called_once_per_traversal(tmp_path: Path, monkeypatch: Any) -> None:
    """_reverse_for_node and find_test_files must initialize adjacency once per traversal."""
    _build_fixture_repo(tmp_path)
    graph, _, _ = ensure_graph_state(tmp_path)
    invalidate_cached_graph_state(tmp_path)
    graph, _, _ = ensure_graph_state(tmp_path)
    assert graph._nx_graph is None
    assert graph._snap_view is not None

    calls = 0
    orig_ensure_adj = IndexedSnapView._ensure_adj

    def counted(self: IndexedSnapView) -> dict[int, list[int]]:
        nonlocal calls
        calls += 1
        return orig_ensure_adj(self)

    monkeypatch.setattr(IndexedSnapView, "_ensure_adj", counted)
    result = compute_blast_radius("pkg/core.py", 1, graph, repo_root=tmp_path)
    assert result["total_affected"] >= 3
    # _reverse_for_node and find_test_files initialize adjacency once per traversal
    # (vs per-node O(N) calls); only a handful of top-level/candidate-group checks occur.
    assert calls <= 25
    assert graph._nx_graph is None


def test_enrich_occurrence_spans_reads_each_file_once(tmp_path: Path, monkeypatch: Any) -> None:
    """Enriching multiple sites in the same file must only read that file once."""
    _write(tmp_path / "a.py", "def f(x):\n    return x\n")
    _write(tmp_path / "b.py", "from a import f\nx = f(1) + f(2)\ny = f(3)\nz = f(4)\n")
    entries = [
        AffectedInfo(
            file="b.py",
            function="mod",
            qualified_name="b",
            line=ln,
            depth=1,
            confidence="direct",
            best_depth=1,
            edge_type="call",
            callsite_file="b.py",
            callsite_line=ln,
            sites=[
                CallSiteRecord(
                    confidence="direct", depth=1, edge_type="call", file="b.py", line=ln
                )
            ],
        )
        for ln in (2, 3, 4)
    ]
    read_calls = 0
    orig_read_bytes = Path.read_bytes

    def counted_read_bytes(self: Path) -> bytes:
        nonlocal read_calls
        if self.name == "b.py":
            read_calls += 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", counted_read_bytes)
    _enrich_occurrence_spans(entries, [{"name": "f"}], tmp_path)
    assert read_calls == 1
    assert len(entries[0].sites) == 2


def test_compact_views_and_301_verification_completeness(tmp_path: Path) -> None:
    """Compact views and 301-consumer verification preserve all predicted files."""
    _write(tmp_path / "producer.py", "def shared(x: int) -> int:\n    return x\n")
    for idx in range(301):
        _write(
            tmp_path / f"consumers/c_{idx:03d}.py",
            f"from producer import shared\ndef use_{idx}() -> int:\n    return shared({idx})\n",
        )

    for view in ("summary", "evidence", "patch"):
        compact = run_get_blast_radius(
            filepath="producer.py",
            modified_lines=1,
            repo_path=str(tmp_path),
            output_profile="compact",
            profile="core",
            view=view,
        )
        assert compact["total_affected"] == 301
        assert compact["truncated"] is True

    sess_path = tmp_path / ".blastradius" / "active_session.json"
    assert sess_path.exists()
    assert sess_path.stat().st_size < 200_000

    # Mutate last consumer c_300 without updating it for signature change -> still caught!
    _write(tmp_path / "producer.py", "def shared(x: int, y: int) -> int:\n    return x + y\n")
    ver = run_verify_edit_impact(
        filepath="producer.py",
        modified_lines=1,
        repo_path=str(tmp_path),
        output_profile="compact",
    )
    assert ver["checked_scope_count"] == 301
    assert ver["checks_summary"]["contract_checks"] == "failed"


def test_same_server_freshness_across_edits(tmp_path: Path) -> None:
    """Independent calls detect same-size mtime-restored edits, untracked files, and deletes."""
    _write(tmp_path / "mod.py", "def fn(x: int) -> int:\n    return x\n")
    _write(tmp_path / "caller.py", "from mod import fn\nv = fn(1)\n")

    r1 = run_get_blast_radius(
        "mod.py", 1, repo_path=str(tmp_path), output_profile="compact", view="evidence"
    )
    assert r1["total_affected"] == 1

    # Same-size edit with restored mtime_ns
    caller = tmp_path / "caller.py"
    st = caller.stat()
    new_src = "# cleared\nv = 12345\n"
    # Pad to exact same byte length
    orig_len = st.st_size
    new_src = new_src.ljust(orig_len - 1) + "\n"
    caller.write_bytes(new_src.encode("utf-8")[:orig_len])
    os.utime(caller, ns=(st.st_atime_ns, st.st_mtime_ns))

    r2 = run_get_blast_radius(
        "mod.py", 1, repo_path=str(tmp_path), output_profile="compact", view="evidence"
    )
    assert r2["total_affected"] == 0

    # New untracked file
    _write(tmp_path / "caller2.py", "from mod import fn\nw = fn(2)\n")
    r3 = run_get_blast_radius(
        "mod.py", 1, repo_path=str(tmp_path), output_profile="compact", view="evidence"
    )
    assert r3["total_affected"] == 1

    # Delete file
    (tmp_path / "caller2.py").unlink()
    r4 = run_get_blast_radius(
        "mod.py", 1, repo_path=str(tmp_path), output_profile="compact", view="evidence"
    )
    assert r4["total_affected"] == 0


def test_git_head_transition_freshness(tmp_path: Path) -> None:
    """HEAD transition in a disposable git repo invalidates stale graph state immediately."""
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    _write(tmp_path / "mod.py", "def fn(x: int) -> int:\n    return x\n")
    _write(tmp_path / "c1.py", "from mod import fn\na = fn(1)\n")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "c1"], cwd=tmp_path, check=True, capture_output=True)

    r1 = run_get_blast_radius("mod.py", 1, repo_path=str(tmp_path), output_profile="compact")
    assert r1["total_affected"] == 1

    _write(tmp_path / "c2.py", "from mod import fn\nb = fn(2)\n")
    subprocess.run(["git", "add", "c2.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "c2"], cwd=tmp_path, check=True, capture_output=True)

    r2 = run_get_blast_radius("mod.py", 1, repo_path=str(tmp_path), output_profile="compact")
    assert r2["total_affected"] == 2
    assert json.dumps(r2)
