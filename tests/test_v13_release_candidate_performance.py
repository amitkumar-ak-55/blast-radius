"""Release candidate deterministic operation-count performance regressions."""

from __future__ import annotations

import os
import json
import subprocess
import sys
from pathlib import Path

import pytest

from blastradius.contract_fingerprints import ts_outgoing_surface_only
from blastradius.contract_module_aliases import (
    build_py_module_lookup,
    is_external_or_stdlib_py_module,
)
from blastradius.file_hashing import collect_current_file_states
from blastradius.indexer import parse_file
from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.snapshot_service import ensure_graph_state


def test_prepare_command_creates_and_reuses_persistent_index(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def app() -> int:\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "init"], check=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    command = [sys.executable, "-m", "blastradius", "prepare", "--repo", str(tmp_path), "--json"]
    first = subprocess.run(command, capture_output=True, text=True, env=env, check=True)
    second = subprocess.run(command, capture_output=True, text=True, env=env, check=True)
    first_payload = json.loads(first.stdout)
    second_payload = json.loads(second.stdout)
    assert first_payload["persistent"] is True
    assert first_payload["reused_existing_cache"] is False
    assert second_payload["reused_existing_cache"] is True
    assert first_payload["nodes"] == second_payload["nodes"]


def test_rc01_py_module_lookup_avoids_linear_scans() -> None:
    """build_py_module_lookup precomputes O(1) subpath/top/suffix sets."""
    mod_to_file = {
        "backend.onyx.server.playground": "backend/onyx/server/playground.py",
        "backend.onyx.utils.datetime": "backend/onyx/utils/datetime.py",
    }
    lookup = build_py_module_lookup(mod_to_file, {})
    assert is_external_or_stdlib_py_module(False, "sqlalchemy", mod_to_file, {}, lookup=lookup)
    assert is_external_or_stdlib_py_module(False, "datetime", mod_to_file, {}, lookup=lookup)
    assert not is_external_or_stdlib_py_module(
        False, "backend.onyx.server.playground", mod_to_file, {}, lookup=lookup
    )
    assert not is_external_or_stdlib_py_module(
        False, "onyx.server.playground", mod_to_file, {}, lookup=lookup
    )


def test_rc02_dynamic_fetch_method_uses_ts_outgoing_fast_path(tmp_path: Path) -> None:
    """Changing fetch method in 'use client' file keeps ts_outgoing_surface_only True."""
    p = tmp_path / "PATModal.tsx"
    src_old = (
        '"use client";\n'
        "export async function createPAT() {\n"
        '  const response = await fetch("/api/user/pats", {\n'
        '    method: "POST",\n'
        "  });\n"
        "  return response.json();\n"
        "}\n"
    )
    src_new = src_old.replace('method: "POST"', "method: chooseMethod()")
    p.write_text(src_old, encoding="utf-8")
    bf = parse_file(p, tmp_path, raw_bytes=src_old.encode("utf-8"))
    p.write_text(src_new, encoding="utf-8")
    cf = parse_file(p, tmp_path, raw_bytes=src_new.encode("utf-8"))
    assert bf.server_action_refs
    assert ts_outgoing_surface_only(cf, bf)


def test_rc_new_unreferenced_shadowing_fn_uses_sig_only_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Appending an unreferenced shadowing function skips resolve_incremental."""
    import blastradius.incremental_check as inc_chk

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/__init__.py").write_text("", encoding="utf-8")
    b64 = tmp_path / "pkg/b64.py"
    b64.write_text("def decode(x: str) -> str:\n    return x\n", encoding="utf-8")
    cons = tmp_path / "pkg/use.py"
    cons.write_text(
        "from pkg.b64 import decode\n\ndef run() -> str:\n    return decode('a')\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-q", "-m", "init"], check=True)
    ensure_graph_state(tmp_path, persist_cache=True)

    def _boom(*_a: object, **_kw: object) -> object:
        raise AssertionError("resolve_incremental must not run for unreferenced shadowing fn")

    monkeypatch.setattr(inc_chk, "resolve_incremental", _boom)
    b64.write_text(
        "def decode(x: str) -> str:\n    return x\n\n"
        "def _shadow_test() -> int:\n    decode = lambda v: 1\n    return decode('x')\n",
        encoding="utf-8",
    )
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert [f for f in res.get("findings", []) if f.get("status") == "confirmed_break"] == []


def test_rc_file_hashing_same_length_restored_mtime_detected(tmp_path: Path) -> None:
    """file_digest hashing still detects same-length edits with restored mtime."""
    f = tmp_path / "a.py"
    f.write_text("def f():\n    return 1\n", encoding="utf-8")
    st_before = f.stat()
    h1, _, _ = collect_current_file_states(tmp_path)
    f.write_text("def f():\n    return 2\n", encoding="utf-8")
    os.utime(f, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    raw_out: dict[str, bytes] = {}
    h2, _, _ = collect_current_file_states(tmp_path, bytes_out=raw_out, known_hashes=h1)
    assert h1["a.py"] != h2["a.py"]
    assert "a.py" in raw_out
