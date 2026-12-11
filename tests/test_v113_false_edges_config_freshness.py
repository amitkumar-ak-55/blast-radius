"""Adversarial tests for v1.1.3 false-edge, config-freshness, and ambiguity fixes."""

from __future__ import annotations

import json
from pathlib import Path

from blastradius.cache import (
    _CACHE_VERSION,
    deserialize_file_facts,
    serialize_file_facts,
)
from blastradius.graph import BlastGraph
from blastradius.indexer import CallSite, Definition, FileFacts, index_repo
from blastradius.resolver import ResolutionResult, resolve_references
from blastradius.server import _graph_cache, ensure_graph_state


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _callers(graph: BlastGraph, symbol: str) -> list[dict[str, object]]:
    return [
        {
            "confidence": caller.confidence,
            "file": caller.file,
            "function": caller.enclosing_function,
        }
        for caller in graph.get_callers(symbol)
    ]


def test_python_parameter_and_local_shadowing_never_emit_direct_edges(
    tmp_path: Path,
) -> None:
    """A parameter or local binding named like an import suppresses direct calls."""
    _write(
        tmp_path / "logic.py",
        "def work() -> str:\n"
        "    return 'imported'\n",
    )
    _write(
        tmp_path / "service.py",
        "from logic import work\n\n"
        "def run(work) -> str:\n"
        "    return work()\n\n"
        "def run_local() -> str:\n"
        "    work = lambda: 'local'\n"
        "    return work()\n",
    )

    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)
    callers = _callers(graph, "logic.work")

    assert callers, "shadowed calls remain visible as name-match-only candidates"
    assert all(caller["confidence"] != "direct" for caller in callers)
    assert all(caller["confidence"] == "name-match-only" for caller in callers)


def test_typescript_parameter_and_local_shadowing_never_emit_direct_edges(
    tmp_path: Path,
) -> None:
    """TS parameter and const bindings shadow an imported function name."""
    _write(
        tmp_path / "logic.ts",
        "export function work(): string {\n"
        "  return 'imported';\n"
        "}\n",
    )
    _write(
        tmp_path / "service.ts",
        'import { work } from "./logic";\n\n'
        "export function run(work: () => string): string {\n"
        "  return work();\n"
        "}\n\n"
        "export function runLocal(): string {\n"
        '  const work = () => "local";\n'
        "  return work();\n"
        "}\n",
    )

    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)
    callers = _callers(graph, "logic.work")

    assert callers, "shadowed TS calls remain name-match-only candidates"
    assert all(caller["confidence"] != "direct" for caller in callers)


def test_js_dotted_call_is_not_a_caller_of_same_named_python_function(
    tmp_path: Path,
) -> None:
    """Cross-language ordinary call resolution must not invent an edge."""
    _write(
        tmp_path / "logic.py",
        "def work() -> str:\n"
        "    return 'python'\n",
    )
    _write(
        tmp_path / "app.js",
        "export function run(obj) {\n"
        "  return obj.work();\n"
        "}\n",
    )

    facts = index_repo(tmp_path)
    graph = BlastGraph(resolve_references(facts, tmp_path), facts)

    assert all(caller["file"] != "app.js" for caller in _callers(graph, "logic.work"))


def test_eight_level_ts_barrel_chain_and_cycles_terminate(tmp_path: Path) -> None:
    """Re-export facts propagate through an 8-level barrel chain and cycles stop."""
    _write(
        tmp_path / "level1.ts",
        "export function target(): string {\n"
        "  return 'ok';\n"
        "}\n",
    )
    for level in range(2, 10):
        _write(
            tmp_path / f"level{level}.ts",
            f'export * from "./level{level - 1}";\n',
        )
    _write(
        tmp_path / "consumer.ts",
        'import { target } from "./level9";\n\n'
        "export function use(): string {\n"
        "  return target();\n"
        "}\n",
    )
    _write(
        tmp_path / "cycle_a.ts",
        'export * from "./cycle_b";\n'
        "export function aFn(): string {\n"
        "  return 'a';\n"
        "}\n",
    )
    _write(
        tmp_path / "cycle_b.ts",
        'export * from "./cycle_a";\n'
        "export function bFn(): string {\n"
        "  return 'b';\n"
        "}\n",
    )
    _write(
        tmp_path / "cycle_consumer.ts",
        'import { aFn, bFn } from "./cycle_a";\n\n'
        "export function useBoth(): string {\n"
        "  return aFn() + bFn();\n"
        "}\n",
    )

    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    graph = BlastGraph(res, facts)

    target_callers = _callers(graph, "level1.target")
    assert any(
        caller["file"] == "consumer.ts"
        and caller["confidence"] in ("direct", "via-import")
        for caller in target_callers
    )
    assert any(caller["file"] == "cycle_consumer.ts" for caller in _callers(graph, "cycle_a.aFn"))
    assert any(caller["file"] == "cycle_consumer.ts" for caller in _callers(graph, "cycle_b.bFn"))


def test_editing_only_tsconfig_paths_rebuilds_the_live_graph(tmp_path: Path) -> None:
    """Config-only edits reuse facts but re-run resolution against the new paths."""
    _write(
        tmp_path / "src" / "util.ts",
        "export function target(): string {\n"
        "  return 'one';\n"
        "}\n",
    )
    _write(
        tmp_path / "src2" / "util.ts",
        "export function target(): string {\n"
        "  return 'two';\n"
        "}\n",
    )
    _write(
        tmp_path / "app" / "main.ts",
        'import { target } from "@lib/util";\n\n'
        "export function run(): string {\n"
        "  return target();\n"
        "}\n",
    )
    config_path = tmp_path / "tsconfig.json"
    _write(
        config_path,
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src/*"]}}}),
    )

    _graph_cache.clear()
    graph_one, _, _ = ensure_graph_state(tmp_path)
    assert any(
        caller["file"] == "app/main.ts" for caller in _callers(graph_one, "src.util.target")
    )

    _write(
        config_path,
        json.dumps({"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["src2/*"]}}}),
    )
    graph_two, warnings, _ = ensure_graph_state(tmp_path)
    assert graph_two is not graph_one
    assert not any(
        caller["file"] == "app/main.ts" for caller in _callers(graph_two, "src.util.target")
    )
    assert any(
        caller["file"] == "app/main.ts" for caller in _callers(graph_two, "src2.util.target")
    )
    assert all("import resolution work cap" not in warning for warning in warnings)

    config_path.unlink()
    graph_three, _, _ = ensure_graph_state(tmp_path)
    assert not any(
        caller["file"] == "app/main.ts" and caller["confidence"] == "direct"
        for symbol in ("src.util.target", "src2.util.target")
        for caller in _callers(graph_three, symbol)
    )


def test_fastapi_router_mounted_under_two_prefixes_retains_both(tmp_path: Path) -> None:
    """A router included under /v1 and /v2 exposes both route paths."""
    _write(
        tmp_path / "routers.py",
        "from fastapi import APIRouter\n\n"
        "router = APIRouter()\n\n"
        "@router.get('/items')\n"
        "def list_items() -> dict[str, str]:\n"
        "    return {'ok': 'yes'}\n",
    )
    _write(
        tmp_path / "main.py",
        "from fastapi import FastAPI\n"
        "from routers import router\n\n"
        "app = FastAPI()\n"
        "app.include_router(router, prefix='/v1')\n"
        "app.include_router(router, prefix='/v2')\n",
    )

    facts = index_repo(tmp_path)
    res = resolve_references(facts, tmp_path)
    endpoints = [
        endpoint
        for entries in res.resolved_routes.values()
        for endpoint in entries
        if endpoint.symbol == "routers.list_items"
    ]
    paths = {endpoint.path for endpoint in endpoints}

    assert paths == {"/v1/items", "/v2/items"}
    assert any("multiple prefixes" in warning for warning in res.warnings)


def test_graph_identity_collision_is_recorded_and_warned() -> None:
    """Distinct files claiming one qualified name keep both declarations and warn."""
    first = FileFacts(
        file="a.py",
        definitions=[
            Definition(
                name="Thing",
                qualified_name="shared.Thing",
                file="a.py",
                line_start=1,
                line_end=2,
                kind="class",
                signature="class Thing",
                docstring="",
            )
        ],
    )
    second = FileFacts(
        file="b.py",
        definitions=[
            Definition(
                name="Thing",
                qualified_name="shared.Thing",
                file="b.py",
                line_start=1,
                line_end=2,
                kind="class",
                signature="class Thing",
                docstring="",
            )
        ],
    )
    facts = {"a.py": first, "b.py": second}

    graph = BlastGraph(ResolutionResult(edges=[], reexport_aliases={}), facts)

    assert graph.identity_collisions == {"shared.Thing": ["a.py", "b.py"]}
    definitions = graph.find_definitions("shared.Thing")
    assert [(d.file, d.name) for d in definitions] == [
        ("a.py", "shared.Thing"),
        ("b.py", "shared.Thing"),
    ]
    assert len({d.key for d in definitions}) == 2
    assert any("ambiguous graph identity shared.Thing" in warning for warning in graph.warnings)


def test_graph_identity_collision_is_insertion_order_independent() -> None:
    """Collision definitions and node identities do not depend on insertion order."""

    def _facts(file: str) -> FileFacts:
        return FileFacts(
            file=file,
            definitions=[
                Definition(
                    name="Thing",
                    qualified_name="shared.Thing",
                    file=file,
                    line_start=1,
                    line_end=2,
                    kind="class",
                    signature="class Thing",
                    docstring="",
                )
            ],
        )

    forward = BlastGraph(
        ResolutionResult(edges=[], reexport_aliases={}),
        {"a.py": _facts("a.py"), "b.py": _facts("b.py")},
    )
    reverse = BlastGraph(
        ResolutionResult(edges=[], reexport_aliases={}),
        {"b.py": _facts("b.py"), "a.py": _facts("a.py")},
    )

    def _summary(graph: BlastGraph) -> list[tuple[str, str]]:
        return [(d.file, d.key) for d in graph.find_definitions("shared.Thing")]

    assert _summary(forward) == _summary(reverse)
    assert forward.identity_collisions == reverse.identity_collisions


def test_cache_v10_round_trip_preserves_shadowing_facts() -> None:
    """CallSite.locally_shadowed survives serialization at cache version 10."""
    facts = FileFacts(
        file="service.py",
        line_count=3,
        calls=[
            CallSite(
                raw_name="work",
                file="service.py",
                line=2,
                enclosing_function="run",
                locally_shadowed=True,
            )
        ],
    )

    raw = serialize_file_facts(facts)
    restored = deserialize_file_facts(raw)

    assert _CACHE_VERSION == 11
    assert restored.calls[0].locally_shadowed is True
    assert restored.calls[0].raw_name == "work"
