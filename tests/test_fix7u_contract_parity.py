"""Permanent regression tests for Fix 7U (unknown-scope parity, deleted declarations, tsconfig)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from blastradius.blast import compute_blast_radius
from blastradius.snapshot_service import ensure_graph_state, invalidate_cached_graph_state
from blastradius.verify_checks import run_repo_contract_checks


def _git_init_commit(rp: Path) -> None:
    subprocess.run(["git", "-C", str(rp), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(rp), "config", "user.email", "t@t.com"], check=True)
    subprocess.run(["git", "-C", str(rp), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(rp), "add", "."], check=True)
    subprocess.run(["git", "-C", str(rp), "commit", "-q", "-m", "init"], check=True)


def test_7ua_warm_cold_unknown_scope_parity_with_preexisting_parse_error(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    prod = tmp_path / "pkg" / "prod.py"
    prod.write_text("def fn(x: int) -> int:\n    return x\n", encoding="utf-8")
    (tmp_path / "pkg" / "cons.py").write_text(
        "from pkg.prod import fn\n\ndef run() -> int:\n    return fn(1)\n",
        encoding="utf-8",
    )
    # Pre-existing syntax error in an unrelated file.
    (tmp_path / "pkg" / "broken.py").write_text("def bad(:\n    pass\n", encoding="utf-8")
    _git_init_commit(tmp_path)

    ensure_graph_state(tmp_path)
    prod.write_text("def fn(x: int, y: int) -> int:\n    return x + y\n", encoding="utf-8")
    warm = run_repo_contract_checks(tmp_path, persist_cache=True)
    cold = run_repo_contract_checks(tmp_path, persist_cache=False)

    assert warm["overall_status"] == cold["overall_status"] == "confirmed_break"
    assert warm["applicable"] == cold["applicable"] is True
    assert warm["checked_scope_count"] == cold["checked_scope_count"]
    assert warm["unknown_scope_count"] == cold["unknown_scope_count"] >= 1
    assert warm["findings"] == cold["findings"]


def _make_nested_backend_repo(rp: Path) -> tuple[Path, Path]:
    (rp / "backend" / "pkg").mkdir(parents=True)
    (rp / "backend" / "app").mkdir(parents=True)
    (rp / "backend" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (rp / "backend" / "app" / "__init__.py").write_text("", encoding="utf-8")
    prod = rp / "backend" / "pkg" / "client.py"
    prod.write_text(
        "def process_result(x: str) -> str:\n    return x\n\ndef helper() -> int:\n    return 1\n",
        encoding="utf-8",
    )
    cons = rp / "backend" / "app" / "tool.py"
    cons.write_text(
        "from pkg.client import process_result\n\n"
        "def run(v: str) -> str:\n    return process_result(v)\n",
        encoding="utf-8",
    )
    _git_init_commit(rp)
    return prod, cons


def test_7ub_deleted_decl_in_existing_nested_producer(tmp_path: Path) -> None:
    prod, _ = _make_nested_backend_repo(tmp_path)
    prod.write_text("def helper() -> int:\n    return 1\n", encoding="utf-8")
    res = run_repo_contract_checks(tmp_path, persist_cache=False)
    breaks = [(f["file"], f["line"]) for f in res["findings"] if f["status"] == "confirmed_break"]
    assert breaks == [("backend/app/tool.py", 4)]


def test_7ub_entire_producer_file_deleted(tmp_path: Path) -> None:
    prod, _ = _make_nested_backend_repo(tmp_path)
    prod.unlink()
    res = run_repo_contract_checks(tmp_path, persist_cache=False)
    breaks = [(f["file"], f["line"]) for f in res["findings"] if f["status"] == "confirmed_break"]
    assert breaks == [("backend/app/tool.py", 4)]


def test_7ub_renamed_declaration_and_reexport_deletion(tmp_path: Path) -> None:
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text(
        "from .impl import process_result\n", encoding="utf-8"
    )
    impl = tmp_path / "src" / "pkg" / "impl.py"
    impl.write_text("def process_result(x: str) -> str:\n    return x\n", encoding="utf-8")
    (tmp_path / "src" / "use.py").write_text(
        "from pkg import process_result\n\ndef go() -> str:\n    return process_result('a')\n",
        encoding="utf-8",
    )
    _git_init_commit(tmp_path)

    impl.write_text("def process_result_v2(x: str) -> str:\n    return x\n", encoding="utf-8")
    res = run_repo_contract_checks(tmp_path, persist_cache=False)
    breaks = [(f["file"], f["line"]) for f in res["findings"] if f["status"] == "confirmed_break"]
    assert ("src/use.py", 4) in breaks


def test_7ub_two_packages_identical_symbol_no_cross_contamination(tmp_path: Path) -> None:
    (tmp_path / "pkg_a").mkdir()
    (tmp_path / "pkg_b").mkdir()
    (tmp_path / "pkg_a" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg_b" / "__init__.py").write_text("", encoding="utf-8")
    mod_a = tmp_path / "pkg_a" / "mod.py"
    mod_b = tmp_path / "pkg_b" / "mod.py"
    mod_a.write_text("def work(x: int) -> int:\n    return x\n", encoding="utf-8")
    mod_b.write_text("def work(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (tmp_path / "use_b.py").write_text(
        "from pkg_b.mod import work\n\ndef call() -> int:\n    return work(1)\n",
        encoding="utf-8",
    )
    _git_init_commit(tmp_path)

    mod_a.write_text("def other() -> int:\n    return 0\n", encoding="utf-8")
    res = run_repo_contract_checks(tmp_path, persist_cache=False)
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    assert breaks == []


def test_7ub_consumer_import_removed_and_local_rebind(tmp_path: Path) -> None:
    prod, cons = _make_nested_backend_repo(tmp_path)
    prod.write_text("def helper() -> int:\n    return 1\n", encoding="utf-8")
    cons.write_text(
        "def process_result(v: str) -> str:\n    return v\n\n"
        "def run(v: str) -> str:\n    return process_result(v)\n",
        encoding="utf-8",
    )
    res = run_repo_contract_checks(tmp_path, persist_cache=False)
    breaks = [f for f in res["findings"] if f["status"] == "confirmed_break"]
    assert breaks == []


def test_7uc_tsconfig_alias_redirection_and_revert(tmp_path: Path) -> None:
    (tmp_path / "src" / "a").mkdir(parents=True)
    (tmp_path / "src" / "b").mkdir(parents=True)
    (tmp_path / "src" / "a" / "service.ts").write_text(
        "export function service(x: string): string { return x; }\n", encoding="utf-8"
    )
    (tmp_path / "src" / "b" / "service.ts").write_text(
        "export function service(x: number): number { return x; }\n", encoding="utf-8"
    )
    (tmp_path / "src" / "consumer.ts").write_text(
        'import { service } from "@services/service";\n'
        'export function run() { return service("hi"); }\n',
        encoding="utf-8",
    )
    cfg = tmp_path / "tsconfig.json"
    cfg.write_text(
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@services/*": ["src/a/*"]}}}),
        encoding="utf-8",
    )

    g1, _, _ = ensure_graph_state(tmp_path)
    aff_a1 = compute_blast_radius("src/a/service.ts", "1", g1, repo_root=tmp_path)["affected"]
    assert [x["file"] for x in aff_a1] == ["src/consumer.ts"]
    assert compute_blast_radius("src/b/service.ts", "1", g1, repo_root=tmp_path)["affected"] == []

    cfg.write_text(
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@services/*": ["src/b/*"]}}}),
        encoding="utf-8",
    )
    invalidate_cached_graph_state(tmp_path)
    g2, _, _ = ensure_graph_state(tmp_path)
    assert compute_blast_radius("src/a/service.ts", "1", g2, repo_root=tmp_path)["affected"] == []
    aff_b2 = compute_blast_radius("src/b/service.ts", "1", g2, repo_root=tmp_path)["affected"]
    assert [x["file"] for x in aff_b2] == ["src/consumer.ts"]

    cfg.write_text(
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@services/*": ["src/a/*"]}}}),
        encoding="utf-8",
    )
    invalidate_cached_graph_state(tmp_path)
    g3, _, _ = ensure_graph_state(tmp_path)
    aff_a3 = compute_blast_radius("src/a/service.ts", "1", g3, repo_root=tmp_path)["affected"]
    assert [x["file"] for x in aff_a3] == ["src/consumer.ts"]
    assert compute_blast_radius("src/b/service.ts", "1", g3, repo_root=tmp_path)["affected"] == []


def test_7u_http_contract_diffs_unchanged_baseline_parity() -> None:
    from blastradius.contract_checks import check_http_contract_diffs
    from blastradius.indexer import ContractEndpoint
    from blastradius.service_ownership import OwnershipIndex

    own = OwnershipIndex()
    own.file_service = {"backend/api.py": "backend"}
    own.service_roots = frozenset({"backend"})
    own.frontend_root_of_file = {"web/page.tsx": "web"}
    srv = (
        ContractEndpoint("http", "server", "GET", "/items", "list_items", "backend/api.py", 10),
    )
    cli = (
        ContractEndpoint("http", "client", "GET", "/items", "fetchItems", "web/page.tsx", 20),
    )
    same = check_http_contract_diffs(
        srv, srv, cli, own, [], baseline_ownership_index=own, baseline_client_endpoints=cli
    )
    diff_own = OwnershipIndex()
    diff_own.file_service = dict(own.file_service)
    diff_own.service_roots = own.service_roots
    diff_own.frontend_root_of_file = dict(own.frontend_root_of_file)
    other = check_http_contract_diffs(
        srv, tuple(srv), cli, own, [], baseline_ownership_index=diff_own,
        baseline_client_endpoints=cli,
    )
    assert same == other
    assert len(same) == 1 and same[0].status == "compatible"


def test_7ub_warm_deleted_decl_nested_producer_parity(tmp_path: Path) -> None:
    """Warm SQLite cache must preserve nested producer removal parity without full scan."""
    prod, _ = _make_nested_backend_repo(tmp_path)
    ensure_graph_state(tmp_path)
    prod.write_text("def helper() -> int:\n    return 1\n", encoding="utf-8")
    warm = run_repo_contract_checks(tmp_path, persist_cache=True)
    cold = run_repo_contract_checks(tmp_path, persist_cache=False)
    assert warm == cold
    breaks = [(f["file"], f["line"]) for f in warm["findings"] if f["status"] == "confirmed_break"]
    assert breaks == [("backend/app/tool.py", 4)]
