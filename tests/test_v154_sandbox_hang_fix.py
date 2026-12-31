"""Tests for v1.5.4 Windows git pipe deadlock fix, compact plan skip, prewarm sync, and router."""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from blastradius import git_exec, server as srv, snapshot_service as snap
from blastradius.blast import resolve_blast_target


def test_run_git_safe_does_not_hang_on_pipe_inheriting_grandchild(
    monkeypatch: Any, tmp_path: Path
) -> None:
    """Timeout must return in < timeout + 3.0s even if a grandchild holds stdio open."""
    script = tmp_path / "spawn_grandchild.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    orig_popen = subprocess.Popen

    def fake_popen(cmd: list[str], **kwargs: Any) -> subprocess.Popen[Any]:
        return orig_popen([sys.executable, str(script)], **kwargs)

    monkeypatch.setattr(git_exec.shutil, "which", lambda _name: "git")
    monkeypatch.setattr(git_exec.subprocess, "Popen", fake_popen)

    t0 = time.monotonic()
    res = git_exec.run_git_safe(["status"], cwd=tmp_path, timeout=1.5)
    elapsed = time.monotonic() - t0
    assert res is None
    assert elapsed < 4.5


def test_compact_plan_skips_cochange_suggestions(monkeypatch: Any, tmp_path: Path) -> None:
    """view='plan' + output_profile='compact' must not invoke get_cochange_suggestions."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='r'\nversion='0.1'\n", encoding="utf-8"
    )
    mod = tmp_path / "app.py"
    mod.write_text("def target():\n    return 1\n", encoding="utf-8")

    called = {"n": 0}

    def fail_cochange(*_a: Any, **_kw: Any) -> list[dict[str, Any]]:
        called["n"] += 1
        return []

    import blastradius.git_cochange as gc_mod

    monkeypatch.setattr(gc_mod, "get_cochange_suggestions", fail_cochange)
    res_plan = srv.run_get_blast_radius(
        symbol="target", view="plan", repo_path=str(tmp_path),
        output_profile="compact", profile="core",
    )
    assert "plan" in res_plan
    assert called["n"] == 0

    srv.run_get_blast_radius(
        symbol="target", view="summary", repo_path=str(tmp_path),
        output_profile="full", profile="full",
    )
    assert called["n"] == 1


def test_prewarm_and_concurrent_blast_radius_no_race(tmp_path: Path) -> None:
    """Concurrent prewarm_cached_graph and get_blast_radius complete cleanly without race."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='r'\nversion='0.1'\n", encoding="utf-8"
    )
    (tmp_path / "a.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "from a import foo\ndef bar():\n    return foo()\n", encoding="utf-8"
    )
    snap.ensure_graph_state(tmp_path)
    snap.invalidate_cached_graph_state(tmp_path)

    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def _pw() -> None:
        try:
            barrier.wait(timeout=5)
            snap.prewarm_cached_graph(tmp_path)
        except BaseException as exc:
            errors.append(exc)

    def _q() -> None:
        try:
            barrier.wait(timeout=5)
            res = srv.run_get_blast_radius(
                symbol="foo", view="plan", repo_path=str(tmp_path),
                output_profile="compact", profile="core",
            )
            assert "plan" in res
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_pw, name="blastradius-prewarm")
    t2 = threading.Thread(target=_q, name="blastradius-core-analysis")
    t1.start()
    t2.start()
    t1.join(timeout=15)
    t2.join(timeout=15)
    assert not errors


def test_router_symbol_and_ambiguous_hint(tmp_path: Path) -> None:
    """Ambiguous route returns hint, and module.router returns mounted route candidates."""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='r'\nversion='0.1'\n", encoding="utf-8"
    )
    pat = tmp_path / "backend" / "pat" / "api.py"
    pat.parent.mkdir(parents=True)
    pat.write_text(
        'from fastapi import APIRouter\n'
        'router = APIRouter(prefix="/user/pats")\n'
        '@router.get("")\n'
        'def list_tokens(): return []\n'
        '@router.post("")\n'
        'def create_token(): return {}\n',
        encoding="utf-8",
    )
    graph, _, _ = snap.ensure_graph_state(tmp_path)
    r_amb = resolve_blast_target(graph, tmp_path, symbol="HTTP /user/pats")
    assert r_amb["ambiguous"] is True
    assert "hint" in r_amb and "GET /user/pats" in r_amb["hint"]

    r_mod = resolve_blast_target(graph, tmp_path, symbol="backend.pat.api.router")
    assert r_mod["ambiguous"] is True
    assert len(r_mod["candidates"]) == 2
    assert "hint" in r_mod
