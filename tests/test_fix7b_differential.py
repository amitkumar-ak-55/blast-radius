"""9-class differential correctness suite: warm incremental check == disposable cold copy."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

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


def _norm(rep: dict[str, Any]) -> dict[str, Any]:
    findings = sorted(
        (
            {
                "evidence": json.loads(json.dumps(f.get("evidence", {}), sort_keys=True)),
                "file": str(f.get("file", "")),
                "kind": str(f.get("kind", "")),
                "line": int(f.get("line", 0)),
                "reason": str(f.get("reason", "")),
                "status": str(f.get("status", "")),
            }
            for f in rep.get("findings", [])
        ),
        key=lambda f: (
            f["file"],
            f["line"],
            f["kind"],
            f["status"],
            f["reason"],
            json.dumps(f["evidence"], sort_keys=True),
        ),
    )
    return {
        "applicable": bool(rep.get("applicable", False)),
        "checked_scope_count": int(rep.get("checked_scope_count", 0)),
        "findings": findings,
        "overall_status": str(rep.get("overall_status", "")),
        "unknown_scope_count": int(rep.get("unknown_scope_count", 0)),
    }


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
    cold_dir.mkdir(parents=True)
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

    # Class 6 (Python): delete producer symbol + replace consumer import with local def tool(x)
    (warm / "backend" / "pkg" / "tool.py").write_text(
        "def tool(x: int) -> int:\n    return x\n", encoding="utf-8"
    )
    (warm / "backend" / "user.py").write_text(
        "from backend.pkg.tool import tool\n\ntool(1)\ntool(2)\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "-C", str(warm), "add", "backend/pkg/tool.py", "backend/user.py"],
        cwd=warm, check=True,
    )
    subprocess.run(["git", "-C", str(warm), "commit", "-m", "add tool"], cwd=warm, check=True)
    ensure_graph_state(warm, persist_cache=True)
    (warm / "backend" / "pkg" / "tool.py").write_text("# deleted\n", encoding="utf-8")
    (warm / "backend" / "user.py").write_text(
        "def tool(x: int) -> int:\n    return x\n\ntool(1)\n", encoding="utf-8"
    )
    r_py_rebind = _assert_parity(warm, cold_dir, "py_removed_import_local_def")
    assert r_py_rebind["overall_status"] == "compatible"
    assert not any(
        f["file"] in ("backend/user.py", "backend/pkg/tool.py")
        for f in r_py_rebind["findings"]
    )
    assert all(f["status"] == "compatible" for f in r_py_rebind["findings"])
    assert r_py_rebind["checked_scope_count"] >= 1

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
    cold_dir.mkdir(parents=True)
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


def _seq24_base_files() -> dict[str, str]:
    files = _base_files()
    files["backend/pkg/tool.py"] = "def tool(x: int) -> int:\n    return x\n"
    files["backend/user.py"] = "from backend.pkg.tool import tool\n\ntool(1)\ntool(2)\n"
    files["backend/waiting.py"] = "from backend.new_mod import new_fn\nx = new_fn(1)\n"
    files["services/orders/Dockerfile"] = "FROM python:3.12-slim\nRUN echo ok\n"
    return files


def _git_restore(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "reset", "-q", "HEAD"], check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "--", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "clean", "-fdq", "-e", ".blastradius"], check=True)


def test_24_stateful_differential_transitions(tmp_path: Path) -> None:
    """All 24 stateful transitions keep warm incremental parity with disposable cold repos."""
    warm = tmp_path / "warm24"
    cold_dir = tmp_path / "cold24"
    cold_dir.mkdir()
    _init_repo(warm, _seq24_base_files())
    ensure_graph_state(warm, persist_cache=True)

    cl = warm / "backend" / "pkg" / "client.py"
    svc = warm / "backend" / "service.py"
    cons = warm / "backend" / "consumer.py"
    api = warm / "backend" / "api.py"
    btn = warm / "web" / "Button.tsx"
    tsc = warm / "web" / "tsconfig.json"
    cl_ts = warm / "web" / "client.ts"
    tool = warm / "backend" / "pkg" / "tool.py"
    user = warm / "backend" / "user.py"
    docker = warm / "services" / "orders" / "Dockerfile"
    new_mod = warm / "backend" / "new_mod.py"
    proxy = warm / "web" / "app" / "api" / "[...path]" / "route.ts"
    extra = warm / "backend" / "extra.py"

    orig_cl = cl.read_text(encoding="utf-8")
    orig_svc = svc.read_text(encoding="utf-8")
    orig_cons = cons.read_text(encoding="utf-8")
    orig_api = api.read_text(encoding="utf-8")
    orig_tsc = tsc.read_text(encoding="utf-8")
    orig_cl_ts = cl_ts.read_text(encoding="utf-8")
    orig_btn = btn.read_text(encoding="utf-8")
    orig_docker = docker.read_text(encoding="utf-8")

    # 1. Clean HEAD
    r = _assert_parity(warm, cold_dir, "01_clean_head")
    assert r["overall_status"] == "not_applicable"
    assert r["findings"] == []
    assert r["applicable"] is False

    # 2. Producer signature change
    cl.write_text("def fetch_item(item_id: int, *, mode: str) -> int:\n    return item_id\n")
    r = _assert_parity(warm, cold_dir, "02_producer_signature_change")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "backend/service.py" and f["line"] == 4
        for f in r["findings"]
    )

    # 3. Consumer fix
    svc.write_text(orig_svc.replace("fetch_item(x)", "fetch_item(x, mode='x')"))
    r = _assert_parity(warm, cold_dir, "03_consumer_fix")
    assert r["overall_status"] == "compatible"
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])

    # 4. Unrelated edit
    cons.write_text("# unrelated comment\n" + orig_cons)
    r = _assert_parity(warm, cold_dir, "04_unrelated_edit")
    assert r["overall_status"] == "compatible"
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])

    # 5. Producer-only revert
    cl.write_text(orig_cl)
    r = _assert_parity(warm, cold_dir, "05_producer_only_revert")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "backend/service.py" and f["line"] == 4
        for f in r["findings"]
    )

    # 6. Full revert
    _git_restore(warm)
    r = _assert_parity(warm, cold_dir, "06_full_revert")
    assert r["overall_status"] == "not_applicable"
    assert r["findings"] == []

    # 7. Breaking body edits (Python + HTTP outgoing calls)
    svc.write_text(orig_svc.replace("fetch_item(x)", "fetch_item()"))
    cl_ts.write_text(orig_cl_ts.replace("'/items/list'", "'/items/missing'"))
    r = _assert_parity(warm, cold_dir, "07_breaking_body_edits")
    breaks7 = [f for f in r["findings"] if f["status"] == "confirmed_break"]
    assert r["overall_status"] == "confirmed_break"
    assert len(breaks7) == 2
    assert {f["file"] for f in breaks7} == {"backend/service.py", "web/client.ts"}
    cl_ts.write_text(orig_cl_ts)

    # 8. Evidence line shift
    cl.write_text("def fetch_item(item_id: int, *, mode: str) -> int:\n    return item_id\n")
    svc.write_text("# line 1\n# line 2\n" + orig_svc)
    r = _assert_parity(warm, cold_dir, "08_evidence_line_shift")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "backend/service.py" and f["line"] == 6
        for f in r["findings"]
    )
    _git_restore(warm)

    # 9. Newly resolvable producer
    new_mod.write_text("def new_fn(a: int, b: int) -> int:\n    return a + b\n")
    r = _assert_parity(warm, cold_dir, "09_newly_resolvable_producer")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "backend/waiting.py" and f["line"] == 2
        for f in r["findings"]
    )
    new_mod.unlink()

    # 10. FastAPI prefix rename
    api.write_text(orig_api.replace("'/items'", "'/items-v2'"))
    r = _assert_parity(warm, cold_dir, "10_fastapi_prefix_rename")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "web/client.ts" and f["line"] == 1
        for f in r["findings"]
    )
    api.write_text(orig_api)

    # 11. TypeScript config change
    tsc.write_text('{"compilerOptions": {"baseUrl": "./src"}}')
    r = _assert_parity(warm, cold_dir, "11_typescript_config_change")
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])
    tsc.write_text(orig_tsc)

    # 12. Catch-all proxy change
    proxy.parent.mkdir(parents=True, exist_ok=True)
    proxy.write_text(
        "export async function GET() { return new Response('ok'); }\n",
        encoding="utf-8",
    )
    r = _assert_parity(warm, cold_dir, "12_catch_all_proxy_change")
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])
    proxy.unlink()

    # 13. Nested Dockerfile change
    docker.write_text(orig_docker + "RUN echo updated\n")
    r = _assert_parity(warm, cold_dir, "13_nested_dockerfile_change")
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])
    assert not any(f["file"] == "services/orders/Dockerfile" for f in r["findings"])
    docker.write_text(orig_docker)

    # 14. Syntax error
    cl.write_text("def broken(:\n")
    r = _assert_parity(warm, cold_dir, "14_syntax_error")
    assert r["overall_status"] != "compatible"
    assert r["unknown_scope_count"] >= 1

    # 15. Syntax correction
    cl.write_text(orig_cl)
    r = _assert_parity(warm, cold_dir, "15_syntax_correction")
    assert r["overall_status"] == "not_applicable"
    assert r["findings"] == []

    # 16. Producer deletion
    tool.unlink()
    r = _assert_parity(warm, cold_dir, "16_producer_deletion")
    assert r["overall_status"] == "confirmed_break"
    user_breaks = sorted(
        f["line"]
        for f in r["findings"]
        if f["file"] == "backend/user.py" and f["status"] == "confirmed_break"
    )
    assert user_breaks == [3, 4]

    # 17. Import removal (calls remain unresolved -> must not claim compatible)
    user.write_text("tool(1)\ntool(2)\n")
    r = _assert_parity(warm, cold_dir, "17_import_removal")
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["file"] == "backend/user.py" and f["status"] == "indeterminate"
        for f in r["findings"]
    )
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])

    # 18. Local rebinding (definition precedes call -> safely replaced)
    user.write_text("def tool(x: int) -> int:\n    return x\n\ntool(1)\n")
    r = _assert_parity(warm, cold_dir, "18_local_rebinding")
    assert r["overall_status"] == "compatible"
    assert r["checked_scope_count"] >= 1
    assert not any(
        f["file"] in ("backend/user.py", "backend/pkg/tool.py") for f in r["findings"]
    )
    _git_restore(warm)

    # 19. Untracked addition
    extra.write_text("def extra_fn() -> int:\n    return 1\n")
    r = _assert_parity(warm, cold_dir, "19_untracked_addition")
    assert r["overall_status"] == "compatible"
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])
    assert not any(f["file"] == "backend/extra.py" for f in r["findings"])

    # 20. Untracked deletion
    extra.unlink()
    r = _assert_parity(warm, cold_dir, "20_untracked_deletion")
    assert r["overall_status"] == "not_applicable"
    assert r["findings"] == []

    # 21. Mixed staged and unstaged edits
    cl.write_text("def fetch_item(item_id: int, *, mode: str) -> int:\n    return item_id\n")
    subprocess.run(["git", "-C", str(warm), "add", "backend/pkg/client.py"], check=True)
    svc.write_text("# unstaged comment\n" + orig_svc)
    r = _assert_parity(warm, cold_dir, "21_mixed_staged_and_unstaged_edits")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "backend/service.py" and f["line"] == 5
        for f in r["findings"]
    )

    # 22. HEAD transition (advance HEAD while consumer fix remains unstaged)
    subprocess.run(["git", "-C", str(warm), "commit", "-m", "require mode"], check=True)
    svc.write_text(orig_svc.replace("fetch_item(x)", "fetch_item(x, mode='new')"))
    r = _assert_parity(warm, cold_dir, "22_head_transition")
    assert r["overall_status"] == "compatible"
    assert not any(f["status"] == "confirmed_break" for f in r["findings"])

    # 23. New clean HEAD
    subprocess.run(["git", "-C", str(warm), "add", "backend/service.py"], check=True)
    subprocess.run(["git", "-C", str(warm), "commit", "-m", "fix service"], check=True)
    r = _assert_parity(warm, cold_dir, "23_new_clean_head")
    assert r["overall_status"] == "not_applicable"
    assert r["findings"] == []
    assert r["applicable"] is False

    # 24. New dirty state on the new HEAD
    btn.write_text(orig_btn.replace("label: string", "title: string"))
    r = _assert_parity(warm, cold_dir, "24_new_dirty_state")
    assert r["overall_status"] == "confirmed_break"
    assert any(
        f["status"] == "confirmed_break" and f["file"] == "web/Page.tsx"
        for f in r["findings"]
    )


def _setup_tool_repo(tmp_path: Path, user_after: str, extra_after: dict[str, str] | None = None):
    warm = tmp_path / "warm"
    cold_dir = tmp_path / "cold"
    cold_dir.mkdir(parents=True)
    files = {
        "backend/__init__.py": "",
        "backend/pkg/__init__.py": "",
        "backend/pkg/tool.py": "def tool(x: int) -> int:\n    return x\n",
        "backend/user.py": "from backend.pkg.tool import tool\n\ntool(1)\n",
    }
    if extra_after:
        for rel in extra_after:
            files[rel] = "from backend.pkg.tool import tool\n\ntool(1)\n"
    _init_repo(warm, files)
    ensure_graph_state(warm, persist_cache=True)
    (warm / "backend" / "pkg" / "tool.py").unlink()
    (warm / "backend" / "user.py").write_text(user_after, encoding="utf-8")
    if extra_after:
        for rel, content in extra_after.items():
            (warm / rel).write_text(content, encoding="utf-8")
    return _assert_parity(warm, cold_dir, "tool_order")


def test_removed_dependency_definition_order(tmp_path: Path) -> None:
    """Validate execution-order safety before declaring removed Python imports compatible."""
    # 1. Exact reported defect: module-level call before local definition
    r = _setup_tool_repo(tmp_path / "call_before_def", "tool(1)\ndef tool(x): pass\n")
    assert r["overall_status"] == "indeterminate"
    assert r["checked_scope_count"] == 0
    assert r["unknown_scope_count"] == 1
    assert any(
        f["file"] == "backend/user.py"
        and f["line"] == 1
        and f["status"] == "indeterminate"
        and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 2. Load reference before local definition
    r = _setup_tool_repo(tmp_path / "ref_before_def", "x = tool\ndef tool(x): pass\n")
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "reference_before_definition"
        for f in r["findings"]
    )

    # 3. Same-line semicolon call followed by statement before definition
    r = _setup_tool_repo(tmp_path / "semicolon", "tool(1); x = 2\ndef tool(x): pass\n")
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 4. Chained call expression before definition
    r = _setup_tool_repo(tmp_path / "chained_call", "tool(1)()\ndef tool(x): pass\n")
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 5. Valid local replacement preceding the call
    r = _setup_tool_repo(tmp_path / "valid_local", "def tool(x): pass\ntool(1)\n")
    assert r["overall_status"] == "compatible"
    assert r["findings"] == []
    assert r["checked_scope_count"] == 1

    # 6. Deferred function-body reference (not executed until called later)
    r = _setup_tool_repo(
        tmp_path / "deferred_fn",
        "def run():\n    return tool(1)\ndef tool(x): pass\n",
    )
    assert r["overall_status"] == "compatible"
    assert r["findings"] == []
    assert r["checked_scope_count"] == 1

    # 7. Deferred function called only after replacement definition
    r = _setup_tool_repo(
        tmp_path / "deferred_called_after",
        "def run():\n    return tool(1)\ndef tool(x): pass\nrun()\n",
    )
    assert r["overall_status"] == "compatible"
    assert r["findings"] == []

    # 8. Indirect module-level call to deferred function before replacement definition
    r = _setup_tool_repo(
        tmp_path / "indirect_before_def",
        "def run():\n    return tool(1)\nrun()\ndef tool(x): pass\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 3 and f["reason"] == "ambiguous_execution_order"
        for f in r["findings"]
    )

    # 9. Immediate evaluation in default argument expression
    r = _setup_tool_repo(
        tmp_path / "default_arg_eval",
        "def f(x=tool(1)):\n    return x\ndef tool(x): pass\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 10. Immediate evaluation in decorator expression
    r = _setup_tool_repo(
        tmp_path / "decorator_eval",
        "@tool\ndef f(): pass\ndef tool(x): pass\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "reference_before_definition"
        for f in r["findings"]
    )

    # 11. Self-referential default argument expression
    r = _setup_tool_repo(
        tmp_path / "self_default",
        "def tool(x=tool(1)): pass\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 12. Immediate evaluation inside class body before definition
    r = _setup_tool_repo(
        tmp_path / "class_body_eval",
        "class C:\n    val = tool(1)\ndef tool(x): pass\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 2 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 13. Conditional immediate call before definition
    r = _setup_tool_repo(
        tmp_path / "cond_call_before_def",
        "flag = True\nif flag:\n    tool(1)\ndef tool(x): pass\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 3 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 14. Conditional binding is ambiguous
    r = _setup_tool_repo(
        tmp_path / "cond_binding",
        "flag = True\nif flag:\n    def tool(x): pass\ntool(1)\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert any(f["reason"] == "ambiguous_definition" for f in r["findings"])

    # 15. Annotation evaluation without vs with `from __future__ import annotations`
    r_eager = _setup_tool_repo(
        tmp_path / "ann_eager",
        "def f(x: tool) -> None: pass\ndef tool(x): pass\n",
    )
    assert r_eager["overall_status"] == "indeterminate"
    assert any(
        f["line"] == 1 and f["reason"] == "reference_before_definition"
        for f in r_eager["findings"]
    )
    r_future = _setup_tool_repo(
        tmp_path / "ann_future",
        "from __future__ import annotations\ndef f(x: tool) -> None: pass\ndef tool(x): pass\n",
    )
    assert r_future["overall_status"] == "compatible"
    assert r_future["findings"] == []

    # 16. Mixed valid call after def + invalid call before def
    r = _setup_tool_repo(
        tmp_path / "mixed_calls",
        "tool(1)\ndef tool(x): pass\ntool(2)\n",
    )
    assert r["overall_status"] == "indeterminate"
    assert r["checked_scope_count"] == 0
    assert any(
        f["line"] == 1 and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )

    # 17. Mixed files: one valid replacement and one definition-order defect
    r = _setup_tool_repo(
        tmp_path / "mixed_files",
        "tool(1)\ndef tool(x): pass\n",
        extra_after={"backend/other.py": "def tool(x): pass\ntool(1)\n"},
    )
    assert r["overall_status"] == "indeterminate"
    assert r["checked_scope_count"] >= 1
    assert r["unknown_scope_count"] == 1
    assert any(
        f["file"] == "backend/user.py" and f["reason"] == "call_before_definition"
        for f in r["findings"]
    )


def test_removed_dependency_lambdas_transitive_and_aliases(tmp_path: Path) -> None:
    """Fix 7I: IIFEs, order-independent transitive helpers, and callable alias propagation."""
    def _check_indet(label: str, src: str, line: int, reason: str) -> None:
        rep = _setup_tool_repo(tmp_path / label, src)
        assert rep["overall_status"] == "indeterminate", f"{label}: {rep}"
        assert rep["checked_scope_count"] == 0, f"{label}: {rep}"
        assert rep["unknown_scope_count"] >= 1, f"{label}: {rep}"
        assert any(
            f["file"] == "backend/user.py"
            and f["line"] == line
            and f["status"] == "indeterminate"
            and f["reason"] == reason
            for f in rep["findings"]
        ), f"{label}: {rep}"

    def _check_compat(label: str, src: str) -> None:
        rep = _setup_tool_repo(tmp_path / label, src)
        assert rep["overall_status"] == "compatible", f"{label}: {rep}"
        assert rep["findings"] == [], f"{label}: {rep}"
        assert rep["checked_scope_count"] == 1, f"{label}: {rep}"

    # Case 1: immediately invoked lambda
    _check_indet(
        "iife_call", "(lambda: tool(1))()\ndef tool(x): pass\n", 1, "call_before_definition"
    )
    # IIFE with shadowed parameter stays compatible
    _check_compat(
        "iife_shadowed",
        "(lambda tool: tool(1))(lambda x: x)\ndef tool(x): pass\n",
    )
    # Deferred lambda invoked only after replacement definition stays compatible
    _check_compat(
        "deferred_lambda_after",
        "fn = lambda: tool(1)\ndef tool(x): pass\nfn()\n",
    )

    # Case 2: forward transitive helper dependency
    _check_indet(
        "fwd_transitive",
        "def outer(): return inner()\ndef inner(): return tool(1)\nouter()\ndef tool(x): pass\n",
        3,
        "ambiguous_execution_order",
    )
    # Reverse helper declaration order
    _check_indet(
        "rev_transitive",
        "def inner(): return tool(1)\ndef outer(): return inner()\nouter()\ndef tool(x): pass\n",
        3,
        "ambiguous_execution_order",
    )
    # Three-hop helper dependency
    _check_indet(
        "three_hop",
        (
            "def f1(): return f2()\n"
            "def f2(): return f3()\n"
            "def f3(): return tool(1)\n"
            "f1()\n"
            "def tool(x): pass\n"
        ),
        4,
        "ambiguous_execution_order",
    )
    # Mutual recursion with dependency on tool
    _check_indet(
        "mutual_rec_dep",
        (
            "def a(n): return b(n)\n"
            "def b(n): return a(n - 1) if n > 0 else tool(1)\n"
            "a(1)\n"
            "def tool(x): pass\n"
        ),
        3,
        "ambiguous_execution_order",
    )
    # Mutual recursion without dependency on tool stays compatible
    _check_compat(
        "mutual_rec_safe",
        (
            "def a(n): return b(n - 1) if n > 0 else 0\n"
            "def b(n): return a(n - 1) if n > 0 else 0\n"
            "a(1)\n"
            "def tool(x): pass\n"
        ),
    )

    # Case 3: direct callable alias propagation
    _check_indet(
        "direct_alias",
        "def run(): return tool(1)\nalias = run\nalias()\ndef tool(x): pass\n",
        3,
        "ambiguous_execution_order",
    )
    # Chained callable aliases
    _check_indet(
        "chained_alias",
        "def run(): return tool(1)\na = run\nb = a\nc = b\nc()\ndef tool(x): pass\n",
        5,
        "ambiguous_execution_order",
    )
    # Alias reassigned to independent safe function stays compatible
    _check_compat(
        "alias_reassigned_safe",
        (
            "def run(): return tool(1)\n"
            "def safe(): return 1\n"
            "alias = run\n"
            "alias = safe\n"
            "alias()\n"
            "def tool(x): pass\n"
        ),
    )
    # Alias and helper invoked only after tool is defined stay compatible
    _check_compat(
        "alias_called_after",
        "def run(): return tool(1)\nalias = run\ndef tool(x): pass\nalias()\n",
    )
    _check_compat(
        "helper_called_after",
        "def outer(): return inner()\ndef inner(): return tool(1)\ndef tool(x): pass\nouter()\n",
    )
    # Conditional callable alias
    _check_indet(
        "cond_alias",
        (
            "def run(): return tool(1)\n"
            "def safe(): return 1\n"
            "flag = True\n"
            "if flag:\n"
            "    alias = run\n"
            "else:\n"
            "    alias = safe\n"
            "alias()\n"
            "def tool(x): pass\n"
        ),
        8,
        "ambiguous_execution_order",
    )
    # Ambiguous overwrite of dep-reaching alias
    _check_indet(
        "ambig_alias_overwrite",
        (
            "def run(): return tool(1)\n"
            "alias = run\n"
            "alias = (lambda: 0)() or unknown_fn()\n"
            "alias()\n"
            "def tool(x): pass\n"
        ),
        4,
        "ambiguous_execution_order",
    )
    # Alias copy survives reassignment of original name
    _check_indet(
        "alias_copy_survives",
        (
            "def run(): return tool(1)\n"
            "def safe(): return 1\n"
            "a = run\n"
            "b = a\n"
            "a = safe\n"
            "b()\n"
            "def tool(x): pass\n"
        ),
        6,
        "ambiguous_execution_order",
    )
    # Merely referencing a helper without calling it does not flag execution
    _check_compat(
        "ref_only_no_call",
        "def run(): return tool(1)\ndef get_cb(): return run\nget_cb()\ndef tool(x): pass\n",
    )
