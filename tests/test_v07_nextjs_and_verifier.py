"""Tests for v0.7.0 Next.js extractor, blind spots, hub packing, and verifier checks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from blastradius.blast import _estimate_tokens
from blastradius.indexer import index_repo
from blastradius.resolver import resolve_references
from blastradius.server import (
    _graph_cache,
    run_get_blast_radius,
    run_get_symbol_context,
    run_verify_edit_impact,
)
from blastradius.verify_typecheck import (
    execute_cli_typecheck,
    parse_basedpyright_output,
    parse_tsc_output,
)


def test_nextjs_jsx_props_client_boundary_apiclient_rewrites_and_mocks(tmp_path: Path) -> None:
    """Verify JSX props, 'use client' violations, axios baseURL, rewrites, App Router & mocks."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='next_app'\n", encoding="utf-8")
    (tmp_path / "app" / "dashboard").mkdir(parents=True)
    (tmp_path / "components").mkdir()
    (tmp_path / "lib").mkdir()
    (tmp_path / "backend").mkdir()

    (tmp_path / "middleware.ts").write_text(
        "export function middleware() {\n  return null;\n}\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "layout.tsx").write_text(
        "export default function RootLayout({ children }: { children: unknown }) {\n"
        "  return <html><body>{children}</body></html>;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "db.ts").write_text(
        "import fs from 'fs';\nexport function readSecret() { return fs.readFileSync('x'); }\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "config.ts").write_text(
        "export const API_BASE = '/api/v1';\n",
        encoding="utf-8",
    )
    (tmp_path / "lib" / "apiClient.ts").write_text(
        "import axios from 'axios';\n"
        "import { API_BASE } from './config';\n"
        "const apiClient = axios.create({ baseURL: API_BASE });\n"
        "export default apiClient;\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "orders.py").write_text(
        "class App:\n"
        "    def post(self, p): return lambda f: f\n"
        "app = App()\n\n"
        "@app.post('/api/v1/orders')\n"
        "def create_order():\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    (tmp_path / "next.config.mjs").write_text(
        "export default {\n"
        "  async rewrites() {\n"
        "    return [{ source: '/proxy/:path*', destination: '/api/v1/:path*' }];\n"
        "  }\n"
        "};\n",
        encoding="utf-8",
    )
    (tmp_path / "components" / "SidebarIcon.tsx").write_text(
        "'use client';\n"
        "import { readSecret } from '../lib/db';\n"
        "export interface IconProps { name: string; size?: number }\n"
        "export function SidebarIcon({ name, size }: IconProps) {\n"
        "  void readSecret();\n"
        "  return <span data-icon={name} data-size={size} />;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "app" / "dashboard" / "page.tsx").write_text(
        "import { SidebarIcon } from '../../components/SidebarIcon';\n"
        "import apiClient from '../../lib/apiClient';\n"
        "export async function submitOrder() {\n"
        "  return apiClient.post('/orders');\n"
        "}\n"
        "export default function DashboardPage({ extra }: { extra: Record<string, string> }) {\n"
        "  return <SidebarIcon {...extra} name='home' size={16} />;\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "components" / "SidebarIcon.test.tsx").write_text(
        "import { vi } from 'vitest';\n"
        "vi.mock('./SidebarIcon');\n"
        "export function testIcon() { return true; }\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)

    # 1. JSX prop edges target Component#propName for typed component
    prop_edges = [
        (e.source_name, e.target_name, e.edge_type)
        for e in res.edges
        if e.edge_type == "jsx_prop"
    ]
    assert (
        "app.dashboard.page.DashboardPage",
        "components.SidebarIcon.SidebarIcon#name",
        "jsx_prop",
    ) in prop_edges

    # 2. Boundary violation detected ('use client' -> lib/db importing fs)
    assert any(
        bv.client_file == "components/SidebarIcon.tsx" and bv.server_file == "lib/db.ts"
        for bv in res.boundary_violations
    )

    # 3. Blast radius on SidebarIcon surfaces blind spot, boundary violation, and vi.mock test
    icon_blast = run_get_blast_radius("components/SidebarIcon.tsx", 4, repo_path=str(tmp_path))
    assert any(bv["server_file"] == "lib/db.ts" for bv in icon_blast["boundary_violations"])
    assert any(bs["kind"] == "jsx_prop_spread" for bs in icon_blast["blind_spots"])
    assert any(t["file"] == "components/SidebarIcon.test.tsx" for t in icon_blast["test_files"])

    # 4. get_symbol_context returns JSX props
    ctx = run_get_symbol_context("SidebarIcon", repo_path=str(tmp_path))
    assert set(ctx["definitions"][0]["jsx_props"]) == {"name", "size"}

    # 5. Editing backend/orders.py walks apiClient baseURL -> submitOrder!
    order_blast = run_get_blast_radius("backend/orders.py", 5, repo_path=str(tmp_path))
    assert any(
        a["file"] == "app/dashboard/page.tsx" and a["function"] == "submitOrder"
        for a in order_blast["affected"]
    )

    # 6. Editing app/layout.tsx or middleware.ts reaches app/dashboard/page.tsx
    lay_blast = run_get_blast_radius("app/layout.tsx", 1, repo_path=str(tmp_path))
    assert any(a["file"] == "app/dashboard/page.tsx" for a in lay_blast["affected"])
    mw_blast = run_get_blast_radius("middleware.ts", 1, repo_path=str(tmp_path))
    assert any(a["file"] == "app/dashboard/page.tsx" for a in mw_blast["affected"])


def test_python_and_ts_blind_spots_detected(tmp_path: Path) -> None:
    """Detect Python getattr/eval/importlib/kwargs/SQL/URL and TS any/dynamic/lazy/URL."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='blindspots'\n", encoding="utf-8")
    (tmp_path / "py_dyn.py").write_text(
        "import importlib\n"
        "import requests\n\n"
        "def run(obj, mod_name: str, url: str, cursor, uid: str, **kwargs):\n"
        "    fn = getattr(obj, 'save')\n"
        "    _ = eval('1+1')\n"
        "    m = importlib.import_module(mod_name)\n"
        "    cursor.execute(f'SELECT * FROM users WHERE id = {uid}')\n"
        "    requests.get(url)\n"
        "    return fn(**kwargs), m\n",
        encoding="utf-8",
    )
    (tmp_path / "ts_dyn.tsx").write_text(
        "import React from 'react';\n"
        "import dynamic from 'next/dynamic';\n"
        "const LazyBox = React.lazy(() => import('./Box'));\n"
        "const DynBox = dynamic(() => import('./Box'));\n"
        "export function renderDyn(x: any, modPath: string, url: string) {\n"
        "  const val = x as any;\n"
        "  void import(modPath);\n"
        "  void fetch(url);\n"
        "  return <LazyBox {...val} />;\n"
        "}\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    py_res = run_get_blast_radius("py_dyn.py", "4-10", repo_path=str(tmp_path))
    py_kinds = {b["kind"] for b in py_res["blind_spots"]}
    assert {
        "dynamic_attr",
        "dynamic_eval",
        "dynamic_import",
        "kwargs_passthrough",
        "raw_sql_interpolation",
        "computed_url",
    } <= py_kinds

    ts_res = run_get_blast_radius("ts_dyn.tsx", "5-10", repo_path=str(tmp_path))
    ts_kinds = {b["kind"] for b in ts_res["blind_spots"]}
    assert {
        "ts_any",
        "dynamic_import",
        "dynamic_lazy_component",
        "jsx_prop_spread",
        "computed_url",
    } <= ts_kinds


def test_hub_two_tier_packing_budget_and_migration_advisory(tmp_path: Path) -> None:
    """60+ callers pack Layer 1 first within max_tokens and emit Layer 2 module groups."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='hub'\n", encoding="utf-8")
    (tmp_path / "core.py").write_text("def shared_api(x: int) -> int:\n    return x\n", "utf-8")
    (tmp_path / "direct_a.py").write_text(
        "from core import shared_api\n\ndef direct_caller_a() -> int:\n    return shared_api(1)\n",
        encoding="utf-8",
    )
    (tmp_path / "direct_b.py").write_text(
        "from core import shared_api\n\ndef direct_caller_b() -> int:\n    return shared_api(2)\n",
        encoding="utf-8",
    )
    mod_dir = tmp_path / "routers"
    mod_dir.mkdir()
    for i in range(62):
        (mod_dir / f"r_{i:02d}.py").write_text(
            "from direct_a import direct_caller_a\n\n"
            f"def route_{i:02d}() -> int:\n    return direct_caller_a()\n",
            encoding="utf-8",
        )

    _graph_cache.clear()
    res = run_get_blast_radius(
        "core.py",
        1,
        repo_path=str(tmp_path),
        max_tokens=900,
    )
    assert res["truncated"] is True
    assert res["total_affected"] >= 64
    assert _estimate_tokens(res) <= 1300  # Packed core affected + layer_2_modules stay compact
    aff_fns = {a["function"] for a in res["affected"]}
    assert {"direct_caller_a", "direct_caller_b"} <= aff_fns
    assert res["layer_2_modules"]
    assert res["layer_2_modules"][0]["module"] == "routers"
    assert "migration_advisory" in res


def test_diff_containment_guard_catches_out_of_scope_navbar_rewrite(tmp_path: Path) -> None:
    """Modifying unrelated lines outside targeted component triggers containment warning."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='contain'\n", encoding="utf-8")
    lines = ["import React from 'react';", ""]
    lines.append("export function TopNav() {")
    for i in range(120):
        lines.append(f"  const navItem{i} = {i};")
    lines.append("  return <nav />;")
    lines.append("}")
    lines.append("")
    btn_start = len(lines) + 1
    lines.extend([
        "export function ThemeIconButton({ dark }: { dark: boolean }) {",
        "  return <button>{dark ? 'D' : 'L'}</button>;",
        "}",
        "",
    ])
    btn_end = btn_start + 2
    lines.append("export function FooterLinks() {")
    for i in range(180):
        lines.append(f"  const footerItem{i} = {i};")
    lines.append("  return <footer />;")
    lines.append("}")
    (tmp_path / "Navbar.tsx").write_text("\n".join(lines) + "\n", encoding="utf-8")

    _graph_cache.clear()
    blast = run_get_blast_radius("Navbar.tsx", btn_start, repo_path=str(tmp_path))
    assert blast["edit_scope"]["editable_line_span"] == [btn_start, btn_end]

    # Simulate agent rewriting 20 unrelated lines in TopNav + FooterLinks outside edit_scope
    hunk_lines = "".join(f"+  const navItem{i} = {i + 10};\n" for i in range(18))
    bad_diff = (
        "--- a/Navbar.tsx\n"
        "+++ b/Navbar.tsx\n"
        "@@ -4,18 +4,18 @@\n"
        f"{hunk_lines}"
        f"@@ -{btn_start},1 +{btn_start},1 @@\n"
        "+export function ThemeIconButton({ dark, size }: { dark: boolean; size: number }) {\n"
    )
    ver = run_verify_edit_impact(
        filepath="Navbar.tsx",
        modified_lines=btn_start,
        diff_text=bad_diff,
        repo_path=str(tmp_path),
        run_typecheck=False,
    )
    assert ver["diff_containment_warnings"]
    warn = ver["diff_containment_warnings"][0]
    assert warn["file"] == "Navbar.tsx"
    assert len(warn["out_of_scope_lines"]) >= 16
    assert "Navbar.TopNav" in warn["unrelated_symbols_touched"]


def test_ast_reconciliation_uses_pre_edit_snapshot_with_uncommitted_head(tmp_path: Path) -> None:
    """Catch undeclared signature change using pre-edit snapshot on a dirty working tree."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='reconcile'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "ci@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.name", "CI"],
        check=True,
        capture_output=True,
    )

    # Committed HEAD has signature v1: def compute(x: int) -> int
    (tmp_path / "core.py").write_text("def compute(x: int) -> int:\n    return x\n", "utf-8")
    (tmp_path / "mid.py").write_text(
        "from core import compute\n\ndef wrap(x: int) -> int:\n    return compute(x)\n",
        "utf-8",
    )
    (tmp_path / "leaf.py").write_text(
        "from mid import wrap\n\ndef run(x: int) -> int:\n    return wrap(x)\n",
        "utf-8",
    )
    (tmp_path / "deep.py").write_text(
        "from leaf import run\n\ndef outer(x: int) -> int:\n    return run(x)\n",
        "utf-8",
    )
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    # Uncommitted edit BEFORE query: compute is ALREADY (x: int, mode: str = 'a') in working tree!
    (tmp_path / "core.py").write_text(
        "def compute(x: int, mode: str = 'a') -> int:\n    return x\n",
        "utf-8",
    )
    _graph_cache.clear()
    # Agent queries lazily with internal_body (depth=2 -> misses deep.py at depth=3!)
    narrow = run_get_blast_radius(
        "core.py", 1, repo_path=str(tmp_path), change_type="internal_body"
    )
    assert not any(a["file"] == "deep.py" for a in narrow["affected"])

    # Agent breaks signature relative to pre-edit snapshot (adds required y: int)
    (tmp_path / "core.py").write_text(
        "def compute(x: int, mode: str, y: int) -> int:\n    return x + y\n",
        "utf-8",
    )
    diff_text = (
        "--- a/core.py\n"
        "+++ b/core.py\n"
        "@@ -1 +1 @@\n"
        "-def compute(x: int, mode: str = 'a') -> int:\n"
        "+def compute(x: int, mode: str, y: int) -> int:\n"
    )
    ver = run_verify_edit_impact(
        filepath="core.py",
        modified_lines=1,
        diff_text=diff_text,
        repo_path=str(tmp_path),
        run_typecheck=False,
    )
    assert ver["ast_change_classifications"][0]["source_basis"] == "pre_edit_snapshot"
    assert ver["ast_change_classifications"][0]["actual_change"] == "signature_changed"
    assert ver["change_type_mismatch_warnings"]
    assert "deep.py" in ver["reconciled_affected_files"]


def test_cli_typecheck_runner_mocked_and_graceful_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Parse mocked basedpyright + tsc diagnostics and gracefully skip when unavailable."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='tc'\n", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}\n', "utf-8")
    (tmp_path / "mod.py").write_text("def f(x: int) -> int:\n    return x\n", "utf-8")
    (tmp_path / "app.ts").write_text(
        "export function g(x: number): number { return x; }\n", "utf-8"
    )

    # 1. Unavailable tools -> graceful notes, no error
    monkeypatch.setattr("blastradius.verify_checks.shutil.which", lambda _name: None)
    _graph_cache.clear()
    skipped = run_verify_edit_impact(
        filepath="mod.py",
        modified_lines=1,
        diff_text="--- a/mod.py\n+++ b/mod.py\n@@ -2 +2 @@\n+    return x\n",
        repo_path=str(tmp_path),
        run_typecheck=True,
    )
    assert skipped["typecheck_diagnostics"] == []
    assert skipped["typecheck_status"] == "skipped"
    assert any("skipped Python typecheck" in n for n in skipped.get("typecheck_notes", []))

    # 2. Mocked basedpyright JSON + tsc text diagnostics
    def fake_which(name: str) -> str | None:
        if name in ("basedpyright", "tsc"):
            return f"/usr/bin/{name}"
        return None

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        exe = cmd[0]
        if "basedpyright" in exe:
            payload = {
                "generalDiagnostics": [
                    {
                        "file": str((tmp_path / "mod.py").resolve()),
                        "severity": "error",
                        "message": "Return type mismatch",
                        "range": {"start": {"line": 1, "character": 4}},
                    }
                ]
            }
            return SimpleNamespace(returncode=1, stdout=json.dumps(payload), stderr="")
        if "tsc" in exe:
            return SimpleNamespace(
                returncode=2,
                stdout=(
                    "app.ts(1,10): error TS2322: "
                    "Type 'string' is not assignable to 'number'.\n"
                ),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("blastradius.verify_checks.shutil.which", fake_which)
    monkeypatch.setattr("blastradius.verify_checks.subprocess.run", fake_run)

    diff_both = (
        "--- a/mod.py\n+++ b/mod.py\n@@ -2 +2 @@\n+    return x\n"
        "--- a/app.ts\n+++ b/app.ts\n@@ -1 +1 @@\n"
        "+export function g(x: number): number { return x; }\n"
    )
    res = run_verify_edit_impact(
        diff_text=diff_both,
        repo_path=str(tmp_path),
        run_typecheck=True,
    )
    tools_seen = {d["tool"] for d in res["typecheck_diagnostics"]}
    assert tools_seen == {"basedpyright", "tsc"}
    assert res["typecheck_status"] == "errors_found"
    assert res["typecheck_diagnostics"][0]["file"] in {"app.ts", "mod.py"}


def test_typecheck_parsers_handle_real_captured_samples() -> None:
    """Real captured basedpyright and tsc outputs parse accurately without binaries installed."""
    fixtures_root = Path(__file__).resolve().parent / "fixtures"
    repo_root = fixtures_root / "fullstack_rbac_repo"
    samples_dir = fixtures_root / "typecheck_samples"

    bp_raw = (samples_dir / "basedpyright_sample.json").read_text(encoding="utf-8")
    tsc_raw = (samples_dir / "tsc_sample.txt").read_text(encoding="utf-8")

    bp_diags = parse_basedpyright_output(
        bp_raw,
        repo_root,
        {"backend/app/routers/orders.py"},
    )
    assert len(bp_diags) == 13
    assert all(d["file"] == "backend/app/routers/orders.py" for d in bp_diags)
    assert all(d["tool"] == "basedpyright" for d in bp_diags)
    bp_errors = [d for d in bp_diags if d["severity"] == "error"]
    assert [(d["line"], "Literal" in d["message"]) for d in bp_errors] == [
        (18, True),
        (31, True),
    ]
    assert parse_basedpyright_output(bp_raw, repo_root, {"backend/app/deps.py"}) == []

    tsc_diags = parse_tsc_output(
        tsc_raw,
        repo_root,
        repo_root / "frontend",
        {"frontend/src/hooks/useAuth.ts"},
    )
    assert [(d["file"], d["line"], d["severity"], d["tool"]) for d in tsc_diags] == [
        ("frontend/src/hooks/useAuth.ts", 21, "error", "tsc"),
        ("frontend/src/hooks/useAuth.ts", 27, "error", "tsc"),
        ("frontend/src/hooks/useAuth.ts", 42, "error", "tsc"),
    ]
    assert tsc_diags[0]["message"].startswith("TS2322:")
    assert tsc_diags[2]["message"].startswith("TS2345:")

    def fake_which(name: str) -> str | None:
        return f"/fake/bin/{name}" if name in ("basedpyright", "tsc") else None

    def fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        exe = cmd[0]
        if "basedpyright" in exe:
            return SimpleNamespace(returncode=1, stdout=bp_raw, stderr="")
        if "tsc" in exe:
            return SimpleNamespace(returncode=2, stdout=tsc_raw, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    tc = execute_cli_typecheck(
        repo_root,
        {"backend/app/routers/orders.py", "frontend/src/hooks/useAuth.ts"},
        enabled=True,
        which_fn=fake_which,
        run_fn=fake_run,
    )
    assert tc.status == "errors_found"
    assert tc.failures == ()
    assert any("65 diagnostic(s) outside predicted or edited files" in n for n in tc.notes)
    assert len(tc.diagnostics) == 16
    assert {d["tool"] for d in tc.diagnostics} == {"basedpyright", "tsc"}


def test_typecheck_status_failures_unedited_errors_and_combination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinguish failed config/crash/timeout, unedited-only errors, edited errors, and combo."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='tc-status'\n", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true, "baseUrl": "."}}\n', encoding="utf-8"
    )
    (tmp_path / "mod.py").write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")
    (tmp_path / "app.ts").write_text(
        "export function g(x: number): number { return x; }\n", encoding="utf-8"
    )
    (tmp_path / "other.ts").write_text(
        "export function h(x: number): number { return x; }\n", encoding="utf-8"
    )
    diff_ts = "--- a/app.ts\n+++ b/app.ts\n@@ -1 +1 @@\n+export function g(x: number) {}\n"
    diff_both = (
        "--- a/mod.py\n+++ b/mod.py\n@@ -2 +2 @@\n+    return x\n"
        + diff_ts
    )

    # 1. Real tsc TS5102 baseUrl failure -> failed (in both typecheck_notes and warnings)
    monkeypatch.setattr(
        "blastradius.verify_checks.shutil.which",
        lambda n: f"/bin/{n}" if n == "tsc" else None,
    )
    monkeypatch.setattr(
        "blastradius.verify_checks.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=1,
            stdout=(
                "tsconfig.json(1,37): error TS5102: Option 'baseUrl' has been removed. "
                "Please remove it from your configuration.\n"
            ),
            stderr="",
        ),
    )
    _graph_cache.clear()
    ts5102 = run_verify_edit_impact(diff_text=diff_ts, repo_path=str(tmp_path), run_typecheck=True)
    assert ts5102["typecheck_status"] == "failed"
    assert ts5102["typecheck_diagnostics"] == []
    assert any("TS5102" in n for n in ts5102.get("typecheck_notes", []))
    assert any("TS5102" in w for w in ts5102.get("warnings", []))

    # 2. tsc stderr-only crash (returncode=2, zero parsed diagnostics) -> failed
    monkeypatch.setattr(
        "blastradius.verify_checks.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=2, stdout="", stderr="Fatal error: out of memory\n"
        ),
    )
    crash = run_verify_edit_impact(diff_text=diff_ts, repo_path=str(tmp_path), run_typecheck=True)
    assert crash["typecheck_status"] == "failed"
    assert any("exit code 2" in n for n in crash.get("typecheck_notes", []))
    assert any("exit code 2" in w for w in crash.get("warnings", []))

    # 3. basedpyright exit 3 (config error) -> failed
    monkeypatch.setattr(
        "blastradius.verify_checks.shutil.which",
        lambda n: f"/bin/{n}" if n == "basedpyright" else None,
    )
    monkeypatch.setattr(
        "blastradius.verify_checks.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=3,
            stdout='{"generalDiagnostics": []}',
            stderr="Config file pyrightconfig.json could not be parsed\n",
        ),
    )
    bp_cfg = run_verify_edit_impact(
        diff_text="--- a/mod.py\n+++ b/mod.py\n@@ -2 +2 @@\n+    return x\n",
        repo_path=str(tmp_path),
        run_typecheck=True,
    )
    assert bp_cfg["typecheck_status"] == "failed"
    assert any("exit code 3" in n for n in bp_cfg.get("typecheck_notes", []))
    assert any("exit code 3" in w for w in bp_cfg.get("warnings", []))

    # 4. Timeout -> failed
    def _timeout_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=20)

    monkeypatch.setattr("blastradius.verify_checks.subprocess.run", _timeout_run)
    timed_out = run_verify_edit_impact(
        diff_text="--- a/mod.py\n+++ b/mod.py\n@@ -2 +2 @@\n+    return x\n",
        repo_path=str(tmp_path),
        run_typecheck=True,
    )
    assert timed_out["typecheck_status"] == "failed"
    assert any("timed out" in n.lower() for n in timed_out.get("typecheck_notes", []))
    assert any("timed out" in w.lower() for w in timed_out.get("warnings", []))

    # 5. Ordinary tsc error in edited file (returncode=2) -> errors_found (NOT failed)
    monkeypatch.setattr(
        "blastradius.verify_checks.shutil.which",
        lambda n: f"/bin/{n}" if n == "tsc" else None,
    )
    monkeypatch.setattr(
        "blastradius.verify_checks.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=2,
            stdout=(
                "app.ts(1,10): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            ),
            stderr="",
        ),
    )
    ts_err = run_verify_edit_impact(diff_text=diff_ts, repo_path=str(tmp_path), run_typecheck=True)
    assert ts_err["typecheck_status"] == "errors_found"
    assert len(ts_err["typecheck_diagnostics"]) == 1
    assert not ts_err.get("warnings")

    # 6. Type errors in unedited files still fail the type check.
    monkeypatch.setattr(
        "blastradius.verify_checks.subprocess.run",
        lambda *_a, **_k: SimpleNamespace(
            returncode=2,
            stdout=(
                "other.ts(1,10): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            ),
            stderr="",
        ),
    )
    unedited_only = run_verify_edit_impact(
        diff_text=diff_ts, repo_path=str(tmp_path), run_typecheck=True
    )
    assert unedited_only["typecheck_status"] == "errors_found"
    assert unedited_only["typecheck_diagnostics"] == []
    outside = unedited_only["typecheck_outside_prediction_errors"]
    assert outside["count"] == 1
    assert outside["sample"][0]["file"] == "other.ts"
    assert outside["sample"][0]["code"] == "TS2322"
    assert not unedited_only.get("warnings")

    # 7. Multi-language combination: worst of failed > errors_found > passed
    monkeypatch.setattr(
        "blastradius.verify_checks.shutil.which",
        lambda n: f"/bin/{n}" if n in ("basedpyright", "tsc") else None,
    )

    def _combo_bp_err_tsc_fail(cmd: list[str], **_k: object) -> SimpleNamespace:
        if "basedpyright" in cmd[0]:
            return SimpleNamespace(
                returncode=1,
                stdout=json.dumps({
                    "generalDiagnostics": [{
                        "file": "mod.py",
                        "severity": "error",
                        "message": "Bad return",
                        "range": {"start": {"line": 1, "character": 4}},
                    }]
                }),
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="error TS18003: No inputs.\n", stderr="")

    monkeypatch.setattr("blastradius.verify_checks.subprocess.run", _combo_bp_err_tsc_fail)
    combo1 = run_verify_edit_impact(
        diff_text=diff_both, repo_path=str(tmp_path), run_typecheck=True
    )
    assert combo1["typecheck_status"] == "failed"
    assert any("TS18003" in w for w in combo1.get("warnings", []))

    def _combo_bp_ok_tsc_err(cmd: list[str], **_k: object) -> SimpleNamespace:
        if "basedpyright" in cmd[0]:
            return SimpleNamespace(returncode=0, stdout='{"generalDiagnostics": []}', stderr="")
        return SimpleNamespace(
            returncode=2,
            stdout="app.ts(1,10): error TS2322: Bad.\n",
            stderr="",
        )

    monkeypatch.setattr("blastradius.verify_checks.subprocess.run", _combo_bp_ok_tsc_err)
    combo2 = run_verify_edit_impact(
        diff_text=diff_both, repo_path=str(tmp_path), run_typecheck=True
    )
    assert combo2["typecheck_status"] == "errors_found"


def test_local_venv_node_modules_binary_resolution_and_cmd_shims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prefer repo-local .venv/node_modules binaries over PATH and wrap .cmd shims safely."""
    is_real_windows = sys.platform.startswith("win")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='local-bins'\n", encoding="utf-8")
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true}}\n', encoding="utf-8"
    )
    (tmp_path / "mod.py").write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")
    (tmp_path / "frontend" / "app.ts").write_text(
        "export const v: number = 'bad';\n", encoding="utf-8"
    )

    # 1. POSIX prefers .venv/bin and node_modules/.bin without cmd.exe wrapper
    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    posix_py = tmp_path / ".venv" / "bin" / "basedpyright"
    posix_py.write_text("", encoding="utf-8")
    (tmp_path / "frontend" / "node_modules" / ".bin").mkdir(parents=True)
    posix_tsc = tmp_path / "frontend" / "node_modules" / ".bin" / "tsc"
    posix_tsc.write_text("", encoding="utf-8")

    monkeypatch.setattr("blastradius.verify_typecheck.sys.platform", "linux")
    seen_cmds: list[tuple[list[str], object]] = []

    def _fake_run_posix(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        seen_cmds.append((cmd, kwargs.get("stdin")))
        if cmd[0] == str(posix_py):
            return SimpleNamespace(returncode=0, stdout='{"generalDiagnostics": []}', stderr="")
        return SimpleNamespace(
            returncode=2,
            stdout=(
                "app.ts(1,14): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            ),
            stderr="",
        )

    posix_res = execute_cli_typecheck(
        tmp_path,
        {"mod.py", "frontend/app.ts"},
        enabled=True,
        which_fn=lambda name: f"/global/bin/{name}",
        run_fn=_fake_run_posix,
    )
    assert posix_res.status == "errors_found"
    assert seen_cmds[0][0][0] == str(posix_py)
    assert seen_cmds[1][0][0] == str(posix_tsc)
    assert all(stdin_val == subprocess.DEVNULL for _, stdin_val in seen_cmds)

    # 2. Windows prefers .venv/Scripts/*.exe and node_modules/.bin/tsc.cmd and wraps .cmd
    (tmp_path / ".venv" / "Scripts").mkdir(parents=True)
    win_py = tmp_path / ".venv" / "Scripts" / "basedpyright.exe"
    win_py.write_text("", encoding="utf-8")
    win_tsc = tmp_path / "frontend" / "node_modules" / ".bin" / "tsc.cmd"
    if is_real_windows:
        win_tsc.write_text(
            "@echo off\n"
            "echo app.ts(1,14): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            "exit /b 2\n",
            encoding="utf-8",
        )
    else:
        win_tsc.write_text("", encoding="utf-8")

    monkeypatch.setattr("blastradius.verify_typecheck.sys.platform", "win32")
    win_seen: list[list[str]] = []

    def _fake_run_win(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        win_seen.append(cmd)
        if cmd[0] == str(win_py):
            return SimpleNamespace(returncode=0, stdout='{"generalDiagnostics": []}', stderr="")
        return SimpleNamespace(
            returncode=2,
            stdout=(
                "app.ts(1,14): error TS2322: Type 'string' is not assignable to type 'number'.\n"
            ),
            stderr="",
        )

    win_res = execute_cli_typecheck(
        tmp_path,
        {"mod.py", "frontend/app.ts"},
        enabled=True,
        which_fn=lambda name: rf"C:\Global\{name}.exe",
        run_fn=_fake_run_win,
    )
    assert win_res.status == "errors_found"
    assert win_seen[0][0] == str(win_py)
    assert win_seen[1][1:4] == ["/d", "/c", str(win_tsc)]

    if is_real_windows:
        real_ts = execute_cli_typecheck(
            tmp_path,
            {"frontend/app.ts"},
            enabled=True,
            which_fn=lambda _name: None,
            run_fn=subprocess.run,
        )
        assert real_ts.status == "errors_found"
        assert len(real_ts.diagnostics) == 1
        assert real_ts.diagnostics[0]["file"] == "frontend/app.ts"
