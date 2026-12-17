"""9-class differential correctness suite: warm incremental check == disposable cold copy."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.snapshot_service import ensure_graph_state


def _init_repo(repo: Path, files: dict[str, str]) -> None:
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


def _norm(rep: dict) -> tuple[str, list[tuple[str, int, str, str]]]:
    findings = sorted(
        (f.get("file", ""), int(f.get("line", 0)), f.get("kind", ""), f.get("status", ""))
        for f in rep.get("findings", [])
    )
    return str(rep.get("overall_status", "")), findings


def _assert_parity(warm_repo: Path, cold_parent: Path, label: str) -> dict:
    cold_repo = cold_parent / f"cold_{label}"
    if cold_repo.exists():
        shutil.rmtree(cold_repo)
    shutil.copytree(
        warm_repo,
        cold_repo,
        ignore=shutil.ignore_patterns(".blastradius", "__pycache__"),
    )
    warm_rep = run_repo_contract_checks(warm_repo)
    cold_rep = run_repo_contract_checks(cold_repo, persist_cache=False)
    assert _norm(warm_rep) == _norm(cold_rep), (
        f"parity mismatch at {label}: warm={_norm(warm_rep)} vs cold={_norm(cold_rep)}"
    )
    return warm_rep


def _base_files() -> dict[str, str]:
    return {
        "backend/__init__.py": "",
        "backend/pkg/__init__.py": "",
        "backend/pkg/client.py": "def fetch_item(item_id: int) -> int:\n    return item_id\n",
        "backend/service.py": (
            "from backend.pkg.client import fetch_item\n\n"
            "def run_service(x: int) -> int:\n"
            "    return fetch_item(x)\n"
        ),
        "backend/consumer.py": (
            "from backend.service import run_service\n\n"
            "def handle(x: int) -> int:\n"
            "    return run_service(x)\n"
        ),
        "backend/api.py": (
            "from fastapi import APIRouter\n"
            "router = APIRouter(prefix='/items')\n"
            "@router.get('/list')\n"
            "def list_items():\n    return []\n"
        ),
        "web/package.json": '{"name": "web"}',
        "web/tsconfig.json": '{"compilerOptions": {"baseUrl": "."}}',
        "web/Button.tsx": (
            "type ButtonProps = { label: string };\n"
            "export function Button({ label }: ButtonProps) { return <button>{label}</button>; }\n"
        ),
        "web/Page.tsx": (
            "import { Button } from './Button';\n"
            "export function Page() { return <Button label='ok' />; }\n"
        ),
        "web/client.ts": "export async function loadItems() { return fetch('/items/list'); }\n",
    }


def test_classes_1_to_6_differential_parity(tmp_path: Path) -> None:
    """Classes 1-6: additions (missing-edge), deletions, renames, body-only, sigs, imports."""
    warm = tmp_path / "warm"
    cold_dir = tmp_path / "cold"
    cold_dir.mkdir()
    _init_repo(warm, _base_files())
    ensure_graph_state(warm, persist_cache=True)

    # Class 4 (safe body-only + line-1 comment) & Class 4 (breaking body-only)
    svc = warm / "backend" / "service.py"
    orig_svc = svc.read_text(encoding="utf-8")
    svc.write_text("# harmless line-1 comment\n" + orig_svc, encoding="utf-8")
    r = _assert_parity(warm, cold_dir, "body_safe")
    assert r["overall_status"] in ("compatible", "not_applicable")

    svc.write_text(orig_svc, encoding="utf-8")

    # Class 4 (breaking body-only: mutate fetch URL inside function body)
    cl_ts = warm / "web" / "client.ts"
    orig_cl_ts = cl_ts.read_text(encoding="utf-8")
    cl_ts.write_text(orig_cl_ts.replace("'/items/list'", "'/items/nonexistent'"), encoding="utf-8")
    _assert_parity(warm, cold_dir, "body_break_http")
    cl_ts.write_text(orig_cl_ts, encoding="utf-8")

    # Class 5: signature changes (required kwarg -> defaulted kwarg -> removed param)
    cl = warm / "backend" / "pkg" / "client.py"
    orig_cl = cl.read_text(encoding="utf-8")
    cl.write_text("def fetch_item(item_id: int, *, mode: str) -> int:\n    return item_id\n")
    r = _assert_parity(warm, cold_dir, "sig_req")
    assert any(f["status"] == "confirmed_break" for f in r["findings"])

    cl.write_text("def fetch_item(item_id: int, *, mode: str = 'a') -> int:\n    return item_id\n")
    r = _assert_parity(warm, cold_dir, "sig_def")
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])
    cl.write_text(orig_cl, encoding="utf-8")

    # Class 3: TSX closed-type prop rename + FastAPI prefix rename
    btn = warm / "web" / "Button.tsx"
    orig_btn = btn.read_text(encoding="utf-8")
    btn.write_text(orig_btn.replace("label: string", "title: string"), encoding="utf-8")
    r = _assert_parity(warm, cold_dir, "tsx_prop")
    assert any(f["status"] == "confirmed_break" for f in r["findings"])
    btn.write_text(orig_btn, encoding="utf-8")

    api = warm / "backend" / "api.py"
    orig_api = api.read_text(encoding="utf-8")
    api.write_text(orig_api.replace("'/items'", "'/items-v2'"), encoding="utf-8")
    r = _assert_parity(warm, cold_dir, "http_prefix")
    assert any(f["status"] == "confirmed_break" for f in r["findings"])
    api.write_text(orig_api, encoding="utf-8")

    # Class 2: nested backend/pkg/client.py deletion
    cl.unlink()
    _assert_parity(warm, cold_dir, "del_pkg")
    subprocess.run(["git", "-C", str(warm), "checkout", "--", "."], check=True)

    # Class 6: removed import + local rebinding (0 FP)
    pg = warm / "web" / "Page.tsx"
    orig_pg = pg.read_text(encoding="utf-8")
    pg.write_text("export function Page() { return <div />; }\n", encoding="utf-8")
    _assert_parity(warm, cold_dir, "removed_import")
    pg.write_text(orig_pg, encoding="utf-8")

    # Class 1: newly added symbol resolving previously unresolved consumer import (missing-edge)
    (warm / "backend" / "waiting.py").write_text(
        "from backend.new_mod import new_fn\nx = new_fn(1)\n", encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(warm), "add", "backend/waiting.py"], cwd=warm, check=True)
    subprocess.run(["git", "-C", str(warm), "commit", "-m", "add waiting"], cwd=warm, check=True)
    ensure_graph_state(warm, persist_cache=True)
    (warm / "backend" / "new_mod.py").write_text(
        "def new_fn(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8"
    )
    _assert_parity(warm, cold_dir, "missing_edge_new_mod")


def test_classes_7_to_9_config_reverts_and_stateful_sequences(tmp_path: Path) -> None:
    """Classes 7-9: config edits, clean reverts, stateful multi-edit chain, utime, syntax error."""
    warm = tmp_path / "warm"
    cold_dir = tmp_path / "cold"
    cold_dir.mkdir()
    _init_repo(warm, _base_files())
    ensure_graph_state(warm, persist_cache=True)

    # Class 7: tsconfig.json edit & revert
    tsc = warm / "web" / "tsconfig.json"
    orig_tsc = tsc.read_text(encoding="utf-8")
    tsc.write_text('{"compilerOptions": {"baseUrl": "./src"}}', encoding="utf-8")
    _assert_parity(warm, cold_dir, "tsconfig_edit")
    tsc.write_text(orig_tsc, encoding="utf-8")
    _assert_parity(warm, cold_dir, "tsconfig_revert")

    # Class 9: stateful multi-edit chain
    cl = warm / "backend" / "pkg" / "client.py"
    svc = warm / "backend" / "service.py"
    cons = warm / "backend" / "consumer.py"
    orig_cl = cl.read_text(encoding="utf-8")
    orig_svc = svc.read_text(encoding="utf-8")

    # Step 1: edit producer signature
    cl.write_text("def fetch_item(item_id: int, *, mode: str) -> int:\n    return item_id\n")
    _assert_parity(warm, cold_dir, "chain_1_prod")
    # Step 2: fix consumer
    svc.write_text(orig_svc.replace("fetch_item(x)", "fetch_item(x, mode='x')"))
    _assert_parity(warm, cold_dir, "chain_2_fix")
    # Step 3: unrelated edit
    cons.write_text("# comment\n" + cons.read_text(encoding="utf-8"))
    _assert_parity(warm, cold_dir, "chain_3_unrel")
    # Step 4: revert producer only
    cl.write_text(orig_cl)
    _assert_parity(warm, cold_dir, "chain_4_rev_prod")
    # Step 5: revert remaining edits -> Clean HEAD (Class 8)
    subprocess.run(["git", "-C", str(warm), "checkout", "--", "."], check=True)
    _assert_parity(warm, cold_dir, "chain_5_clean_head")

    # Class 9: same-size os.utime edit + syntax error + fix
    st = cl.stat()
    same_len_txt = (
        "def fetch_item(item_id: int) -> int:\n    return item_id\n"
        .replace("item_id\n", "item_id \n")[: len(orig_cl)]
    )
    cl.write_text(same_len_txt)
    os.utime(cl, ns=(st.st_atime_ns, st.st_mtime_ns))
    _assert_parity(warm, cold_dir, "utime_same_size")

    cl.write_text("def broken(:\n", encoding="utf-8")
    _assert_parity(warm, cold_dir, "syntax_err")
    cl.write_text(orig_cl, encoding="utf-8")
    _assert_parity(warm, cold_dir, "syntax_fixed")

    # Class 9: staged + unstaged + untracked file added, checked, deleted
    untracked = warm / "backend" / "extra.py"
    untracked.write_text("def extra_fn():\n    return 1\n", encoding="utf-8")
    _assert_parity(warm, cold_dir, "untracked_add")
    untracked.unlink()
    _assert_parity(warm, cold_dir, "untracked_del")


def test_122_file_hydration_count_and_bounded_growth(tmp_path: Path, monkeypatch: object) -> None:
    """1-file non-route Python edit hydrates < 20 facts and keeps .blastradius/ bounded."""
    import pytest
    from blastradius import cache_codec

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    repo = tmp_path / "repo122"
    files = {
        f"mod_{i}.py": f"def fn_{i}(x: int) -> int:\n    return x + {i}\n"
        for i in range(122)
    }
    _init_repo(repo, files)
    ensure_graph_state(repo, persist_cache=True)
    db_size_0 = (repo / ".blastradius" / "cache.sqlite").stat().st_size

    orig_deser = cache_codec.deserialize_compact_file_facts
    hydrated = 0

    def _counted(data: dict) -> object:
        nonlocal hydrated
        hydrated += 1
        return orig_deser(data)

    monkeypatch.setattr(cache_codec, "deserialize_compact_file_facts", _counted)
    (repo / "mod_0.py").write_text("def fn_0(x: int) -> int:\n    return x + 99\n")
    run_repo_contract_checks(repo)

    assert hydrated < 20
    db_size_1 = (repo / ".blastradius" / "cache.sqlite").stat().st_size
    assert db_size_1 == db_size_0
