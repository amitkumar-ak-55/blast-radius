"""Tests for v0.6.0 graph Pareto traversal, LKG cache, node IDs, and FastAPI/Pydantic."""

from __future__ import annotations

import json
from pathlib import Path

from blastradius.graph import BlastGraph
from blastradius.indexer import FileFacts, index_repo, parse_file
from blastradius.resolver import ResolutionResult, ResolvedEdge, resolve_references
from blastradius.server import _graph_cache, run_get_blast_radius, run_get_type_definition


def test_pareto_label_dominance_preserves_min_depth_and_best_confidence() -> None:
    """Node with depth-1 name-match-only and deeper/better path keeps Layer 1 & propagates."""
    facts = {
        "target.py": FileFacts(file="target.py", line_count=5),
        "a.py": FileFacts(file="a.py", line_count=5),
        "b.py": FileFacts(file="b.py", line_count=5),
        "c.py": FileFacts(file="c.py", line_count=5),
        "d.py": FileFacts(file="d.py", line_count=5),
        "x.py": FileFacts(file="x.py", line_count=30),
        "y.py": FileFacts(file="y.py", line_count=10),
        "fac.py": FileFacts(file="fac.py", line_count=10),
        "z.py": FileFacts(file="z.py", line_count=20),
        "w.py": FileFacts(file="w.py", line_count=10),
    }
    from blastradius.indexer import Definition

    for mod, f, ln in (
        ("target.target_fn", "target.py", 1),
        ("a.step_a", "a.py", 1),
        ("b.step_b", "b.py", 1),
        ("c.step_c", "c.py", 1),
        ("d.step_d", "d.py", 1),
        ("x.entry_x", "x.py", 2),
        ("y.downstream_y", "y.py", 2),
        ("fac.closure", "fac.py", 2),
        ("z.entry_z", "z.py", 2),
        ("w.downstream_w", "w.py", 2),
    ):
        facts[f].definitions.append(
            Definition(
                name=mod.rsplit(".", 1)[-1],
                qualified_name=mod,
                file=f,
                line_start=ln,
                line_end=ln + 3,
                kind="function",
                signature=f"def {mod.rsplit('.', 1)[-1]}()",
                docstring="",
            )
        )

    # X has depth-1 name-match-only (line 5) AND depth-5 chain via direct edges (line 20).
    # Z has depth-1 name-match-only (line 4) AND depth-1 direct via transparent depends_factory.
    edges = [
        ResolvedEdge(
            "x.py", "x.entry_x", 5, "target.py", "target.target_fn", "call", "name-match-only"
        ),
        ResolvedEdge("x.py", "x.entry_x", 20, "d.py", "d.step_d", "call", "direct"),
        ResolvedEdge("d.py", "d.step_d", 2, "c.py", "c.step_c", "call", "direct"),
        ResolvedEdge("c.py", "c.step_c", 2, "b.py", "b.step_b", "call", "direct"),
        ResolvedEdge("b.py", "b.step_b", 2, "a.py", "a.step_a", "call", "direct"),
        ResolvedEdge("a.py", "a.step_a", 2, "target.py", "target.target_fn", "call", "direct"),
        ResolvedEdge("y.py", "y.downstream_y", 3, "x.py", "x.entry_x", "call", "direct"),
        # Z via transparent depends_factory + depth-1 name-match-only
        ResolvedEdge(
            "z.py", "z.entry_z", 4, "target.py", "target.target_fn", "call", "name-match-only"
        ),
        ResolvedEdge(
            "fac.py",
            "fac.closure",
            3,
            "target.py",
            "target.target_fn",
            "depends_factory",
            "direct",
        ),
        ResolvedEdge("z.py", "z.entry_z", 15, "fac.py", "fac.closure", "depends_inject", "direct"),
        ResolvedEdge("w.py", "w.downstream_w", 3, "z.py", "z.entry_z", "call", "direct"),
    ]
    graph = BlastGraph(ResolutionResult(edges=edges, reexport_aliases={}), facts)
    affected = {a.qualified_name: a for a in graph.get_reverse_dependencies("target.target_fn")}

    # X lands in Layer 1 (min_depth == 1), upgrades confidence, never mixes path fields
    assert affected["x.entry_x"].depth == 1
    assert affected["x.entry_x"].confidence == "via-import"
    assert affected["x.entry_x"].best_depth == 5
    assert affected["x.entry_x"].callsite_line == 20
    # Downstream Y receives via-import instead of getting stuck at name-match-only
    assert affected["y.downstream_y"].confidence == "via-import"

    # Z lands in Layer 1 (min_depth == 1) with best_confidence == "direct" from line 15
    assert affected["z.entry_z"].depth == 1
    assert affected["z.entry_z"].confidence == "direct"
    assert affected["z.entry_z"].callsite_line == 15
    assert affected["w.downstream_w"].confidence == "via-import"


def test_lkg_cache_preserves_edges_on_python_and_ts_syntax_errors(tmp_path: Path) -> None:
    """Mid-edit SyntaxError and TS tree.has_error preserve cache and report stale_files."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='lkg'\n", encoding="utf-8")
    py_core = tmp_path / "core.py"
    py_caller = tmp_path / "caller.py"
    ts_util = tmp_path / "util.ts"
    ts_app = tmp_path / "app.tsx"

    py_core.write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    py_caller.write_text(
        "from core import compute\n\ndef run() -> int:\n    return compute(2)\n",
        encoding="utf-8",
    )
    ts_util.write_text(
        "export function fmt(s: string): string {\n  return s.trim();\n}\n",
        encoding="utf-8",
    )
    ts_app.write_text(
        'import { fmt } from "./util";\n'
        'export function App() {\n  return <span>{fmt("x")}</span>;\n}\n',
        encoding="utf-8",
    )

    _graph_cache.clear()
    ok_py = run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    assert ok_py["stale_files"] == []
    assert any(a["file"] == "caller.py" for a in ok_py["affected"])

    # Break Python caller AND TS app (Tree-sitter still partially recovers broken TSX!)
    py_caller.write_text(
        "from core import compute\n\ndef run(:\n    return compute(2)\n",
        encoding="utf-8",
    )
    ts_app.write_text(
        'import { fmt } from "./util";\nexport function Broken( { return <span>; }\n',
        encoding="utf-8",
    )

    stale_py = run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    assert any(a["file"] == "caller.py" for a in stale_py["affected"])
    assert {s["file"] for s in stale_py["stale_files"]} == {"app.tsx", "caller.py"}

    stale_ts = run_get_blast_radius("util.ts", 1, repo_path=str(tmp_path))
    assert any(a["file"] == "app.tsx" and a["function"] == "App" for a in stale_ts["affected"])
    assert {s["file"] for s in stale_ts["stale_files"]} == {"app.tsx", "caller.py"}

    # Verify disk cache still holds the LKG hashes/facts, not broken syntax
    disk_cache = json.loads((tmp_path / ".blastradius" / "cache.json").read_text(encoding="utf-8"))
    assert any(d["name"] == "App" for d in disk_cache["files"]["app.tsx"]["facts"]["definitions"])

    # Fix syntax -> stale_files clears and new definition appears
    py_caller.write_text(
        "from core import compute\n\ndef run_fixed() -> int:\n    return compute(2)\n",
        encoding="utf-8",
    )
    ts_app.write_text(
        'import { fmt } from "./util";\n'
        'export function AppFixed() {\n  return <span>{fmt("x")}</span>;\n}\n',
        encoding="utf-8",
    )
    fixed_py = run_get_blast_radius("core.py", 1, repo_path=str(tmp_path))
    assert fixed_py["stale_files"] == []
    assert any(a["function"] == "run_fixed" for a in fixed_py["affected"])

    fixed_ts = run_get_blast_radius("util.ts", 1, repo_path=str(tmp_path))
    assert fixed_ts["stale_files"] == []
    assert any(a["function"] == "AppFixed" for a in fixed_ts["affected"])


def test_collision_free_node_ids_closures_hocs_and_overloads(tmp_path: Path) -> None:
    """Nested closures, anonymous defaults, memo(forwardRef), and TS overloads get clean IDs."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='ids'\n", encoding="utf-8")
    (tmp_path / "auth.py").write_text(
        "def require_a():\n"
        "    def checker(x: int) -> int:\n"
        "        return x\n"
        "    return checker\n\n"
        "def require_b():\n"
        "    def checker(x: int) -> int:\n"
        "        return x * 2\n"
        "    return checker\n",
        encoding="utf-8",
    )
    (tmp_path / "components").mkdir()
    (tmp_path / "components" / "IconBtn.tsx").write_text(
        "import React, { memo, forwardRef } from 'react';\n"
        "interface Props { label: string }\n"
        "export const IconBtn = memo(\n"
        "  forwardRef((props: Props, ref) => <button>{props.label}</button>)\n"
        ");\n",
        encoding="utf-8",
    )
    (tmp_path / "anon.tsx").write_text(
        "export default function() { return <div />; }\n",
        encoding="utf-8",
    )
    (tmp_path / "overloads.ts").write_text(
        "export function parse(x: string): number;\n"
        "export function parse(x: number): string;\n"
        "export function parse(x: string | number): number | string {\n"
        "  return x as any;\n"
        "}\n",
        encoding="utf-8",
    )

    py_facts = parse_file(tmp_path / "auth.py", tmp_path)
    py_qnames = [d.qualified_name for d in py_facts.definitions]
    assert "auth.require_a.<locals>.checker" in py_qnames
    assert "auth.require_b.<locals>.checker" in py_qnames
    assert len(py_qnames) == len(set(py_qnames))

    ts_hoc = parse_file(tmp_path / "components" / "IconBtn.tsx", tmp_path)
    assert [d.qualified_name for d in ts_hoc.definitions if d.kind == "function"] == [
        "components.IconBtn.IconBtn"
    ]

    ts_anon = parse_file(tmp_path / "anon.tsx", tmp_path)
    assert [d.qualified_name for d in ts_anon.definitions] == ["anon.default"]

    ts_ov = parse_file(tmp_path / "overloads.ts", tmp_path)
    parse_defs = [d for d in ts_ov.definitions if d.name == "parse"]
    assert len(parse_defs) == 1
    assert parse_defs[0].line_start == 1
    assert "string" in parse_defs[0].parameter_annotations["x"]
    assert "number" in parse_defs[0].parameter_annotations["x"]

    _graph_cache.clear()
    td = run_get_type_definition("components.IconBtn.IconBtn", repo_path=str(tmp_path))
    assert len(td["definitions"]) == 1


def test_fastapi_router_depends_closure_pydantic_and_cross_stack_multihop(tmp_path: Path) -> None:
    """FastAPI prefix/Depends/factory + Pydantic response_model + TS fetch + React multi-hop."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='fullstack'\n", encoding="utf-8")
    (tmp_path / "backend").mkdir()
    (tmp_path / "frontend").mkdir()

    (tmp_path / "backend" / "schemas.py").write_text(
        "from pydantic import BaseModel, ConfigDict, Field\n\n"
        "class TokenPayload(BaseModel):\n"
        "    model_config = ConfigDict(from_attributes=True)\n"
        "    sub: str\n"
        "    role: str = Field(default='member', alias='userRole')\n\n"
        "class AdminSummary(BaseModel):\n"
        "    ok: bool\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "deps.py").write_text(
        "from typing import Annotated\n"
        "from fastapi import Depends\n"
        "from backend.schemas import TokenPayload\n\n"
        "def get_current_user() -> TokenPayload:\n"
        "    return TokenPayload(sub='u1', role='admin')\n\n"
        "def require_role(required: str):\n"
        "    def checker(\n"
        "        user: Annotated[TokenPayload, Depends(get_current_user)]\n"
        "    ) -> TokenPayload:\n"
        "        if user.role != required:\n"
        "            raise ValueError('forbidden')\n"
        "        return user\n"
        "    return checker\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "routes.py").write_text(
        "from fastapi import APIRouter, Depends\n"
        "from backend.deps import require_role\n"
        "from backend.schemas import AdminSummary, TokenPayload\n\n"
        "router = APIRouter(prefix='/admin')\n\n"
        "@router.get('/summary', response_model=AdminSummary)\n"
        "def get_admin_summary(user: TokenPayload = Depends(require_role('admin'))):\n"
        "    return {'ok': user.role == 'admin'}\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "from backend.routes import router as admin_router\n\n"
        "app = FastAPI()\n"
        "app.include_router(admin_router, prefix='/api/v1')\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend" / "api.ts").write_text(
        "export async function fetchAdminSummary() {\n"
        "  return fetch('/api/v1/admin/summary', { method: 'GET' });\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend" / "AdminPage.tsx").write_text(
        'import { fetchAdminSummary } from "./api";\n'
        "export function AdminPage() {\n"
        "  return <div>{String(fetchAdminSummary())}</div>;\n"
        "}\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    # 1. Canonical FastAPI route + Pydantic model extracted cleanly
    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    assert "backend.schemas.TokenPayload" in res.pydantic_models
    pm = res.pydantic_models["backend.schemas.TokenPayload"]
    assert pm.from_attributes is True
    assert [(f.name, f.has_default, f.alias) for f in pm.fields] == [
        ("sub", False, ""),
        ("role", True, "userRole"),
    ]
    route_eps = res.resolved_routes[("backend/routes.py", 8, "backend.routes.get_admin_summary")]
    assert route_eps[0].path == "/api/v1/admin/summary"

    # 2. Editing require_role hits get_admin_summary at Layer 1 + AdminPage multi-hop
    role_blast = run_get_blast_radius("backend/deps.py", 8, repo_path=str(tmp_path))
    role_aff = {(a["file"], a["function"]): a["confidence"] for a in role_blast["affected"]}
    assert role_aff[("backend/routes.py", "get_admin_summary")] == "direct"
    assert ("frontend/api.ts", "fetchAdminSummary") in role_aff
    assert ("frontend/AdminPage.tsx", "AdminPage") in role_aff

    # 3. Editing TokenPayload hits deps.checker, routes, fetchAdminSummary, AdminPage
    tp_blast = run_get_blast_radius("backend/schemas.py", "3-6", repo_path=str(tmp_path))
    tp_files = {a["file"] for a in tp_blast["affected"]}
    assert {
        "backend/deps.py",
        "backend/routes.py",
        "frontend/api.ts",
        "frontend/AdminPage.tsx",
    } <= tp_files

    # 4. Editing AdminSummary (response_model) hits route -> fetchAdminSummary -> AdminPage
    resp_blast = run_get_blast_radius("backend/schemas.py", "8-9", repo_path=str(tmp_path))
    resp_files = {a["file"] for a in resp_blast["affected"]}
    assert {"backend/routes.py", "frontend/api.ts", "frontend/AdminPage.tsx"} <= resp_files
