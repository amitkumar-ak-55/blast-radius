"""Release candidate regression tests for HTTP route matching and deduplication."""

from __future__ import annotations

import subprocess
from pathlib import Path

from blastradius.repo_contract_checks import run_repo_contract_checks
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state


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


def _breaks(res: dict) -> list[dict]:
    return [f for f in res.get("findings", []) if f.get("status") == "confirmed_break"]


def _setup_rewrite_app(root: Path, client_src: str) -> None:
    _write(root, "backend/__init__.py", "")
    _write(
        root,
        "backend/pat.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/user/pats')\n\n"
        "@router.delete('/{pat_id}')\ndef del_pat(pat_id: int):\n    return None\n",
    )
    _write(
        root,
        "web/next.config.js",
        "module.exports = { async rewrites() {\n"
        "  return [{ source: '/api/:path*', destination: '/:path*' }];\n} };\n",
    )
    _write(root, "web/package.json", '{"name": "web"}\n')
    _write(root, "web/src/client.ts", client_src)


def test_rc03_single_template_fetch_with_rewrite_emits_one_finding(tmp_path: Path) -> None:
    """One `fetch('/api/user/pats/${patId}')` with rewrite must emit 1 finding, not 2."""
    _setup_rewrite_app(
        tmp_path,
        "export async function delPat(patId: number) {\n"
        "  return fetch(`/api/user/pats/${patId}`, { method: 'DELETE' });\n}\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    _write(
        tmp_path,
        "backend/pat.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/user/pats-v2')\n\n"
        "@router.delete('/{pat_id}')\ndef del_pat(pat_id: int):\n    return None\n",
    )
    res_warm = run_repo_contract_checks(tmp_path, persist_cache=True)
    b_warm = _breaks(res_warm)
    assert len(b_warm) == 1
    assert b_warm[0]["file"] == "web/src/client.ts"
    assert b_warm[0]["line"] == 2

    invalidate_cached_graph_state(tmp_path)
    res_cold = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert len(_breaks(res_cold)) == 1

    # Coordinated repair clears all violations.
    _write(
        tmp_path,
        "web/src/client.ts",
        "export async function delPat(patId: number) {\n"
        "  return fetch(`/api/user/pats-v2/${patId}`, { method: 'DELETE' });\n}\n",
    )
    assert _breaks(run_repo_contract_checks(tmp_path, persist_cache=True)) == []


def test_rc03_two_identical_fetches_on_same_line_preserved(tmp_path: Path) -> None:
    """Two separate identical `fetch` calls on the same line must both be preserved."""
    _setup_rewrite_app(
        tmp_path,
        "export async function delBoth(a: number, b: number) {\n"
        "  return Promise.all([\n"
        "    fetch(`/api/user/pats/${a}`, { method: 'DELETE' }),\n"
        "    fetch(`/api/user/pats/${b}`, { method: 'DELETE' }),\n"
        "  ]);\n}\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    _write(
        tmp_path,
        "backend/pat.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/user/pats-v2')\n\n"
        "@router.delete('/{pat_id}')\ndef del_pat(pat_id: int):\n    return None\n",
    )
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert len(_breaks(res)) == 2

    # Fix only first duplicate -> 1 break remains for second call.
    _write(
        tmp_path,
        "web/src/client.ts",
        "export async function delBoth(a: number, b: number) {\n"
        "  return Promise.all([\n"
        "    fetch(`/api/user/pats-v2/${a}`, { method: 'DELETE' }),\n"
        "    fetch(`/api/user/pats/${b}`, { method: 'DELETE' }),\n"
        "  ]);\n}\n",
    )
    rem = _breaks(run_repo_contract_checks(tmp_path, persist_cache=True))
    assert any(b["line"] == 4 for b in rem)

    # Fix both -> 0 breaks.
    _write(
        tmp_path,
        "web/src/client.ts",
        "export async function delBoth(a: number, b: number) {\n"
        "  return Promise.all([\n"
        "    fetch(`/api/user/pats-v2/${a}`, { method: 'DELETE' }),\n"
        "    fetch(`/api/user/pats-v2/${b}`, { method: 'DELETE' }),\n"
        "  ]);\n}\n",
    )
    assert _breaks(run_repo_contract_checks(tmp_path, persist_cache=True)) == []


def test_rc03_dynamic_vs_specific_method_on_valid_route(tmp_path: Path) -> None:
    """Dynamic HTTP method on a valid route must not produce a confirmed break."""
    _setup_rewrite_app(
        tmp_path,
        "export async function delPat(patId: number) {\n"
        "  return fetch(`/api/user/pats/${patId}`, { method: 'DELETE' });\n}\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    _write(
        tmp_path,
        "web/src/client.ts",
        "declare function pick(): string;\n"
        "export async function delPat(patId: number) {\n"
        "  return fetch(`/api/user/pats/${patId}`, { method: pick() });\n}\n",
    )
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert _breaks(res) == []
