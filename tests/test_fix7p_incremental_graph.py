"""Permanent Fix 7P differential coverage."""

from __future__ import annotations

from pathlib import Path
import json
import shutil
import subprocess
import sys
from typing import Any

from blastradius.blast import compute_blast_radius
from blastradius import snapshot_service
from blastradius.snapshot_service import ensure_graph_state
from tests.test_fix7b_differential import _base_files, _init_repo


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _graph_result(repo: Path, target: str, line: int) -> dict[str, Any]:
    graph, _, _ = ensure_graph_state(repo, persist_cache=True)
    return compute_blast_radius(target, [line], graph, repo_root=repo)


def _cold_graph(repo: Path, cold: Path) -> Any:
    shutil.copytree(repo, cold, ignore=shutil.ignore_patterns(".blastradius", "__pycache__"))
    snapshot_service._graph_cache.clear()
    return ensure_graph_state(cold, persist_cache=False)[0]


def _graph_fixture() -> dict[str, str]:
    files = _base_files()
    files.update(
        {
            "p.py": 'def f(x):\n    """AAA"""\n    return x\n',
            "bar.py": "from p import f as alias\n",
            "u.py": "from p import f\ndef g():\n    return f(1)\n",
            "out.py": "from bar import alias\ndef use():\n    return alias(3)\n",
            "test_u.py": "from u import g\ndef test_g():\n    g()\n",
            "backend/model.py": (
                "from sqlalchemy.orm import DeclarativeBase\n"
                "class User(DeclarativeBase):\n"
                '    __tablename__ = "users"\n'
            ),
            "backend/sql.py": 'def read(db):\n    return db.execute("SELECT * FROM users")\n',
        }
    )
    return files


def test_original_17_state_five_target_graph_differential(tmp_path: Path) -> None:
    """Every original state/target pair has identical warm and independent cold output."""
    warm = tmp_path / "warm"
    cold_root = tmp_path / "cold"
    files = _graph_fixture()
    _init_repo(warm, files)
    initial_graph = ensure_graph_state(warm, persist_cache=True)[0]
    reexport_files = {
        item["file"]
        for item in compute_blast_radius("p.py", [1], initial_graph, repo_root=warm)["affected"]
    }
    assert {"bar.py", "out.py", "u.py", "test_u.py"} <= reexport_files
    database_files = {
        item["file"]
        for item in compute_blast_radius(
            "backend/model.py", [2], initial_graph, repo_root=warm
        )["affected"]
    }
    assert "backend/sql.py" in database_files
    states: list[tuple[str, str | None, str | None]] = [
        ("initial", None, None),
        ("warm", None, None),
        ("doc", "p.py", files["p.py"].replace("AAA", "BBB")),
        ("shift", "u.py", "# hi\n" + files["u.py"]),
        ("duplicate", "u.py", "from p import f\ndef g():\n    f(1)\n    f(2)\n"),
        ("remove", "u.py", "def g():\n    pass\n"),
        ("new", "new.py", "from p import f\ndef extra():\n    return f(1)\n"),
        ("barrel_replace", "bar.py", "def alias(x):\n    return x\n"),
        ("new_delete", "new.py", None),
        ("barrel_restore", "bar.py", files["bar.py"]),
        ("tsx", "web/Page.tsx", "export function Page() { return <div />; }\n"),
        ("router", "backend/api.py", files["backend/api.py"].replace("/items", "/things")),
        ("config", "web/tsconfig.json", "{}"),
        ("database", "backend/model.py", files["backend/model.py"].replace("users", "other")),
        ("syntax", "u.py", "def g(:\n    pass\n"),
        ("syntax_restore", "u.py", files["u.py"]),
        ("database_restore", "backend/model.py", files["backend/model.py"]),
    ]
    targets = (
        ("p.py", 1),
        ("backend/pkg/client.py", 1),
        ("backend/api.py", 4),
        ("web/Button.tsx", 2),
        ("backend/model.py", 2),
    )
    comparisons = 0
    for label, rel, text in states:
        if rel is not None:
            path = warm / rel
            if text is None:
                path.unlink()
            else:
                _write(warm, rel, text)
        cold_graph = _cold_graph(warm, cold_root / label)
        for target, line in targets:
            warm_result = _graph_result(warm, target, line)
            cold_result = compute_blast_radius(
                target, [line], cold_graph, repo_root=cold_root / label
            )
            assert warm_result == cold_result, label
            comparisons += 1
            if label == "barrel_replace" and target == "p.py":
                assert "out.py" not in {item["file"] for item in warm_result["affected"]}
    assert comparisons == 85


def test_persistent_graph_reload_uses_a_fresh_process(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo, _graph_fixture())
    ensure_graph_state(repo, persist_cache=True)
    snapshot_service._graph_cache.clear()
    code = """
import json
import sys
from pathlib import Path

import blastradius.snapshot_service as ss
from blastradius.blast import compute_blast_radius
from blastradius.snapshot_service import ensure_graph_state


def fail(*args, **kwargs):
    raise RuntimeError("cache was not reused")


ss.resolve_references = fail
repo = Path(sys.argv[1])
graph, _, _ = ensure_graph_state(repo)
print(json.dumps(compute_blast_radius("p.py", [1], graph, repo_root=repo), sort_keys=True))
"""
    proc = subprocess.run(
        [sys.executable, "-c", code, str(repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    result = json.loads(proc.stdout)
    assert any(item["file"] == "u.py" for item in result["affected"])


def test_incremental_edges_survive_unrelated_edit_and_fresh_reload(tmp_path: Path) -> None:
    _write(tmp_path, "core.py", "def value():\n    return 1\n")
    _write(tmp_path, "pkg/user.py", "from core import value\nvalue()\n")
    _write(tmp_path, "other.py", "VALUE = 1\n")
    graph, _, _ = ensure_graph_state(tmp_path, persist_cache=True)
    initial = compute_blast_radius("core.py", [1], graph, repo_root=tmp_path)
    assert [(item["file"], item["confidence"]) for item in initial["affected"]] == [
        ("pkg/user.py", "direct")
    ]

    _write(tmp_path, "other.py", "VALUE = 2\n")
    updated, _, _ = ensure_graph_state(tmp_path, persist_cache=True)
    warm = compute_blast_radius("core.py", [1], updated, repo_root=tmp_path)
    cold, _, _ = ensure_graph_state(tmp_path, persist_cache=False)
    fresh = compute_blast_radius("core.py", [1], cold, repo_root=tmp_path)
    assert warm["affected"] == fresh["affected"] == initial["affected"]


def test_relative_package_barrel_edge_is_preserved_after_barrel_change(tmp_path: Path) -> None:
    _write(tmp_path, "pkg/__init__.py", "from .core import value\n")
    _write(tmp_path, "pkg/core.py", "def value():\n    return 1\n")
    _write(tmp_path, "user.py", "from pkg import value\nvalue()\n")
    graph, _, _ = ensure_graph_state(tmp_path, persist_cache=True)
    before = compute_blast_radius("pkg/core.py", [1], graph, repo_root=tmp_path)
    assert any(item["file"] == "user.py" for item in before["affected"])

    _write(tmp_path, "pkg/__init__.py", "from .core import value\nfrom .other import other\n")
    after, _, _ = ensure_graph_state(tmp_path, persist_cache=True)
    result = compute_blast_radius("pkg/core.py", [1], after, repo_root=tmp_path)
    assert any(item["file"] == "user.py" for item in result["affected"])
