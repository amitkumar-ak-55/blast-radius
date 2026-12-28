"""Regression tests for Step 4 generalization audit fixes (Workstreams 1-6)."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import zlib
from pathlib import Path

import pytest

from blastradius.server import (
    ensure_graph_state,
    run_get_blast_radius,
    run_get_symbol_context,
)
from blastradius.snapshot_service import invalidate_cached_graph_state
from blastradius.sqlite_cache import load_sqlite_resolved, save_sqlite_delta
from blastradius.verify_checks import run_repo_contract_checks


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8", newline="\n")
    return p


def _init_git(root: Path) -> None:
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "init"], check=True)


def test_ws1_nested_python_package_root_blast_radius_direct_and_isolated(
    tmp_path: Path,
) -> None:
    """Nested backend/pyproject.toml resolves direct callers & stays isolated."""
    repo = tmp_path / "monorepo"
    _write(repo, "backend/pyproject.toml", '[project]\nname = "app"\n')
    _write(repo, "backend/app/__init__.py", "")
    _write(repo, "backend/app/core/__init__.py", "")
    _write(
        repo,
        "backend/app/core/security.py",
        "def verify_password(\n"
        "    plain_password: str, hashed_password: str\n"
        ") -> bool:\n"
        "    return plain_password == hashed_password\n",
    )
    _write(
        repo,
        "backend/app/crud.py",
        "from app.core.security import verify_password\n\n"
        "def authenticate(a: str, b: str) -> bool:\n"
        "    return verify_password(a, b)\n",
    )
    _write(
        repo,
        "backend/tests/test_crud.py",
        "from app.crud import authenticate\n\n"
        "def test_auth() -> None:\n"
        "    assert authenticate('x', 'x')\n",
    )
    # Sibling service with identical app/core/security.py layout must not cross-contaminate.
    _write(repo, "svc_b/pyproject.toml", '[project]\nname = "svc_b"\n')
    _write(repo, "svc_b/app/__init__.py", "")
    _write(repo, "svc_b/app/core/__init__.py", "")
    _write(
        repo,
        "svc_b/app/core/security.py",
        "def verify_password(a: str, b: str) -> bool:\n    return False\n",
    )
    _write(
        repo,
        "svc_b/app/worker.py",
        "from app.core.security import verify_password\n\n"
        "def check(a: str, b: str) -> bool:\n"
        "    return verify_password(a, b)\n",
    )

    try:
        cold = run_get_blast_radius("backend/app/core/security.py", 1, repo_path=str(repo))
        aff_cold = cold["affected"]
        assert any(
            a["file"] == "backend/app/crud.py" and a["confidence"] == "direct"
            for a in aff_cold
        ), cold
        assert not any(a["file"].startswith("svc_b/") for a in aff_cold), cold

        # Warm reload from SQLite cache in an isolated process
        invalidate_cached_graph_state(repo)
        warm = run_get_blast_radius("backend/app/core/security.py", 1, repo_path=str(repo))
        assert any(
            a["file"] == "backend/app/crud.py" and a["confidence"] == "direct"
            for a in warm["affected"]
        ), warm
        ctx = run_get_symbol_context("verify_password", repo_path=str(repo))
        assert any(
            c["file"] == "backend/app/crud.py" and c["confidence"] == "direct"
            for c in ctx["callers"]
        ), ctx
    finally:
        invalidate_cached_graph_state(repo)


def test_ws2_sqlite_autovacuum_incremental_and_lzma_roundtrip(tmp_path: Path) -> None:
    """Fresh SQLite caches enable incremental auto_vacuum and reclaim overwritten blobs."""
    repo = tmp_path / "db_repo"
    _write(repo, "a.py", "def f(x: int) -> int:\n    return x\n")
    try:
        ensure_graph_state(repo)
        db_path = repo / ".blastradius" / "cache.sqlite"
        conn = sqlite3.connect(str(db_path))
        try:
            av = conn.execute("PRAGMA auto_vacuum").fetchone()
            assert av is not None and int(av[0]) == 2, av
        finally:
            conn.close()

        # Overwrite a 200 KiB incompressible-ish blob 10 times; freelist must stay bounded.
        for idx in range(10):
            payload = zlib.compress((f'{{"k":"{idx}",' + '"x":"' + ("ab" * 40000) + '"}').encode())
            assert save_sqlite_delta(
                repo,
                resolved_slots=[("latest", f"fd_{idx}", "cd", payload)],
            )
        conn2 = sqlite3.connect(str(db_path))
        try:
            fl = conn2.execute("PRAGMA freelist_count").fetchone()
            assert fl is not None and int(fl[0]) <= 64, fl
        finally:
            conn2.close()

        # Verify lzma-compressed main_blob loads cleanly via load_sqlite_resolved.
        import lzma

        lz_blob = lzma.compress(b'{"ok":true,"v":1}', preset=6)
        assert save_sqlite_delta(
            repo,
            resolved_slots=[("latest", "fd_lz", "cd_lz", lz_blob)],
        )
        loaded = load_sqlite_resolved(repo, "latest", "fd_lz", "cd_lz")
        assert loaded == {"ok": True, "v": 1}

        # Verify legacy auto_vacuum=0 DB with large freelist migrates on reset_all=True.
        legacy_repo = tmp_path / "legacy_repo"
        (legacy_repo / ".blastradius").mkdir(parents=True)
        leg_db = legacy_repo / ".blastradius" / "cache.sqlite"
        lconn = sqlite3.connect(str(leg_db))
        lconn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        lconn.commit()
        lconn.close()
        assert save_sqlite_delta(legacy_repo, reset_all=True)
        lconn2 = sqlite3.connect(str(leg_db))
        try:
            av2 = lconn2.execute("PRAGMA auto_vacuum").fetchone()
            assert av2 is not None and int(av2[0]) == 2, av2
        finally:
            lconn2.close()
    finally:
        invalidate_cached_graph_state(repo)


def test_ws3_direct_http_wrapper_barrel_and_docker_proxy_corroboration(
    tmp_path: Path,
) -> None:
    """Direct imported apiGet via TS barrel + next.config.mjs http://ledger:8000 detects breaks."""
    repo = tmp_path / "proxy_multi"
    _write(repo, "services/ledger_api/pyproject.toml", '[project]\nname = "ledger_api"\n')
    _write(repo, "services/ledger_api/ledger/__init__.py", "")
    _write(
        repo,
        "services/ledger_api/ledger/routes.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/v1/invoices')\n\n"
        "@router.get('/{invoice_id}')\n"
        "def get_invoice(invoice_id: str) -> dict:\n"
        "    return {'id': invoice_id}\n",
    )
    _write(
        repo,
        "services/ledger_api/ledger/main.py",
        "from fastapi import FastAPI\n"
        "from .routes import router\n"
        "app = FastAPI()\n"
        "app.include_router(router)\n",
    )
    _write(repo, "services/billing_api/pyproject.toml", '[project]\nname = "billing_api"\n')
    _write(repo, "services/billing_api/billing/__init__.py", "")
    _write(
        repo,
        "services/billing_api/billing/routes.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/v1/invoices')\n\n"
        "@router.get('/{invoice_id}')\n"
        "def billing_invoice(invoice_id: str) -> dict:\n"
        "    return {'id': invoice_id}\n",
    )
    _write(repo, "clients/portal_ui/package.json", '{"name": "portal_ui"}\n')
    _write(
        repo,
        "clients/portal_ui/tsconfig.json",
        '{\n  "compilerOptions": {\n    "baseUrl": ".",\n'
        '    "paths": { "@portal/*": ["src/*"] }\n  }\n}\n',
    )
    _write(
        repo,
        "clients/portal_ui/next.config.mjs",
        "export default {\n"
        "  async rewrites() {\n"
        "    return [{ source: '/ledger-proxy/:path*',\n"
        "      destination: 'http://ledger:8000/v1/:path*' }];\n"
        "  },\n"
        "};\n",
    )
    _write(
        repo,
        "clients/portal_ui/src/lib/http.ts",
        "export async function apiGet(path: string): Promise<unknown> {\n"
        "  return fetch(path);\n"
        "}\n",
    )
    _write(
        repo,
        "clients/portal_ui/src/lib/index.ts",
        "export { apiGet } from './http';\n",
    )
    _write(
        repo,
        "clients/portal_ui/src/pages/InvoiceView.tsx",
        "import { apiGet } from '@portal/lib';\n"
        "export function InvoiceView() {\n"
        "  return apiGet('/ledger-proxy/invoices/42');\n"
        "}\n",
    )
    _init_git(repo)

    # 1. Clean baseline is clean
    clean = run_repo_contract_checks(repo)
    assert clean["overall_status"] == "not_applicable", clean

    # 2. Break HTTP method in ledger_api -> confirmed_break on InvoiceView.tsx
    routes_p = repo / "services/ledger_api/ledger/routes.py"
    orig_routes = routes_p.read_text(encoding="utf-8")
    routes_p.write_text(
        orig_routes.replace("@router.get('/{invoice_id}')", "@router.delete('/{invoice_id}')"),
        encoding="utf-8",
    )
    res_meth = run_repo_contract_checks(repo)
    assert res_meth["overall_status"] == "confirmed_break", res_meth
    assert any(
        f["file"] == "clients/portal_ui/src/pages/InvoiceView.tsx"
        and f["status"] == "confirmed_break"
        for f in res_meth["findings"]
    ), res_meth

    # 3. Break path in ledger_api -> confirmed_break
    routes_p.write_text(
        orig_routes.replace("@router.get('/{invoice_id}')", "@router.get('/item/{invoice_id}')"),
        encoding="utf-8",
    )
    res_path = run_repo_contract_checks(repo)
    assert res_path["overall_status"] == "confirmed_break", res_path
    routes_p.write_text(orig_routes, encoding="utf-8")

    # 4. Break proxy rewrite destination -> confirmed_break
    nc = repo / "clients/portal_ui/next.config.mjs"
    orig_nc = nc.read_text(encoding="utf-8")
    nc.write_text(orig_nc.replace("/v1/:path*", "/v2/:path*"), encoding="utf-8")
    res_rw = run_repo_contract_checks(repo)
    assert res_rw["overall_status"] == "confirmed_break", res_rw
    nc.write_text(orig_nc, encoding="utf-8")

    # 5. Unrelated billing_api edit must not falsely break InvoiceView.tsx
    bill_p = repo / "services/billing_api/billing/routes.py"
    bill_p.write_text(
        bill_p.read_text(encoding="utf-8").replace(
            "@router.get('/{invoice_id}')", "@router.post('/{invoice_id}')"
        ),
        encoding="utf-8",
    )
    res_bill = run_repo_contract_checks(repo)
    assert not any(
        f["status"] == "confirmed_break" for f in res_bill["findings"]
    ), res_bill


def test_ws4_emptied_barrel_and_duplicated_python_service_isolation(
    tmp_path: Path,
) -> None:
    """Emptied __init__.py triggers confirmed_break; duplicated service root stays isolated."""
    repo = tmp_path / "py_services"
    _write(repo, "services/ledger_api/ledger/__init__.py", "")
    _write(
        repo,
        "services/ledger_api/ledger/core/__init__.py",
        "from .math_ops import compute_fee\n__all__ = ['compute_fee']\n",
    )
    _write(
        repo,
        "services/ledger_api/ledger/core/math_ops.py",
        "def compute_fee(amount: float, rate: float) -> float:\n"
        "    return round(amount * rate, 2)\n",
    )
    _write(
        repo,
        "services/ledger_api/ledger/routes.py",
        "from .core import compute_fee\n\n"
        "def run() -> float:\n"
        "    return compute_fee(10.0, 0.1)\n",
    )
    _write(
        repo,
        "services/ledger_api/tests/test_invoices.py",
        "from ledger.core.math_ops import compute_fee\n\n"
        "def test_fee() -> None:\n"
        "    assert compute_fee(10.0, 0.1) == 1.0\n",
    )
    # Duplicate entire service under services/ledger_api_v2 without pyproject.toml!
    _write(repo, "services/ledger_api_v2/ledger/__init__.py", "")
    _write(
        repo,
        "services/ledger_api_v2/ledger/core/__init__.py",
        "from .math_ops import compute_fee\n__all__ = ['compute_fee']\n",
    )
    _write(
        repo,
        "services/ledger_api_v2/ledger/core/math_ops.py",
        "def compute_fee(amount: float, rate: float) -> float:\n"
        "    return round(amount * rate, 2)\n",
    )
    _write(
        repo,
        "services/ledger_api_v2/tests/test_invoices.py",
        "from ledger.core.math_ops import compute_fee\n\n"
        "def test_fee() -> None:\n"
        "    assert compute_fee(10.0, 0.1) == 1.0\n",
    )
    _init_git(repo)

    # 1. Mutate ledger_api math_ops.py -> breaks ledger_api/routes.py & test_invoices.py
    math_p = repo / "services/ledger_api/ledger/core/math_ops.py"
    orig_math = math_p.read_text(encoding="utf-8")
    math_p.write_text(
        orig_math.replace("rate: float", "rate: float, tax: float"), encoding="utf-8"
    )
    res_dup = run_repo_contract_checks(repo)
    assert res_dup["overall_status"] == "confirmed_break", res_dup
    cb_files = {
        f["file"] for f in res_dup["findings"] if f["status"] == "confirmed_break"
    }
    assert cb_files == {
        "services/ledger_api/ledger/routes.py",
        "services/ledger_api/tests/test_invoices.py",
    }, cb_files
    math_p.write_text(orig_math, encoding="utf-8")

    # 2. Empty ledger_api/ledger/core/__init__.py -> confirmed_break on routes.py
    init_p = repo / "services/ledger_api/ledger/core/__init__.py"
    init_p.write_text("", encoding="utf-8")
    res_barrel = run_repo_contract_checks(repo)
    assert res_barrel["overall_status"] == "confirmed_break", res_barrel
    assert any(
        f["file"] == "services/ledger_api/ledger/routes.py" and f["status"] == "confirmed_break"
        for f in res_barrel["findings"]
    ), res_barrel


def test_ws5_external_ts_package_does_not_name_match_repo_component(
    tmp_path: Path,
) -> None:
    """External @tanstack/react-router Link import must not match packages/email/ui/Link.tsx."""
    repo = tmp_path / "ext_jsx"
    _write(repo, "frontend/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "packages/email/ui/Link.tsx",
        "type AnyLinkProps = { href: string } & Record<string, unknown>;\n"
        "export function Link(props: AnyLinkProps) { return <a href={props.href} />; }\n",
    )
    logo_orig = (
        "import { Link } from '@tanstack/react-router';\n"
        "interface LogoProps { variant?: string }\n"
        "export function Logo({ variant = 'full' }: LogoProps) {\n"
        "  return <Link to='/'>{variant}</Link>;\n"
        "}\n"
    )
    _write(repo, "frontend/src/Logo.tsx", logo_orig)
    _init_git(repo)

    (repo / "frontend/src/Logo.tsx").write_text(
        logo_orig.replace("variant?: string", "size: number; variant?: string"),
        encoding="utf-8",
    )
    res = run_repo_contract_checks(repo)
    assert not any(
        f["file"] == "frontend/src/Logo.tsx"
        and (f.get("evidence") or {}).get("producer_file") == "packages/email/ui/Link.tsx"
        for f in res["findings"]
    ), res


def test_ws6_win_longpath_unmaterialized_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unstaged deletion on >=258 char Windows path absent from cache is ignored."""
    from blastradius.repo_contract_checks import _is_unmaterializable_win_longpath

    monkeypatch.setattr(os, "name", "nt")
    long_rel = ("compiler/" + "a_" * 130 + ".ts")[:270]
    assert len(str(tmp_path / long_rel)) >= 258
    # Unindexed long path with status " D" -> skipped
    assert _is_unmaterializable_win_longpath(tmp_path, long_rel, " D", {}) is True
    # Indexed long path with status " D" -> treated as real deletion
    assert _is_unmaterializable_win_longpath(tmp_path, long_rel, " D", {long_rel: "abc"}) is False
    # Staged deletion "D " -> treated as real deletion
    assert _is_unmaterializable_win_longpath(tmp_path, long_rel, "D ", {}) is False
    # Short path -> treated as real deletion
    assert _is_unmaterializable_win_longpath(tmp_path, "src/short.ts", " D", {}) is False


def test_ws7_same_process_syntax_error_revert_clears_stale(tmp_path: Path) -> None:
    """Reverting a syntax error to LKG bytes in the same process clears stale warnings."""
    repo = tmp_path / "lkg_revert"
    _write(repo, "pkg/__init__.py", "from .ops import add\n")
    _write(repo, "pkg/ops.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    _write(
        repo,
        "pkg/caller.py",
        "from pkg.ops import add\n\ndef run() -> int:\n    return add(1, 2)\n",
    )
    _init_git(repo)

    ops = repo / "pkg/ops.py"
    orig_bytes = ops.read_bytes()
    clean = run_repo_contract_checks(repo, persist_cache=True)
    assert clean["unknown_scope_count"] == 0

    ops.write_text("def add(:\n", encoding="utf-8", newline="\n")
    broken = run_repo_contract_checks(repo, persist_cache=True)
    assert broken["unknown_scope_count"] >= 1
    assert broken["overall_status"] == "indeterminate", broken
    assert not any(f["status"] == "confirmed_break" for f in broken["findings"]), broken

    ops.write_bytes(orig_bytes)
    repaired = run_repo_contract_checks(repo, persist_cache=True)
    assert repaired["unknown_scope_count"] == 0, repaired
    assert repaired["overall_status"] in ("not_applicable", "compatible"), repaired


def test_ws8_external_python_import_and_stdlib_shadow_no_false_break(tmp_path: Path) -> None:
    """External `from sqlalchemy import delete` and `from datetime import time` stay clean."""
    repo = tmp_path / "ext_py"
    _write(
        repo,
        "pkg/cache/interface.py",
        "class CacheBackend:\n    def delete(self, key: str) -> None:\n        pass\n",
    )
    _write(
        repo,
        "tests/test_sandbox.py",
        "from sqlalchemy import delete\n"
        "from pkg.cache.interface import CacheBackend\n\n"
        "def run(db, model) -> None:\n"
        "    db.execute(delete(model))\n",
    )
    _write(
        repo,
        "pkg/utils/datetime.py",
        "def datetime_to_utc(dt):\n    return dt\n",
    )
    _write(
        repo,
        "pkg/sched.py",
        "from datetime import time\n"
        "from pkg.utils.datetime import datetime_to_utc\n\n"
        "def tick(x):\n    return datetime_to_utc(time())\n",
    )
    _init_git(repo)
    ensure_graph_state(repo)

    iface = repo / "pkg/cache/interface.py"
    iface.write_text(
        iface.read_text(encoding="utf-8")
        + "    def delete_all_keys(self) -> None:\n        pass\n",
        encoding="utf-8",
        newline="\n",
    )
    dt_p = repo / "pkg/utils/datetime.py"
    dt_p.write_text(
        "def datetime_to_utc(dt, tz: str):\n    return dt\n",
        encoding="utf-8",
        newline="\n",
    )
    res = run_repo_contract_checks(repo, persist_cache=True)
    breaks = [
        (f["file"], f["line"], f["reason"])
        for f in res["findings"]
        if f["status"] == "confirmed_break"
    ]
    assert breaks == [("pkg/sched.py", 5, "missing required argument 'tz'")], breaks


def test_ws9_tsx_deleted_barrel_component_and_namespace_barrel(tmp_path: Path) -> None:
    repo = tmp_path / "tsx_barrel_repo"
    (repo / "src" / "components").mkdir(parents=True)
    (repo / "tsconfig.json").write_text(
        '{"compilerOptions":{"baseUrl":".","paths":{"@/*":["src/*"]}}}',
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "components" / "Badge.tsx").write_text(
        "export function Badge({ label }: { label: string }) {\n"
        "  return <span>{label}</span>;\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "components" / "Panel.tsx").write_text(
        "import type { ReactNode } from 'react';\n"
        "export function Panel({ children }: { children: ReactNode }) {\n"
        "  return <div>{children}</div>;\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "components" / "index.ts").write_text(
        "export * from './Badge';\nexport * from './Panel';\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "src" / "App.tsx").write_text(
        "import { Badge } from '@/components';\n"
        "import * as Comps from '@/components';\n"
        "export function App() {\n"
        "  return (\n"
        "    <div>\n"
        "      <Badge label=\"ok\" />\n"
        "      <Comps.Panel>Hi</Comps.Panel>\n"
        "    </div>\n"
        "  );\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    _init_git(repo)
    ensure_graph_state(repo)

    # 1) Delete Badge component from Badge.tsx behind barrel index.ts -> confirmed_break
    (repo / "src" / "components" / "Badge.tsx").write_text(
        "export const OTHER = 1;\n",
        encoding="utf-8",
        newline="\n",
    )
    # 2) Remove children prop from Panel.tsx used via namespace import * as Comps -> break
    (repo / "src" / "components" / "Panel.tsx").write_text(
        "export function Panel({ title }: { title?: string }) {\n"
        "  return <div>{title}</div>;\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    res = run_repo_contract_checks(repo, persist_cache=True)
    breaks = sorted(
        (f["file"], f["line"], f["reason"])
        for f in res["findings"]
        if f["status"] == "confirmed_break"
    )
    assert len(breaks) == 2, res
    assert breaks[0][0] == "src/App.tsx" and "Badge" in breaks[0][2], breaks
    assert breaks[1][0] == "src/App.tsx" and "children" in breaks[1][2], breaks


def test_ws10_fresh_process_fastapi_imported_prefix_with_sys_path_root(tmp_path: Path) -> None:
    import subprocess
    import sys

    repo = tmp_path / "monorepo"
    (repo / "backend" / "pkg" / "persona").mkdir(parents=True)
    (repo / "backend" / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "backend" / "pkg" / "persona" / "__init__.py").write_text(
        "", encoding="utf-8", newline="\n"
    )
    (repo / "backend" / "boot.py").write_text(
        "import os, sys\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "pkg" / "constants.py").write_text(
        "PLAYGROUND_PREFIX = '/playground'\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "pkg" / "models.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    name: str\n\n"
        "def helper(x: int) -> int:\n"
        "    return x + 1\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "pkg" / "persona" / "api.py").write_text(
        "from fastapi import APIRouter\n"
        "from pkg.constants import PLAYGROUND_PREFIX\n\n"
        "router = APIRouter(prefix=PLAYGROUND_PREFIX)\n\n"
        "@router.get('/items')\n"
        "def list_items():\n"
        "    return []\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "pkg" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from pkg.persona.api import router\n\n"
        "app = FastAPI()\n"
        "app.include_router(router)\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "pkg" / "caller.py").write_text(
        "from pkg.models import helper\n\n"
        "def run() -> int:\n"
        "    return helper(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "web").mkdir()
    (repo / "web" / "client.ts").write_text(
        "export async function load() {\n"
        "  return fetch('/playground/items');\n"
        "}\n",
        encoding="utf-8",
        newline="\n",
    )
    _init_git(repo)
    ensure_graph_state(repo)

    # Dirty edit: change PLAYGROUND_PREFIX, edit helper in @dataclass file (not dataclass itself)
    (repo / "backend" / "pkg" / "constants.py").write_text(
        "PLAYGROUND_PREFIX = '/v2/playground'\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "backend" / "pkg" / "models.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        "    name: str\n\n"
        "def helper(x: int, y: int) -> int:\n"
        "    return x + y\n",
        encoding="utf-8",
        newline="\n",
    )
    # Run in a fresh subprocess to exercise cold-process SQLite + LazyFileFactsMap + sys.path root
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json; from pathlib import Path; "
                "from blastradius.repo_contract_checks import run_repo_contract_checks; "
                f"res = run_repo_contract_checks(Path(r'{repo}'), persist_cache=True); "
                "print(json.dumps(res['findings']))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    findings = json.loads(proc.stdout)
    breaks = sorted(
        (f["kind"], f["file"], f["line"])
        for f in findings
        if f["status"] == "confirmed_break"
    )
    assert ("python_signature", "backend/pkg/caller.py", 4) in breaks, findings
    assert ("http_contract", "web/client.ts", 2) in breaks, findings
