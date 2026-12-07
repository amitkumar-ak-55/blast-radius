"""Portable regression tests for PR 1 (`feat/v1.3-ownership-and-scope`).

Covers:
- Phase 1: 3-file provisional default-barrel binding (both discovery orders).
- Phase 2: evidence-scoped Python execution roots.
- Phase 3: service-scoped HTTP ownership across graph, hidden contracts, rewrites.
- Phase 4: TypeScript solution-config leaf membership and config freshness.
"""

from __future__ import annotations

from pathlib import Path

from blastradius.graph import BlastGraph
from blastradius.indexer import index_repo
from blastradius.resolver import ResolutionResult, resolve_references
from blastradius.ts_project_scope import resolve_ts_projects_for_files


def _write(repo: Path, rel: str, text: str) -> None:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text, encoding="utf-8")


def _target_edges(res: ResolutionResult, consumer_file: str) -> list[dict[str, object]]:
    return [
        {
            "source_file": e.source_file,
            "source_name": e.source_name,
            "target_file": e.target_file,
            "target_name": e.target_name,
            "confidence": e.confidence,
        }
        for e in res.edges
        if e.source_file == consumer_file and e.edge_type == "call"
    ]


def _callers(graph: BlastGraph, symbol: str) -> list[dict[str, object]]:
    return [
        {
            "confidence": c.confidence,
            "file": c.file,
            "function": c.enclosing_function,
        }
        for c in graph.get_callers(symbol)
    ]


# ---------------------------------------------------------------------------
# Phase 1: 3-file provisional default-barrel binding
# ---------------------------------------------------------------------------

def _make_barrel_repo(repo: Path, order: tuple[str, str, str]) -> None:
    """Build consumer -> barrel -> target(default) with controlled sort order.

    ``order`` is a permutation of ("consumer", "barrel", "target"); files are
    prefixed with a digit-dir so sorted discovery follows it. Relative imports
    cross the subdirectory boundaries.
    """
    if order == ("consumer", "barrel", "target"):
        consumer_dir, barrel_dir, target_dir = "a_consumer", "b_barrel", "c_target"
    elif order == ("target", "barrel", "consumer"):
        consumer_dir, barrel_dir, target_dir = "c_consumer", "b_barrel", "a_target"
    else:  # pragma: no cover - guard for unexpected permutations
        raise AssertionError(f"unsupported order {order}")

    _write(
        repo,
        f"{target_dir}/target.ts",
        "export default function targetValue(): string {\n  return 'target';\n}\n",
    )
    _write(
        repo,
        f"{barrel_dir}/barrel.ts",
        f'import targetValue from "../{target_dir}/target";\nexport default targetValue;\n',
    )
    _write(
        repo,
        f"{consumer_dir}/consumer.ts",
        f'import theValue from "../{barrel_dir}/barrel";\nexport function useIt(): string {{\n'
        "  return theValue();\n"
        "}\n",
    )


def test_default_barrel_reexport_updates_consumer_consumer_first(tmp_path: Path) -> None:
    """consumer.ts discovered before barrel.ts still binds to the concrete target declaration."""
    _make_barrel_repo(tmp_path, ("consumer", "barrel", "target"))
    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    graph = BlastGraph(res, facts)

    consumer = "a_consumer/consumer.ts"
    target_qn = "c_target.target.targetValue"
    barrel_module_qn = "b_barrel.barrel"

    edges = _target_edges(res, consumer)
    assert any(
        e["target_name"] == target_qn
        and e["target_file"].endswith("target.ts")
        and e["confidence"] == "direct"
        for e in edges
    ), f"consumer did not bind to concrete target declaration: {edges}"
    assert not any(
        e["target_file"].endswith("barrel.ts") and e["target_name"] == barrel_module_qn
        for e in edges
    ), f"consumer bound to provisional barrel module: {edges}"

    callers = _callers(graph, target_qn)
    assert any(
        c["file"] == consumer and c["confidence"] == "direct" for c in callers
    ), f"consumer not a direct caller of {target_qn}: {callers}"


def test_default_barrel_reexport_updates_consumer_target_first(tmp_path: Path) -> None:
    """target.ts discovered first; consumer still binds to the concrete target declaration."""
    _make_barrel_repo(tmp_path, ("target", "barrel", "consumer"))
    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    graph = BlastGraph(res, facts)

    consumer = "c_consumer/consumer.ts"
    target_qn = "a_target.target.targetValue"
    barrel_module_qn = "b_barrel.barrel"

    edges = _target_edges(res, consumer)
    assert any(
        e["target_name"] == target_qn
        and e["target_file"].endswith("target.ts")
        and e["confidence"] == "direct"
        for e in edges
    ), f"consumer did not bind to concrete target declaration: {edges}"
    assert not any(
        e["target_file"].endswith("barrel.ts") and e["target_name"] == barrel_module_qn
        for e in edges
    ), f"consumer bound to provisional barrel module: {edges}"

    callers = _callers(graph, target_qn)
    assert any(
        c["file"] == consumer and c["confidence"] == "direct" for c in callers
    ), f"consumer not a direct caller of {target_qn}: {callers}"


# ---------------------------------------------------------------------------
# Phase 2: evidence-scoped Python execution roots
# ---------------------------------------------------------------------------

def _py_module_edges(res: ResolutionResult, source_file: str) -> list[dict[str, object]]:
    return [
        {
            "source_file": e.source_file,
            "source_name": e.source_name,
            "target_file": e.target_file,
            "target_name": e.target_name,
            "confidence": e.confidence,
        }
        for e in res.edges
        if e.source_file == source_file and e.edge_type == "import"
    ]


def _route_paths(res: ResolutionResult) -> list[str]:
    return sorted(
        ep.path
        for entries in res.resolved_routes.values()
        for ep in entries
    )


def test_python_sys_path_insert_monorepo_root_and_backend_root(tmp_path: Path) -> None:
    """sys.path.insert in backend/main.py scopes resolution to backend/ from both roots."""
    repo = tmp_path / "repo"
    _write(
        repo, "backend/main.py",
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "from fastapi import FastAPI\n"
        "from app.routers import assets, users\n"
        "app = FastAPI()\n"
        "app.include_router(assets.router, prefix=\"/api/assets\")\n"
        "app.include_router(users.router)\n",
    )
    _write(repo, "backend/app/__init__.py", "")
    _write(repo, "backend/app/routers/__init__.py", "")
    _write(
        repo, "backend/app/routers/assets.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/')\n"
        "def list_assets() -> dict[str, str]:\n"
        "    return {'ok': 'yes'}\n",
    )
    _write(
        repo, "backend/app/routers/users.py",
        "from auth.security import validate\n"
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/users')\n"
        "def list_users() -> dict[str, str]:\n"
        "    return {'ok': validate('x')}\n",
    )
    _write(
        repo, "backend/auth/security.py",
        "def validate(token: str) -> bool:\n"
        "    return bool(token)\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    assert "/api/assets" in _route_paths(res), _route_paths(res)
    assert "/users" in _route_paths(res), _route_paths(res)
    main_imports = _py_module_edges(res, "backend/main.py")
    assert any(
        e["target_file"] == "backend/app/routers/assets.py"
        and "assets" in e["target_name"]
        for e in main_imports
    ), main_imports

    # Same result when backend/ is the repo root.
    backend_root = repo / "backend"
    facts_back = index_repo(backend_root)
    res_back = resolve_references(facts_back, backend_root)
    assert _route_paths(res_back) == _route_paths(res), (
        _route_paths(res_back),
        _route_paths(res),
    )


def test_python_sibling_service_isolation(tmp_path: Path) -> None:
    """service_a resolving auth.security must not bind to service_b/auth/security.py."""
    repo = tmp_path / "repo"
    for svc in ("service_a", "service_b"):
        _write(
            repo, f"{svc}/main.py",
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
            f"from auth.security import validate_{svc}\n"
            f"def run() -> bool:\n"
            f"    return validate_{svc}('t')\n",
        )
        _write(
            repo, f"{svc}/auth/security.py",
            f"def validate_{svc}(token: str) -> bool:\n"
            f"    return bool(token)\n",
        )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)

    for svc in ("service_a", "service_b"):
        main = f"{svc}/main.py"
        expected = f"{svc}/auth/security.py"
        imports = _py_module_edges(res, main)
        assert any(
            e["target_file"] == expected for e in imports
        ), f"{svc} did not bind to its own security module: {imports}"
        sibling = "service_b/" if svc == "service_a" else "service_a/"
        assert not any(
            e["target_file"].startswith(sibling) for e in imports
        ), f"{svc} leaked to sibling: {imports}"


def test_python_second_layout_apps_api_core(tmp_path: Path) -> None:
    """A differently named layout (apps/api_core) resolves via its evidenced root."""
    repo = tmp_path / "repo"
    _write(
        repo, "apps/api_core/entry.py",
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "from lib.auth import authenticate\n"
        "def run() -> str:\n"
        "    return authenticate()\n",
    )
    _write(
        repo, "apps/api_core/lib/auth.py",
        "def authenticate() -> str:\n"
        "    return 'authed'\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    imports = _py_module_edges(res, "apps/api_core/entry.py")
    assert any(
        e["target_file"] == "apps/api_core/lib/auth.py"
        and "authenticate" in e["target_name"]
        for e in imports
    ), imports


def test_python_escaping_path_rejected_with_warning(tmp_path: Path) -> None:
    """sys.path.insert(0, Path(__file__).parent.parent.parent) escapes repo_root safely."""
    repo = tmp_path / "repo"
    _write(
        repo, "main.py",
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).parent.parent.parent))\n"
        "def run() -> None:\n"
        "    pass\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    warnings = [w for f in facts.values() for w in f.warnings] + list(res.warnings)
    assert any("escapes repo_root" in w for w in warnings), warnings
    from blastradius.python_roots import build_contexts

    contexts = build_contexts(repo, facts)
    ctx = contexts.get("main.py")
    assert ctx is not None
    assert not any(
        root.startswith("..") or root == "/" for root in ctx.search_roots
    ), ctx.search_roots


def test_python_context_reversed_discovery_order_identical(tmp_path: Path) -> None:
    """Reversed file-discovery order produces identical import edges."""

    def _build(order: tuple[str, str, str]) -> ResolutionResult:
        repo = tmp_path / f"repo_{'_'.join(order)}"
        prefix = {"consumer": "a_", "provider": "b_", "target": "c_"}
        if order == ("target", "provider", "consumer"):
            prefix = {"consumer": "c_", "provider": "b_", "target": "a_"}
        _write(
            repo, f"{prefix['target']}/target.py",
            "def value() -> int:\n    return 1\n",
        )
        _write(
            repo, f"{prefix['provider']}/provider.py",
            "from target import value\n"
            "def use() -> int:\n"
            "    return use()\n",
        )
        _write(
            repo, f"{prefix['consumer']}/consumer.py",
            "from provider import use\n"
            "def run() -> int:\n"
            "    return use()\n",
        )
        return resolve_references(index_repo(repo), repo)

    forward = _build(("consumer", "provider", "target"))
    reverse = _build(("target", "provider", "consumer"))

    f_edges = sorted(
        (e.source_file, e.target_file, e.target_name)
        for e in forward.edges if e.edge_type == "import"
    )
    r_edges = sorted(
        (e.source_file, e.target_file, e.target_name)
        for e in reverse.edges if e.edge_type == "import"
    )
    assert f_edges == r_edges, (f_edges, r_edges)


# ---------------------------------------------------------------------------
# Phase 3: service-scoped HTTP ownership across graph, hidden contracts, rewrites
# ---------------------------------------------------------------------------

def _fastapi_service(repo: Path, rel: str, svc_name: str) -> None:
    _write(
        repo, rel,
        "from fastapi import FastAPI\n"
        f"app = FastAPI()\n"
        f"@app.get('/health')\ndef health_{svc_name}() -> dict[str, str]:\n"
        f"    return {{'ok': '{svc_name}'}}\n",
    )


def _api_contract_edges(graph: BlastGraph) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for _u, _v, data in graph._graph.edges(data=True):
        if data.get("edge_type") == "api_contract":
            out.append((data["source_file"], data["target_file"]))
    return sorted(out)


def test_two_services_unowned_frontend_ambiguous_no_edges(tmp_path: Path) -> None:
    """Two services on GET /health + unowned frontend -> 0 direct edges/contracts + warning."""
    repo = tmp_path / "repo"
    _fastapi_service(repo, "svc_a/main.py", "a")
    _fastapi_service(repo, "svc_b/main.py", "b")
    _write(
        repo, "web/page.ts",
        "export function call() {\n  return fetch('/health');\n}\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    graph = BlastGraph(res, facts, repo_root=repo)

    edges = _api_contract_edges(graph)
    assert edges == [], f"expected 0 direct api_contract edges, got {edges}"
    contracts = [c for c in graph.get_hidden_contracts() if c.kind == "api_contract"]
    assert contracts == [], f"expected 0 direct hidden contracts, got {contracts}"
    assert any(
        "ambiguous" in w.lower() and "/health" in w for w in graph.warnings
    ), f"expected ambiguity warning, got {graph.warnings}"


def test_two_services_corroborated_evidence_links_only_owner(tmp_path: Path) -> None:
    """Two services + frontend rewrite corroborated to svc_a -> edges only to svc_a."""
    repo = tmp_path / "repo"
    _fastapi_service(repo, "svc_a/main.py", "a")
    _write(repo, "svc_a/Dockerfile", "EXPOSE 8000\n")
    _fastapi_service(repo, "svc_b/main.py", "b")
    _write(
        repo, "web/next.config.js",
        "export default {\n"
        "  async rewrites() {\n"
        "    return [{ source: '/health', destination: 'http://localhost:8000/health' }];\n"
        "  }\n"
        "};\n",
    )
    _write(
        repo, "web/page.ts",
        "export function call() {\n  return fetch('/health');\n}\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    graph = BlastGraph(res, facts, repo_root=repo)

    edges = _api_contract_edges(graph)
    svc_a_edges = [e for e in edges if e[1] == "svc_a/main.py"]
    svc_b_edges = [e for e in edges if e[1] == "svc_b/main.py"]
    assert svc_a_edges, f"expected an edge to svc_a, got {edges}"
    assert not svc_b_edges, f"expected 0 edges to svc_b, got {svc_b_edges}"


def test_two_frontend_apps_rewrite_scoping(tmp_path: Path) -> None:
    """web_b's next.config.js rewrite must never apply to web_a's fetch()."""
    repo = tmp_path / "repo"
    _write(
        repo, "web_a/page.tsx",
        "export function a() {\n  return fetch('/api/data');\n}\n",
    )
    _write(
        repo, "web_b/page.tsx",
        "export function b() {\n  return fetch('/api/data');\n}\n",
    )
    _write(
        repo, "web_b/next.config.js",
        "export default {\n"
        "  async rewrites() {\n"
        "    return [{ source: '/api/data', destination: '/proxy/data' }];\n"
        "  }\n"
        "};\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)

    web_a_paths = {e.path for e in res.extra_client_endpoints if e.file == "web_a/page.tsx"}
    assert "/proxy/data" not in web_a_paths, f"web_b rewrite leaked to web_a: {web_a_paths}"

    web_b_paths = {e.path for e in res.extra_client_endpoints if e.file == "web_b/page.tsx"}
    assert "/proxy/data" in web_b_paths, f"web_b rewrite not applied: {web_b_paths}"


# ---------------------------------------------------------------------------
# Phase 4: TypeScript solution-config leaf membership and config freshness
# ---------------------------------------------------------------------------


def _write_tsconfig(repo: Path, rel: str, data: dict) -> None:
    import json

    _write(repo, rel, json.dumps(data))


def test_ts_zero_file_solution_selects_leaf(tmp_path: Path) -> None:
    """0-file solution tsconfig.json referencing tsconfig.app.json selects the leaf."""
    repo = tmp_path / "repo"
    _write_tsconfig(
        repo,
        "tsconfig.json",
        {"files": [], "references": [{"path": "tsconfig.app.json"}]},
    )
    _write_tsconfig(
        repo,
        "tsconfig.app.json",
        {"files": ["src/pages/OrdersView.tsx"]},
    )
    _write(repo, "src/pages/OrdersView.tsx", "export const x = 1;\n")

    result = resolve_ts_projects_for_files(repo, ["src/pages/OrdersView.tsx"])
    assert "tsconfig.app.json" in result["matched_leaves"], result
    assert "tsconfig.json" not in result["matched_leaves"], result
    assert result["unverified_files"] == (), result


def test_ts_excluded_file_scope_unverified(tmp_path: Path) -> None:
    """A file listed in exclude is never falsely certified as checked."""
    repo = tmp_path / "repo"
    _write_tsconfig(repo, "tsconfig.json", {"exclude": ["src/secret.ts"]})
    _write(repo, "src/secret.ts", "export const s = 1;\n")

    result = resolve_ts_projects_for_files(repo, ["src/secret.ts"])
    assert result["matched_leaves"] == (), result
    assert "src/secret.ts" in result["unverified_files"], result
    assert any(
        s["file"] == "src/secret.ts" and s["reason"] == "scope_unverified"
        for s in result["skipped_scope"]
    ), result


def test_ts_shared_file_outside_leaf_directory(tmp_path: Path) -> None:
    """Cross-directory include (../experiments/ui) maps to the leaf config."""
    repo = tmp_path / "repo"
    _write_tsconfig(
        repo,
        "frontend/tsconfig.app.json",
        {"include": ["../experiments/ui"]},
    )
    _write(repo, "experiments/ui/Widget.tsx", "export const w = 1;\n")

    result = resolve_ts_projects_for_files(repo, ["experiments/ui/Widget.tsx"])
    assert result["matched_leaves"] == ("frontend/tsconfig.app.json",), result


def test_ts_overlapping_leaves_both_checked(tmp_path: Path) -> None:
    """Two leaf configs both including shared.ts are both reported."""
    repo = tmp_path / "repo"
    _write_tsconfig(repo, "tsconfig.a.json", {"include": ["shared.ts"]})
    _write_tsconfig(repo, "tsconfig.b.json", {"include": ["shared.ts"]})
    _write(repo, "shared.ts", "export const s = 1;\n")

    result = resolve_ts_projects_for_files(repo, ["shared.ts"])
    assert set(result["matched_leaves"]) == {"tsconfig.a.json", "tsconfig.b.json"}, result


def test_ts_reference_cycle_terminates_with_warning(tmp_path: Path) -> None:
    """Reference cycle terminates cleanly with a warning, no infinite loop."""
    repo = tmp_path / "repo"
    _write_tsconfig(repo, "tsconfig.a.json", {"references": [{"path": "tsconfig.b.json"}]})
    _write_tsconfig(repo, "tsconfig.b.json", {"references": [{"path": "tsconfig.a.json"}]})

    result = resolve_ts_projects_for_files(repo, ["shared.ts"])
    assert result["matched_leaves"] == (), result
    assert any("cycle" in w.lower() for w in result["warnings"]), result


def test_ts_config_only_edit_invalidates_cached_graph(tmp_path: Path) -> None:
    """Editing only pyproject.toml or tsconfig.app.json invalidates warm graph cleanly."""
    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", "[project]\nname='cfg'\n")
    _write(repo, "tsconfig.app.json", '{"compilerOptions": {"paths": {"@/*": ["src/*"]}}}\n')
    _write(repo, "backend/main.py", "def run() -> int:\n    return 1\n")
    _write(repo, "backend/auth/security.py", "def validate() -> bool:\n    return True\n")
    _write(repo, "src/util.ts", "export function helper(): number { return 1; }\n")
    _write(repo, "src/app.ts", 'import { helper } from "@/util";\nexport const x = helper();\n')

    from blastradius.server import (
        _collect_config_hashes,
        _graph_cache,
        run_get_blast_radius,
    )

    _graph_cache.clear()
    cold_py = run_get_blast_radius("backend/main.py", 1, repo_path=str(repo))
    # Warm query (no cache clear) after editing ONLY pyproject.toml:
    (repo / "pyproject.toml").write_text(
        "[project]\nname='cfg'\n[tool.pytest.ini_options]\npythonpath = ['backend']\n",
        encoding="utf-8",
    )
    warm_py = run_get_blast_radius("backend/main.py", 1, repo_path=str(repo))
    _graph_cache.clear()
    cold_py2 = run_get_blast_radius("backend/main.py", 1, repo_path=str(repo))
    assert warm_py == cold_py2 == cold_py

    # Now keep warm graph alive and edit ONLY tsconfig.app.json to break/retarget @/* alias:
    hashes_before = _collect_config_hashes(repo)
    assert "tsconfig.app.json" in hashes_before
    warm_ts_before = run_get_blast_radius("src/util.ts", 1, repo_path=str(repo))
    assert any(
        a["file"] == "src/app.ts" and a["confidence"] == "direct"
        for a in warm_ts_before["affected"]
    )

    (repo / "tsconfig.app.json").write_text(
        '{"compilerOptions": {"paths": {"@/*": ["other/*"]}}}\n',
        encoding="utf-8",
    )
    assert _collect_config_hashes(repo) != hashes_before
    warm_ts_after = run_get_blast_radius("src/util.ts", 1, repo_path=str(repo))
    _graph_cache.clear()
    cold_ts_after = run_get_blast_radius("src/util.ts", 1, repo_path=str(repo))
    assert warm_ts_after == cold_ts_after
    assert not any(
        a["file"] == "src/app.ts" and a["confidence"] == "direct"
        for a in warm_ts_after["affected"]
    )


def test_ts_single_star_glob_excludes_nested_directory(tmp_path: Path) -> None:
    """include: ['src/*.ts'] matches src/kept.ts but never src/nested/deep.ts."""
    repo = tmp_path / "repo"
    _write_tsconfig(repo, "tsconfig.json", {"include": ["src/*.ts"]})
    _write(repo, "src/kept.ts", "export const kept = 1;\n")
    _write(repo, "src/nested/deep.ts", "export const deep = 1;\n")

    result = resolve_ts_projects_for_files(repo, ["src/kept.ts", "src/nested/deep.ts"])
    per_file_raw = result["per_file"]
    assert isinstance(per_file_raw, tuple)
    per_file = dict(per_file_raw)
    assert per_file["src/kept.ts"] == ("tsconfig.json",)
    assert per_file["src/nested/deep.ts"] == ()
    unverified = result["unverified_files"]
    assert isinstance(unverified, tuple) and "src/nested/deep.ts" in unverified
    skipped = result["skipped_scope"]
    assert isinstance(skipped, tuple) and any(
        s["file"] == "src/nested/deep.ts" and s["reason"] == "scope_unverified"
        for s in skipped
    )


def test_ts_multi_leaf_runs_both_leaves_in_typecheck(tmp_path: Path) -> None:
    """When both.ts belongs to two leaves, execute_cli_typecheck runs both leaf configs."""
    from types import SimpleNamespace

    from blastradius.verify_typecheck import execute_cli_typecheck

    repo = tmp_path / "repo"
    _write_tsconfig(repo, "tsconfig.a.json", {"include": ["both.ts"]})
    _write_tsconfig(repo, "tsconfig.b.json", {"include": ["both.ts"]})
    _write(repo, "both.ts", "export const x = 1;\n")

    seen_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        seen_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    res = execute_cli_typecheck(
        repo,
        {"both.ts"},
        enabled=True,
        which_fn=lambda name: "tsc" if name == "tsc" else None,
        run_fn=_fake_run,
    )
    checked_paths = [p for item in res.checked_scope for p in item["paths"]]
    assert sorted(checked_paths) == ["tsconfig.a.json", "tsconfig.b.json"]
    assert res.status == "passed"


def test_ts_directory_reference_cycle_and_unverified_malformed_configs(tmp_path: Path) -> None:
    """Dir reference cycles warn; malformed, files:[], missing extends stay unverified."""
    repo = tmp_path / "repo"
    _write_tsconfig(
        repo, "pkg_a/tsconfig.json", {"include": ["a.ts"], "references": [{"path": "../pkg_b"}]}
    )
    _write_tsconfig(
        repo, "pkg_b/tsconfig.json", {"include": ["b.ts"], "references": [{"path": "../pkg_a"}]}
    )
    _write(repo, "pkg_a/a.ts", "export const a = 1;\n")

    _write(repo, "bad/tsconfig.json", "{ malformed json")
    _write(repo, "bad/b.ts", "export const b = 1;\n")

    _write_tsconfig(repo, "empty/tsconfig.json", {"files": []})
    _write(repo, "empty/e.ts", "export const e = 1;\n")

    _write_tsconfig(repo, "ext/tsconfig.json", {"extends": "@tsconfig/missing/tsconfig.json"})
    _write(repo, "ext/x.ts", "export const x = 1;\n")

    result = resolve_ts_projects_for_files(
        repo, ["pkg_a/a.ts", "bad/b.ts", "empty/e.ts", "ext/x.ts"]
    )
    warnings = result["warnings"]
    assert isinstance(warnings, tuple) and any("cycle" in w.lower() for w in warnings)
    unverified = result["unverified_files"]
    assert isinstance(unverified, tuple)
    assert set(unverified) == {"bad/b.ts", "empty/e.ts", "ext/x.ts"}


def test_config_io_rejects_escaped_and_oversized_paths(tmp_path: Path) -> None:
    """read_contained_config_bytes rejects paths outside repo_root and files > max_bytes."""
    from blastradius.config_io import read_contained_config_bytes

    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}\n', encoding="utf-8")

    data, reason = read_contained_config_bytes(repo, outside)
    assert data is None and reason == "outside_repo"

    big = repo / "tsconfig.json"
    big.write_bytes(b"{}" + b" " * 200)
    data2, reason2 = read_contained_config_bytes(repo, big, max_bytes=50)
    assert data2 is None and reason2 == "oversized"


def test_http_per_request_rewrite_strict_binding_and_hidden_contracts(tmp_path: Path) -> None:
    """/NOT-health rewrite does not select svc_a for /health; rewrite-to-svc_a never hits svc_b."""
    repo = tmp_path / "repo"
    _write(repo, "svc_a/Dockerfile", "EXPOSE 8001\n")
    _write(repo, "svc_b/Dockerfile", "EXPOSE 8002\n")
    _write(
        repo,
        "svc_a/app.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/health")\ndef health_a() -> dict:\n    return {"ok": True}\n',
    )
    _write(
        repo,
        "svc_b/app.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/health")\ndef health_b() -> dict:\n    return {"ok": True}\n'
        '@app.get("/only-b")\ndef only_b() -> dict:\n    return {"b": True}\n',
    )
    _write(repo, "web/package.json", '{"name": "web"}\n')
    _write(
        repo,
        "web/next.config.mjs",
        "export default {\n"
        "  async rewrites() {\n"
        "    return [\n"
        '      {\n'
        '        source: "/NOT-health/:path*",\n'
        '        destination: "http://localhost:8001/NOT-health/:path*",\n'
        "      },\n"
        '      { source: "/only-b", destination: "http://localhost:8001/only-b" },\n'
        "    ];\n"
        "  },\n"
        "};\n",
    )
    _write(
        repo,
        "web/src/api.ts",
        "export async function ping() { return fetch('/health'); }\n"
        "export async function getB() { return fetch('/only-b'); }\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    graph = BlastGraph(res, facts, repo_root=repo)

    api_edges = [
        (e["source_file"], e["target_file"])
        for u, v, d in graph._graph.edges(data=True)
        for e in [
            {
                "source_file": d.get("source_file"),
                "target_file": d.get("target_file"),
                "edge_type": d.get("edge_type"),
            }
        ]
        if e["edge_type"] == "api_contract"
    ]
    assert api_edges == []
    contracts = graph.get_hidden_contracts()
    assert not any(c.kind == "api_contract" for c in contracts)


def test_http_two_fastapi_apps_in_same_directory_are_ambiguous(tmp_path: Path) -> None:
    """Two independent FastAPI() apps in one directory do not both receive direct edges."""
    repo = tmp_path / "repo"
    _write(
        repo,
        "backend/app_a.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/items")\ndef items_a() -> list:\n    return []\n',
    )
    _write(
        repo,
        "backend/app_b.py",
        "from fastapi import FastAPI\napp = FastAPI()\n"
        '@app.get("/items")\ndef items_b() -> list:\n    return []\n',
    )
    _write(
        repo,
        "frontend/client.ts",
        "export async function load() { return fetch('/items'); }\n",
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    graph = BlastGraph(res, facts, repo_root=repo)

    api_edges = [
        d for _, _, d in graph._graph.edges(data=True) if d.get("edge_type") == "api_contract"
    ]
    assert api_edges == []
    assert any("AMBIGUOUS" in w for w in graph.warnings)
    assert not any(c.kind == "api_contract" for c in graph.get_hidden_contracts())


def test_python_conditional_sys_path_and_pytest_pythonpath_isolation(tmp_path: Path) -> None:
    """if False sys.path.insert ignored; pythonpath=7 warns; pytest pythonpath stays test-only."""
    repo = tmp_path / "repo"
    _write(
        repo,
        "pyproject.toml",
        "[project]\nname='py'\n[tool.pytest.ini_options]\npythonpath = 7\n",
    )
    _write(
        repo,
        "service_a/main.py",
        "import sys\nif False:\n    sys.path.insert(0, 'service_b')\n"
        "from helpers import ping\n\ndef run() -> int:\n    return ping()\n",
    )
    _write(repo, "service_b/helpers.py", "def ping() -> int:\n    return 1\n")

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    assert not any(
        e.source_file == "service_a/main.py"
        and e.target_file == "service_b/helpers.py"
        and e.confidence == "direct"
        for e in res.edges
    )
    assert any("pythonpath" in w for w in res.warnings)

    # Standalone pytest pythonpath resolves test imports without leaking into production files.
    repo2 = tmp_path / "repo2"
    _write(
        repo2,
        "pyproject.toml",
        "[project]\nname='py2'\n[tool.pytest.ini_options]\npythonpath = ['backend']\n",
    )
    _write(repo2, "backend/auth.py", "def check() -> bool:\n    return True\n")
    _write(
        repo2,
        "prod/use.py",
        "from auth import check\n\ndef p() -> bool:\n    return check()\n",
    )
    _write(
        repo2,
        "tests/test_auth.py",
        "from auth import check\n\ndef test_c() -> None:\n    assert check()\n",
    )

    facts2 = index_repo(repo2)
    res2 = resolve_references(facts2, repo2)
    assert any(
        e.source_file == "tests/test_auth.py"
        and e.target_file == "backend/auth.py"
        and e.confidence == "direct"
        for e in res2.edges
    )
    assert not any(
        e.source_file == "prod/use.py"
        and e.target_file == "backend/auth.py"
        and e.confidence == "direct"
        for e in res2.edges
    )

    # Oversized (>1 MiB) Python file skipped by indexer is not re-read by python_roots.
    from blastradius.python_roots import build_contexts

    (repo2 / "big.py").write_bytes(
        b"import sys\nsys.path.insert(0, 'backend')\n" + b"# x\n" * 400_000
    )
    facts_big = index_repo(repo2)
    ctx_big = build_contexts(repo2, facts_big)
    assert "big.py" not in ctx_big or ctx_big["big.py"].search_roots == ()


def test_fastapi_direct_import_router_mount_uses_scoped_python_roots(tmp_path: Path) -> None:
    """from routers.assets import router + app.include_router resolves from monorepo root."""
    repo = tmp_path / "repo"
    _write(
        repo,
        "backend/main.py",
        "import os, sys\n"
        "sys.path.insert(0, os.path.dirname(__file__))\n"
        "from fastapi import FastAPI\n"
        "from routers.assets import router\n"
        "app = FastAPI()\n"
        'app.include_router(router, prefix="/api/assets")\n',
    )
    _write(
        repo,
        "backend/routers/assets.py",
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        '@router.get("")\ndef list_assets() -> list:\n    return []\n',
    )

    facts = index_repo(repo)
    res = resolve_references(facts, repo)
    mounted = [
        ep
        for eps in res.resolved_routes.values()
        for ep in eps
        if ep.file == "backend/routers/assets.py"
    ]
    assert any(ep.method == "GET" and ep.path == "/api/assets" for ep in mounted), mounted


def test_four_file_default_barrel_chain_and_cycle_guard(tmp_path: Path) -> None:
    """a -> b -> c -> d resolves concretely to d.ts (never c.ts); cycles never emit direct."""
    for order in ("forward", "reverse"):
        repo = tmp_path / order
        if order == "forward":
            _write(
                repo,
                "a.ts",
                "import target from './b';\nexport function run() { return target(); }\n",
            )
            _write(repo, "b.ts", "import x from './c';\nexport default x;\n")
            _write(repo, "c.ts", "import y from './d';\nexport default y;\n")
            _write(repo, "d.ts", "export default function target() { return 1; }\n")
        else:
            _write(
                repo,
                "z_a.ts",
                "import target from './y_b';\nexport function run() { return target(); }\n",
            )
            _write(repo, "y_b.ts", "import x from './x_c';\nexport default x;\n")
            _write(repo, "x_c.ts", "import y from './w_d';\nexport default y;\n")
            _write(repo, "w_d.ts", "export default function target() { return 1; }\n")

        facts = index_repo(repo)
        res = resolve_references(facts, repo)
        src = "a.ts" if order == "forward" else "z_a.ts"
        dst = "d.ts" if order == "forward" else "w_d.ts"
        mid = "c.ts" if order == "forward" else "x_c.ts"
        call_edges = _target_edges(res, src)
        assert any(
            e["target_file"] == dst and e["confidence"] == "direct" for e in call_edges
        ), call_edges
        assert not any(
            e["target_file"] == mid and e["confidence"] == "direct" for e in call_edges
        )

    cyc = tmp_path / "cycle"
    _write(cyc, "a.ts", "import b from './b';\nexport default b;\n")
    _write(cyc, "b.ts", "import a from './a';\nexport default a;\n")
    _write(cyc, "use.ts", "import x from './a';\nexport function call() { return x(); }\n")
    cyc_res = resolve_references(index_repo(cyc), cyc)
    assert not any(
        e.source_file == "use.ts" and e.target_file == "b.ts" and e.confidence == "direct"
        for e in cyc_res.edges
    )
