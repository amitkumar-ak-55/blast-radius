"""Release candidate regression tests for N-1 refactors and RC-07 high-risk fixes."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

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


def test_rc01_n_minus_1_refactor_and_line_shift_parity(tmp_path: Path) -> None:
    """Producer break -> N-1 partial repair (1 break) -> complete repair (0 breaks)."""
    _write(tmp_path, "pkg/__init__.py", "")
    _write(tmp_path, "pkg/prod.py", "def guard(flag: str) -> str:\n    return flag\n")
    _write(
        tmp_path,
        "pkg/c1.py",
        "from pkg.prod import guard\n\ndef f1() -> str:\n    return guard('a')\n",
    )
    _write(
        tmp_path,
        "pkg/c2.py",
        "import pkg.prod as p\n\ndef f2() -> str:\n    return p.guard(\n        'b'\n    )\n",
    )
    _write(
        tmp_path,
        "pkg/c3.py",
        "from pkg.prod import guard as g\n\ndef f3() -> str:\n    return g('c')\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    # State A: Producer-only break detects all 3 consumers.
    _write(
        tmp_path,
        "pkg/prod.py",
        "def guard(flag: str, reason: str) -> str:\n    return flag + reason\n",
    )
    res_a = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert {(b["file"], b["line"]) for b in _breaks(res_a)} == {
        ("pkg/c1.py", 4),
        ("pkg/c2.py", 4),
        ("pkg/c3.py", 4),
    }

    # State B: Repair c2 (qualified multiline) and c3 (aliased), shift lines in c2, leave c1.
    _write(
        tmp_path,
        "pkg/c2.py",
        "# harmless comment\nimport pkg.prod as p\n\ndef f2() -> str:\n"
        "    return p.guard(\n        'b',\n        reason='ok',\n    )\n",
    )
    _write(
        tmp_path,
        "pkg/c3.py",
        "from pkg.prod import guard as g\n\ndef f3() -> str:\n    return g('c', reason='ok')\n",
    )
    res_b_warm = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert [(b["file"], b["line"]) for b in _breaks(res_b_warm)] == [("pkg/c1.py", 4)]
    invalidate_cached_graph_state(tmp_path)
    res_b_cold = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert [(b["file"], b["line"]) for b in _breaks(res_b_cold)] == [("pkg/c1.py", 4)]

    # State C: Complete repair clears all findings.
    _write(
        tmp_path,
        "pkg/c1.py",
        "from pkg.prod import guard\n\ndef f1() -> str:\n    return guard('a', reason='ok')\n",
    )
    res_c = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert _breaks(res_c) == []


def test_rc07_dynamic_and_unparseable_producer_surfaces(tmp_path: Path) -> None:
    """SyntaxError/__getattr__ produce indeterminate; static deletion produces confirmed_break."""
    _write(tmp_path, "app/__init__.py", "")
    _write(tmp_path, "app/mod.py", "def helper(x: int) -> int:\n    return x\n")
    _write(
        tmp_path,
        "app/use.py",
        "from app.mod import helper\n\ndef run() -> int:\n    return helper(1)\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    # SyntaxError -> indeterminate, never confirmed_break.
    _write(tmp_path, "app/mod.py", "def helper(x: int) -> int:\n    return (\n")
    res_syn = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert _breaks(res_syn) == []
    assert res_syn["overall_status"] == "indeterminate"

    # Module __getattr__ -> indeterminate.
    _write(
        tmp_path,
        "app/mod.py",
        "def __getattr__(name: str):\n    return lambda x: x\n",
    )
    res_dyn = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert _breaks(res_dyn) == []

    # Static deletion -> confirmed_break.
    _write(tmp_path, "app/mod.py", "def other() -> int:\n    return 0\n")
    res_del = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert [(b["file"], b["line"]) for b in _breaks(res_del)] == [("app/use.py", 4)]


def test_rc07_external_import_never_binds_to_repo_method(tmp_path: Path) -> None:
    """External `from sqlalchemy import delete` must not bind to repo class `delete`."""
    _write(tmp_path, "app/__init__.py", "")
    _write(
        tmp_path,
        "app/cache.py",
        "class Cache:\n    def delete(self, key: str) -> None:\n        pass\n",
    )
    _write(
        tmp_path,
        "app/repo.py",
        "from sqlalchemy import delete\n\ndef purge(tbl) -> object:\n    return delete(tbl)\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    _write(
        tmp_path,
        "app/cache.py",
        "class Cache:\n    def delete(self, key: str, ns: str) -> None:\n        pass\n",
    )
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert _breaks(res) == []


def test_rc07_tsx_namespace_barrel_component_break(tmp_path: Path) -> None:
    """Namespace import through barrel (`import * as Comps from './components'`) detects break."""
    _write(tmp_path, "web/tsconfig.json", '{"compilerOptions": {"baseUrl": "."}}')
    _write(
        tmp_path,
        "web/components/Panel.tsx",
        "export function Panel(props: { title: string }) {\n"
        "  return <div>{props.title}</div>;\n}\n",
    )
    _write(tmp_path, "web/components/index.ts", "export * from './Panel';\n")
    _write(
        tmp_path,
        "web/App.tsx",
        "import * as Comps from './components';\n"
        "export function App() {\n  return <Comps.Panel title='ok' />;\n}\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    # Add required prop `count: number` to Panel.
    _write(
        tmp_path,
        "web/components/Panel.tsx",
        "export function Panel(props: { title: string; count: number }) {\n"
        "  return <div>{props.title}</div>;\n}\n",
    )
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert any(b["file"] == "web/App.tsx" and b["line"] == 3 for b in _breaks(res))


def test_rc07_fastapi_imported_route_prefix_constant(tmp_path: Path) -> None:
    """Changing an imported FastAPI route-prefix constant invalidates HTTP contracts."""
    _write(tmp_path, "api/__init__.py", "")
    _write(tmp_path, "api/consts.py", 'PREFIX = "/items"\n')
    _write(
        tmp_path,
        "api/routes.py",
        "from fastapi import APIRouter\nfrom api.consts import PREFIX\n\n"
        "router = APIRouter(prefix=PREFIX)\n\n"
        "@router.get('')\ndef list_items():\n    return []\n",
    )
    _write(
        tmp_path,
        "web/page.tsx",
        "export async function load() {\n  return fetch('/items', { method: 'GET' });\n}\n",
    )
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    _write(tmp_path, "api/consts.py", 'PREFIX = "/v2/items"\n')
    res = run_repo_contract_checks(tmp_path, persist_cache=True)
    assert [(b["file"], b["line"]) for b in _breaks(res)] == [("web/page.tsx", 2)]


def test_rc07_strict_non_persistence_writes_nothing(tmp_path: Path) -> None:
    """persist_cache=False must never create .blastradius even when dirty."""
    _write(tmp_path, "app.py", "def f(x: int) -> int:\n    return x\n")
    _init_git(tmp_path)
    _write(tmp_path, "app.py", "def f(x: int, y: int) -> int:\n    return x + y\n")
    res = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert res["overall_status"] in {
        "compatible",
        "indeterminate",
        "confirmed_break",
        "not_applicable",
    }
    assert not (tmp_path / ".blastradius").exists()


def test_rc_preserve_head_snapshot_sql_and_edge_sha_single_read(tmp_path: Path) -> None:
    """preserve_head_resolved_snapshot and single-conn edge SHA check succeed cleanly."""
    from blastradius.cache import load_resolved_snapshot
    from blastradius.file_hashing import collect_config_hashes, collect_current_file_states
    from blastradius.fingerprints import digest_pairs
    from blastradius.head_snapshot_cache import preserve_head_resolved_snapshot

    _write(tmp_path, "app.py", "def f(x: int) -> int:\n    return x\n")
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)

    hashes, _, _ = collect_current_file_states(tmp_path)
    cfg = collect_config_hashes(tmp_path)
    fd = digest_pairs(hashes.items())
    cd = digest_pairs(cfg.items())
    assert preserve_head_resolved_snapshot(tmp_path, hashes, cd, config_hashes=cfg)
    loaded = load_resolved_snapshot(
        tmp_path, fd, cd, baseline=True, return_prebuilt=True, skip_edges=True
    )
    assert isinstance(loaded, tuple) and len(loaded) == 3


def test_rc_preserve_head_snapshot_reuses_precomputed_facts_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Storage preservation must not hash the same file-hash map twice."""
    from blastradius import head_snapshot_cache
    from blastradius.file_hashing import collect_config_hashes, collect_current_file_states
    from blastradius.fingerprints import digest_pairs
    from blastradius.head_snapshot_cache import preserve_head_resolved_snapshot

    _write(tmp_path, ".gitignore", ".blastradius/\n")
    _write(tmp_path, "app.py", "def f() -> int:\n    return 1\n")
    _init_git(tmp_path)
    ensure_graph_state(tmp_path, persist_cache=True)
    hashes, _, _ = collect_current_file_states(tmp_path)
    cfg = collect_config_hashes(tmp_path)
    facts_digest = digest_pairs(hashes.items())
    config_digest = digest_pairs(cfg.items())
    calls = 0
    original = head_snapshot_cache.digest_pairs
    saved: dict[str, object] = {}

    def counted(pairs: Iterable[tuple[str, str]]) -> str:
        nonlocal calls
        calls += 1
        return original(pairs)

    def fake_save(*args: object, **kwargs: object) -> bool:
        saved.update(kwargs)
        return True

    monkeypatch.setattr(head_snapshot_cache, "digest_pairs", counted)
    monkeypatch.setattr(head_snapshot_cache, "save_sqlite_delta", fake_save)
    # A matching existing HEAD needs no write. Exercise initial preservation.
    monkeypatch.setattr(head_snapshot_cache, "load_sqlite_head_meta", lambda repo: None)
    assert preserve_head_resolved_snapshot(
        tmp_path, hashes, config_digest, config_hashes=cfg, facts_digest=facts_digest
    )
    assert calls == 0
    assert saved["expected_facts_digest"] == facts_digest
    assert saved["copy_slots_from"] == [
        ("clean_head", "latest"), ("clean_head_edges", "latest_edges")
    ]
