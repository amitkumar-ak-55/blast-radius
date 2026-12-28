from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from benchmarks.onyx_gauntlet.gate_special import _wrapper_sources
from benchmarks.onyx_gauntlet.storage_lifecycle import run_lifecycle
from blastradius.snapshot_node_ids import pack_node_ids, restore_node_ids
from blastradius.sqlite_errors import CacheCorruptionError


def test_compact_node_ids_are_exact_and_reject_unknown_tags() -> None:
    ids = ['decl:["python","a.py","a.f","impl"]', 'decl:["python","b.py","b.g","impl"]']
    graph = {"node_ids": ids, "node_rows": [["a.f", "a.py"], ["different", "b.py"]]}
    pack_node_ids(graph)
    assert graph["packed_node_ids"] == [0, ids[1]]
    restore_node_ids(graph)
    assert graph["node_ids"] == ids
    with pytest.raises(CacheCorruptionError):
        restore_node_ids({"packed_node_ids": [-1], "node_rows": [["a.f", "a.py"]]})


def test_storage_observes_live_session_and_shutdown(tmp_path: Path) -> None:
    def sessions(callback):
        session = tmp_path / ".blastradius/sessions/session_123.json"
        session.parent.mkdir(parents=True)
        session.write_bytes(b"abc")
        callback()
        session.unlink()

    result = run_lifecycle(tmp_path, [], sessions=sessions)
    active, final = result["checkpoints"]
    assert active["session_bytes"] == 3
    assert active["session_files"] == ["sessions/session_123.json"]
    assert final["session_bytes"] == 0
    assert final["component_peaks"]["session_bytes"] == result["peak_total_bytes"] == 3


def test_tracked_wrapper_modules_are_independent_of_cache(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name in ("a.mjs", "b.cjs", "c.d.ts", "unused.js"):
        (tmp_path / name).write_bytes(b"export {}")
    subprocess.run(["git", "add", "a.mjs", "b.cjs", "c.d.ts"], cwd=tmp_path, check=True)
    assert sorted(_wrapper_sources(tmp_path)) == ["a.mjs", "b.cjs"]
