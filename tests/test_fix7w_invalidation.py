"""Permanent regression tests for Fix 7W (clean revert restoration and surface checks)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import blastradius.resolver as resolver_mod
from blastradius.blast import compute_blast_radius
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state
from blastradius.verify_checks import run_repo_contract_checks


def _git_init_commit(rp: Path) -> None:
    subprocess.run(["git", "-C", str(rp), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(rp), "config", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "-C", str(rp), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(rp), "add", "."], check=True)
    subprocess.run(["git", "-C", str(rp), "commit", "-q", "-m", "init"], check=True)


def test_7wa_clean_revert_after_dockerfile_and_proxy_reuses_head_snapshot(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "a.py").write_text(
        "def fn(x: int) -> int:\n    return x\n", encoding="utf-8"
    )
    (tmp_path / "pkg" / "b.py").write_text(
        "from pkg.a import fn\n\ndef run() -> int:\n    return fn(1)\n", encoding="utf-8"
    )
    df = tmp_path / "Dockerfile"
    orig_df = "FROM python:3.12\nWORKDIR /app\n"
    df.write_text(orig_df, encoding="utf-8")
    _git_init_commit(tmp_path)

    ensure_graph_state(tmp_path)

    # Global config invalidation triggers full resolve
    df.write_text(orig_df + "EXPOSE 9000\n", encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    ensure_graph_state(tmp_path)

    # Clean revert must hit clean_head without calling resolve_references
    df.write_text(orig_df, encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    with patch.object(
        resolver_mod, "resolve_references", side_effect=AssertionError("must not full resolve")
    ):
        g_rev, _, _ = ensure_graph_state(tmp_path)
    res = compute_blast_radius("pkg/a.py", "1", g_rev, repo_root=tmp_path)
    assert [(a["file"], a["confidence"]) for a in res["affected"]] == [("pkg/b.py", "direct")]


def test_7wc_same_length_restored_mtime_and_n_minus_1_detection(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    prod = tmp_path / "pkg" / "api.py"
    orig_prod = "def call(a: int) -> int:\n    return a\n"
    prod.write_text(orig_prod, encoding="utf-8")
    for idx in range(5):
        (tmp_path / "pkg" / f"c{idx}.py").write_text(
            f"from pkg.api import call\n\ndef f{idx}() -> int:\n    return call({idx})\n",
            encoding="utf-8",
        )
    _git_init_commit(tmp_path)
    ensure_graph_state(tmp_path)

    # Mutate producer and repair 4 of 5 consumers (N-1)
    prod.write_text("def call(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    for idx in range(4):
        (tmp_path / "pkg" / f"c{idx}.py").write_text(
            f"from pkg.api import call\n\ndef f{idx}() -> int:\n    return call({idx}, 1)\n",
            encoding="utf-8",
        )
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    breaks = [(f["file"], f["line"]) for f in res["findings"] if f["status"] == "confirmed_break"]
    assert breaks == [("pkg/c4.py", 4)]

    # Same-length edit with restored mtime on c4.py
    c4 = tmp_path / "pkg" / "c4.py"
    st = c4.stat()
    c4.write_text(
        "from pkg.api import call\n\ndef f4() -> int:\n    return call(4, 2)\n",
        encoding="utf-8",
    )
    os.utime(c4, ns=(st.st_atime_ns, st.st_mtime_ns))
    res_fixed = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert [f for f in res_fixed["findings"] if f["status"] == "confirmed_break"] == []


def test_7w_raw_edge_loader_parity_with_full_resolution(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    prod = tmp_path / "pkg" / "prod.py"
    prod.write_text("def fn(a: int) -> int:\n    return a\n", encoding="utf-8")
    (tmp_path / "pkg" / "cons.py").write_text(
        "from pkg.prod import fn\n\ndef go() -> int:\n    return fn(1)\n", encoding="utf-8"
    )
    (tmp_path / "pkg" / "unrelated.py").write_text(
        "def caller(obj) -> int:\n    return obj.fn(1)\n", encoding="utf-8"
    )
    _git_init_commit(tmp_path)
    ensure_graph_state(tmp_path)

    prod.write_text("def fn(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    warm = run_repo_contract_checks(tmp_path, persist_cache=True)
    cold = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert warm == cold


def test_7w_tsx_barrel_two_hop_excludes_unrelated_name_match(tmp_path: Path) -> None:
    from blastradius.contract_scope_index import collect_contract_candidate_files
    from blastradius.indexer import index_repo
    from blastradius.resolver import resolve_references

    (tmp_path / "src" / "ui").mkdir(parents=True)
    (tmp_path / "src" / "pages").mkdir(parents=True)
    (tmp_path / "src" / "ui" / "Button.tsx").write_text(
        "export function Widget(props: { label: string }) { return <div />; }\n", encoding="utf-8"
    )
    (tmp_path / "src" / "ui" / "index.ts").write_text(
        'export { Widget } from "./Button";\n', encoding="utf-8"
    )
    (tmp_path / "src" / "pages" / "App.tsx").write_text(
        'import { Widget } from "../ui";\n'
        'export function App() { return <Widget label="x" />; }\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "pages" / "Other.tsx").write_text(
        "export function Widget() { return <span />; }\n"
        "export function useIt() { return Widget(); }\n",
        encoding="utf-8",
    )
    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    cands = collect_contract_candidate_files(
        {"src/ui/Button.tsx"},
        {"src/ui/Button.tsx": ""},
        res,
        res,
        set(facts),
        curr_facts=facts,
    )
    assert "src/ui/index.ts" in cands
    assert "src/pages/App.tsx" in cands


def test_7w_relative_repo_root_and_dirty_sqlite_use_graphless_path(
    tmp_path: Path, monkeypatch: object
) -> None:
    """Relative Path('.') and prior dirty ensure_graph_state keep graphless parity."""
    from _pytest.monkeypatch import MonkeyPatch

    from blastradius.incremental_check import prepare_graphless_check_state
    from blastradius.repo_contract_checks import _load_git_head_source

    assert isinstance(monkeypatch, MonkeyPatch)
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    prod = tmp_path / "pkg" / "a.py"
    prod.write_text("def fn(x: int) -> int:\n    return x\n", encoding="utf-8")
    (tmp_path / "pkg" / "b.py").write_text(
        "from pkg.a import fn\n\ndef run() -> int:\n    return fn(1)\n", encoding="utf-8"
    )
    _git_init_commit(tmp_path)
    ensure_graph_state(tmp_path)

    prod.write_text("def fn(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
    # Write dirty file_facts row to SQLite first, simulating prior get_blast_radius call.
    ensure_graph_state(tmp_path)

    monkeypatch.chdir(tmp_path)
    gl = prepare_graphless_check_state(Path("."), set(), _load_git_head_source, persist_cache=True)
    assert gl is not None
    warm = run_repo_contract_checks(Path("."), persist_cache=True)
    cold = run_repo_contract_checks(Path("."), persist_cache=False)
    assert warm == cold
    breaks = [
        (f["file"], f["line"]) for f in warm["findings"] if f["status"] == "confirmed_break"
    ]
    assert breaks == [("pkg/b.py", 4)]


def test_7w_ts_outgoing_fast_path_and_aliased_mount_helper(tmp_path: Path) -> None:
    """TS client-only HTTP edit and aliased FastAPI mount helpers preserve cold parity."""
    (tmp_path / "backend").mkdir()
    (tmp_path / "web" / "src").mkdir(parents=True)
    (tmp_path / "web" / "package.json").write_text('{"name":"web"}', encoding="utf-8")
    (tmp_path / "backend" / "helpers.py").write_text(
        "from fastapi import APIRouter\n"
        "def attach(parent: APIRouter, child: APIRouter) -> None:\n"
        "    parent.include_router(child, prefix='/v1')\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "sub.py").write_text(
        "from fastapi import APIRouter\n"
        "sub = APIRouter()\n"
        "@sub.get('/ping')\n"
        "def ping():\n    return {}\n",
        encoding="utf-8",
    )
    app = tmp_path / "backend" / "main.py"
    app.write_text(
        "from fastapi import FastAPI\n"
        "from backend.helpers import attach as mount_sub\n"
        "from backend.sub import sub\n"
        "app = FastAPI()\n"
        "mount_sub(app, sub)\n",
        encoding="utf-8",
    )
    hook = tmp_path / "web" / "src" / "hook.ts"
    hook.write_text(
        "export async function ping() { return fetch('/v1/ping'); }\n", encoding="utf-8"
    )
    _git_init_commit(tmp_path)
    ensure_graph_state(tmp_path)

    hook.write_text(
        "export async function ping() { return fetch('/v1/ping'); }\n"
        "export async function dyn(m: string) { return fetch('/v1/ping', { method: m }); }\n",
        encoding="utf-8",
    )
    warm = run_repo_contract_checks(tmp_path, persist_cache=True)
    cold = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert warm == cold
    assert [f for f in warm["findings"] if f["status"] == "confirmed_break"] == []


def test_7wb_scoped_dockerfile_tsconfig_proxy_invalidation(tmp_path: Path) -> None:
    """Dockerfile skips full resolve; tsconfig & catch-all proxy keep cold parity."""
    import json
    from unittest.mock import patch

    import blastradius.extractors.fastapi_resolver as fa_mod

    (tmp_path / "backend").mkdir()
    (tmp_path / "web" / "src" / "a").mkdir(parents=True)
    (tmp_path / "web" / "src" / "b").mkdir(parents=True)
    (tmp_path / "web" / "src" / "app" / "api" / "[...path]").mkdir(parents=True)
    (tmp_path / "backend" / "app.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n"
        "@app.get('/ping')\ndef ping():\n    return {}\n",
        encoding="utf-8",
    )
    df = tmp_path / "backend" / "Dockerfile"
    orig_df = "FROM python:3.12\nEXPOSE 8080\n"
    df.write_text(orig_df, encoding="utf-8")
    (tmp_path / "web" / "package.json").write_text('{"name":"web"}', encoding="utf-8")
    cfg = tmp_path / "web" / "tsconfig.json"
    cfg_a = {"compilerOptions": {"baseUrl": ".", "paths": {"@s/*": ["src/a/*"]}}}
    cfg_b = {"compilerOptions": {"baseUrl": ".", "paths": {"@s/*": ["src/b/*"]}}}
    cfg.write_text(json.dumps(cfg_a), encoding="utf-8")
    (tmp_path / "web" / "src" / "a" / "svc.ts").write_text(
        "export function svc(x: string) { return x; }\n", encoding="utf-8"
    )
    (tmp_path / "web" / "src" / "b" / "svc.ts").write_text(
        "export function svc(x: number) { return x; }\n", encoding="utf-8"
    )
    (tmp_path / "web" / "src" / "use.ts").write_text(
        "import { svc } from '@s/svc';\nexport const v = svc('ok');\n", encoding="utf-8"
    )
    proxy = tmp_path / "web" / "src" / "app" / "api" / "[...path]" / "route.ts"
    orig_proxy = (
        "export async function GET(req: any, props: { params: Promise<{ path: string[] }> }) {\n"
        "  const { path } = await props.params;\n"
        "  return fetch(`http://backend:8080/${path.join('/')}`);\n"
        "}\n"
    )
    proxy.write_text(orig_proxy, encoding="utf-8")
    _git_init_commit(tmp_path)
    ensure_graph_state(tmp_path)

    # 1. Nested Dockerfile edit must never run full resolve_references.
    df.write_text(orig_df + "# comment\n", encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    with patch.object(
        resolver_mod, "resolve_references", side_effect=AssertionError("must not full resolve")
    ):
        ensure_graph_state(tmp_path)
    df.write_text(orig_df, encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    ensure_graph_state(tmp_path)

    # 2. web/tsconfig.json alias redirection updates TS targets without re-resolving FastAPI.
    cfg.write_text(json.dumps(cfg_b), encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    with patch.object(
        fa_mod, "resolve_fastapi_pydantic", side_effect=AssertionError("must skip Python/FastAPI")
    ):
        g_ts, _, _ = ensure_graph_state(tmp_path)
    aff_a = compute_blast_radius("web/src/a/svc.ts", "1", g_ts, repo_root=tmp_path)["affected"]
    aff_b = compute_blast_radius("web/src/b/svc.ts", "1", g_ts, repo_root=tmp_path)["affected"]
    assert aff_a == []
    assert [x["file"] for x in aff_b] == ["web/src/use.ts"]
    cfg.write_text(json.dumps(cfg_a), encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    ensure_graph_state(tmp_path)

    # 3. Catch-all proxy edit updates rewrites without re-resolving FastAPI.
    proxy.write_text(orig_proxy.replace(":8080/", ":8080/v2/"), encoding="utf-8")
    invalidate_cached_graph_state(tmp_path)
    with patch.object(
        fa_mod, "resolve_fastapi_pydantic", side_effect=AssertionError("must skip Python/FastAPI")
    ):
        g_pr, _, _ = ensure_graph_state(tmp_path)
    rws = g_pr._ownership_index.frontend_rewrites.get("web", ())
    assert any(rw.destination == "/v2/:path*" for rw, _ in rws)
