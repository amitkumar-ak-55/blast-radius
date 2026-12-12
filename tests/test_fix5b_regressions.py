"""Regression cases for Fix 5B soundness, freshness, and compact output."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from blastradius.blast import parse_modified_lines
from blastradius.compact_format import (
    project_blast_radius_compact,
    project_symbol_context_compact,
    project_verify_compact,
)
from blastradius.contract_checks import _has_unsafe_binding
from blastradius.extractors.nextjs_proxy import parse_app_router_catchall
from blastradius.indexer import _is_gitignored
from blastradius.python_root_evidence import _parse_pythonpath_py310
from blastradius.snapshot_service import _collect_config_hashes, ensure_graph_state
from blastradius.verify import collect_git_diff, parse_unified_diff


def _write(repo: Path, rel: str, text: str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_compact_payloads_always_include_truncated_and_preserve_caller() -> None:
    blast = project_blast_radius_compact({"affected": [], "total_affected": 0})
    assert blast["truncated"] is False
    assert project_verify_compact({})["truncated"] is False
    symbol = project_symbol_context_compact({
        "symbol": "f", "definitions": [], "callers": [
            {"file": "use.py", "line": 4, "confidence": "direct",
             "enclosing_function": "run"}
        ],
    })
    assert symbol["truncated"] is False
    assert symbol["callers_by_file"]["use.py"][0]["symbol"] == "run"


def test_compact_empty_truncated_affected_does_not_leak_objects() -> None:
    from blastradius.graph import AffectedInfo

    obj = AffectedInfo(file="hidden.py", function="f", qualified_name="hidden.f",
                       line=1, depth=1, confidence="direct", best_depth=1,
                       edge_type="call", callsite_file="hidden.py", callsite_line=1)
    result = project_blast_radius_compact(
        {"affected": [], "total_affected": 1, "truncated": True}, affected_objs=[obj]
    )
    assert result["sites_by_file"] == {}


@pytest.mark.parametrize("value", [[2.9, True], ["3"], [True]])
def test_modified_lines_rejects_non_integer_items(value: list[object]) -> None:
    with pytest.raises(ValueError):
        parse_modified_lines(value)


def test_star_import_and_tuple_binding_are_unsafe() -> None:
    import ast

    assert _has_unsafe_binding(ast.parse("from package import *\n"), "fn") == "star_import"
    assert _has_unsafe_binding(ast.parse("a, fn = values\n"), "fn") == "rebound_name"


def test_nearest_app_dir_and_proxy_binding() -> None:
    from blastradius.extractors.nextjs_proxy import extract_app_router_proxy_rewrites
    from blastradius.ts_parser import parse_ts_tree

    rel = "app/web/src/app/api/[...path]/route.ts"
    assert parse_app_router_catchall(rel) == ("/api", "path")
    sources = (
        "export async function GET(req, { params }) {"
        "return fetch(`http://backend/${other.path.join('/')}`); }",
        "export async function GET(req, { params }) {"
        "const path = ['fixed']; return fetch(`http://backend/${path.join('/')}`); }",
    )
    for source in sources:
        raw = source.encode()
        assert extract_app_router_proxy_rewrites(parse_ts_tree(rel, raw).root_node,
                                                 rel, raw) == []


def test_gitignore_anchor_and_segment_star() -> None:
    assert _is_gitignored("build/a.py", False, [("/build", False, True)])
    assert not _is_gitignored("src/build/a.py", False, [("/build", False, True)])
    assert _is_gitignored("docs/a.md", False, [("docs/*.md", False, False)])
    assert not _is_gitignored("docs/a/b.md", False, [("docs/*.md", False, False)])


def test_python310_multiline_pythonpath() -> None:
    text = "[tool.pytest.ini_options]\npythonpath = [\n  'src',\n  'tests',\n]\n"
    assert _parse_pythonpath_py310(text) == ["src", "tests"]


def test_same_size_same_mtime_edit_reindexes(tmp_path: Path) -> None:
    _write(tmp_path, "pyproject.toml", "[project]\nname='sample'\n")
    target = _write(tmp_path, "target.py", "def aaa(): return 1\n")
    graph, _, _ = ensure_graph_state(tmp_path)
    assert graph._file_facts["target.py"].definitions[0].name == "aaa"
    before = target.stat()
    target.write_text("def bbb(): return 1\n", encoding="utf-8")
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    graph, _, _ = ensure_graph_state(tmp_path)
    assert graph._file_facts["target.py"].definitions[0].name == "bbb"


def test_nested_dockerfile_changes_config_fingerprint(tmp_path: Path) -> None:
    dockerfile = _write(tmp_path, "apps/backend/Dockerfile", "EXPOSE 8000\n")
    first = _collect_config_hashes(tmp_path)
    dockerfile.write_text("EXPOSE 9000\n", encoding="utf-8")
    second = _collect_config_hashes(tmp_path)
    assert first["apps/backend/Dockerfile"] != second["apps/backend/Dockerfile"]


def test_quoted_diff_path_and_added_header_like_line(tmp_path: Path) -> None:
    diff = ('diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n'
            '--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n'
            '@@ -1 +1 @@\n-old\n+++ new\n')
    hunks, warnings = parse_unified_diff(diff, tmp_path)
    assert warnings == []
    assert len(hunks) == 1 and hunks[0].file == "café.py"
    assert hunks[0].lines == [1]


def test_subdirectory_git_diff_and_head_source(tmp_path: Path) -> None:
    from blastradius.repo_contract_checks import _load_git_head_source

    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "ci@example.com")
    _git(tmp_path, "config", "user.name", "CI")
    sub = tmp_path / "sub"
    file = _write(tmp_path, "sub/target.py", "def old(): pass\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    file.write_text("def new(): pass\n", encoding="utf-8")
    assert _load_git_head_source(sub, "target.py") == "def old(): pass\n"
    diff, warnings = collect_git_diff(sub)
    assert warnings == []
    hunks, warnings = parse_unified_diff(diff, sub)
    assert warnings == [] and [h.file for h in hunks] == ["target.py"]


def test_removed_python_import_does_not_confirm_break(tmp_path: Path) -> None:
    from blastradius.repo_contract_checks import run_repo_contract_checks

    _write(tmp_path, "pyproject.toml", "[project]\nname='sample'\n")
    _write(tmp_path, "old_mod.py", "def filter(fn, xs, extra): return xs\n")
    _write(tmp_path, "use.py", "def run(xs): return list(filter(None, xs))\n")
    result = run_repo_contract_checks(
        tmp_path,
        baseline_sources={
            "old_mod.py": "def filter(fn, xs): return xs\n",
            "use.py": "from old_mod import filter\ndef run(xs): return filter(None, xs)\n",
        },
    )
    assert result["overall_status"] != "confirmed_break"


def test_removed_tsx_import_and_wrapped_default_do_not_confirm_break() -> None:
    from blastradius.jsx_contract_checks import check_jsx_prop_contracts

    old = "export default function Button({ label }: { label: string }) { return <b>{label}</b> }"
    new = "const Button = ({ label }: { label: string }) => <b>{label}</b>; " \
          "export default React.memo(Button)"
    consumers = {"use.tsx": 'import Button from "./Button"; <Button label="x">hi</Button>;' }
    aliases = {"use.tsx": {"Button": ("Button.tsx", "default")}}
    findings = check_jsx_prop_contracts("Button.tsx", old, new, consumers, aliases)
    assert not [f for f in findings if f.status == "confirmed_break"]

    fc_old = "export const Comp: React.FC<{label: string}> = ({label}) => <b>{label}</b>"
    fc_new = "export const Comp: React.FC<{label: string}> = ({label}) => <i>{label}</i>"
    fc_consumers = {"use.tsx": '<Comp label="x">hi</Comp>'}
    fc_aliases = {"use.tsx": {"Comp": ("Comp.tsx", "Comp")}}
    findings = check_jsx_prop_contracts(
        "Comp.tsx", fc_old, fc_new, fc_consumers, fc_aliases
    )
    assert not [f for f in findings if f.status == "confirmed_break"]


def test_untracked_only_preserves_head_http_baseline(tmp_path: Path) -> None:
    from blastradius.repo_contract_checks import run_repo_contract_checks

    _write(tmp_path, "pyproject.toml", "[project]\nname='sample'\n")
    _write(tmp_path, "backend.py", "from fastapi import FastAPI\napp = FastAPI()\n"
           "@app.get('/users')\ndef users(): return []\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "ci@example.com")
    _git(tmp_path, "config", "user.name", "CI")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    _write(tmp_path, "new_dir/client.tsx", "export const load = () => fetch('/users');\n")
    result = run_repo_contract_checks(tmp_path)
    assert not any(f["reason"] == "no_baseline_available"
                   for f in result.get("findings", []))


def test_ts_project_scope_independent_of_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from blastradius.ts_project_scope import resolve_ts_projects_for_files

    _write(tmp_path, "tsconfig.json", '{"extends":"./tsconfig.base.json"}')
    _write(tmp_path, "tsconfig.base.json", '{"include":["src/*.ts"]}')
    _write(tmp_path, "src/a.ts", "export const a = 1;\n")
    monkeypatch.chdir(tmp_path.parent)
    result = resolve_ts_projects_for_files(tmp_path, ["src/a.ts"])
    assert dict(result["per_file"])["src/a.ts"]


def test_non_prisma_receiver_and_module_qualified_sqlalchemy(tmp_path: Path) -> None:
    from blastradius.indexer import index_repo
    from blastradius.resolver import resolve_references

    _write(tmp_path, "pyproject.toml", "[project]\nname='sample'\n")
    _write(tmp_path, "app.ts", "class S { run(data) { return this.user.update(data) } }\n")
    _write(tmp_path, "models.py", "from sqlalchemy.orm import DeclarativeBase\n"
           "class Base(DeclarativeBase): pass\n"
           "class User(Base):\n    __tablename__ = 'users'\n")
    _write(tmp_path, "use.py", "import models\nfrom sqlalchemy import select\n"
           "def run(): return select(models.User)\n")
    facts = index_repo(tmp_path)
    assert not any(r.table_name == "prisma:user" for r in facts["app.ts"].db_table_refs)
    assert any(r.table_name == "sym:models.User" for r in facts["use.py"].db_table_refs)
    resolved = resolve_references(facts, repo_root=tmp_path)
    assert any(e.target_file == "models.py" and e.source_file == "use.py"
               for e in resolved.edges)


def test_reverse_importers_use_context_root() -> None:
    from blastradius.indexer import FileFacts, ImportInfo
    from blastradius.python_roots import PythonExecutionContext
    from blastradius.resolver import _build_reverse_importers

    facts = {
        "a/use.py": FileFacts(
            file="a/use.py", imports=[ImportInfo("core", [("value", None)],
                                                 "a/use.py", 1, True)]
        ),
        "z/core.py": FileFacts(file="z/core.py"),
    }
    ctx = PythonExecutionContext("ctx", "a", ("z",), ())
    dependents = _build_reverse_importers(facts, {}, [], {"a/use.py": ctx})
    assert dependents["z/core.py"] == {"a/use.py"}


def test_transparent_depth_zero_site_is_preserved() -> None:
    from blastradius.graph import BlastGraph
    from blastradius.indexer import Definition, FileFacts
    from blastradius.resolver import ResolvedEdge, ResolutionResult

    target = Definition("target", "target.target", "target.py", 1, 1,
                        "function", "def target()", "")
    alias = Definition("alias", "alias.alias", "alias.py", 2, 2,
                       "function", "def alias()", "")
    facts = {
        "target.py": FileFacts(file="target.py", definitions=[target]),
        "alias.py": FileFacts(file="alias.py", definitions=[alias]),
    }
    edge = ResolvedEdge("alias.py", "alias.alias", 2, "target.py", "target.target",
                        "re_export", "direct")
    graph = BlastGraph(ResolutionResult(edges=[edge], reexport_aliases={}), facts)
    affected = graph.get_reverse_dependencies("target.target")
    assert any(a.qualified_name == "alias.alias" and a.sites
               and a.sites[0].depth == 0 for a in affected)


def test_mock_basename_collision_is_excluded() -> None:
    from blastradius.blast import _collect_lexical_rename_hits
    from blastradius.extractors.models import MockRef
    from blastradius.graph import BlastGraph
    from blastradius.indexer import Definition, FileFacts
    from blastradius.resolver import ResolutionResult

    target = Definition("thing", "pkg_a.thing.thing", "pkg_a/thing.ts", 1, 1,
                        "function", "function thing()", "")
    facts = {
        "pkg_a/thing.ts": FileFacts(file="pkg_a/thing.ts", language="typescript",
                                    definitions=[target]),
        "pkg_b/use.test.ts": FileFacts(
            file="pkg_b/use.test.ts", language="typescript",
            mock_refs=[MockRef("./thing", "", "pkg_b/use.test.ts", 2)]
        ),
    }
    graph = BlastGraph(ResolutionResult(edges=[], reexport_aliases={}), facts)
    hits: dict[tuple[object, ...], object] = {}
    _collect_lexical_rename_hits(graph, "pkg_a/thing.ts", ["pkg_a.thing.thing"], hits)
    assert hits == {}


def test_multiservice_hint_cannot_hide_other_service_drop() -> None:
    from blastradius.contract_checks import check_http_contract_diffs
    from blastradius.indexer import ContractEndpoint
    from blastradius.service_ownership import OwnershipIndex

    idx = OwnershipIndex()
    idx.service_roots = frozenset({"svc_a", "svc_b"})
    idx.file_service = {"svc_a/app.py": "svc_a", "svc_b/app.py": "svc_b"}
    idx.frontend_root_of_file = {"web/page.tsx": "web"}
    idx.frontend_service_hint = {"web": "svc_a"}
    ep_b = ContractEndpoint("http", "server", "GET", "/orders", "b.orders",
                            "svc_b/app.py", 1)
    client = ContractEndpoint("http", "client", "GET", "/orders", "web.load",
                              "web/page.tsx", 2)
    findings = check_http_contract_diffs((ep_b,), (), (client,), idx)
    assert len(findings) == 1 and findings[0].status == "confirmed_break"


def test_mcp_multiple_roots_require_selection(tmp_path: Path) -> None:
    from blastradius.server import resolve_repo_root

    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    with pytest.raises(ValueError, match="Multiple MCP roots"):
        resolve_repo_root(mcp_roots=[second, first])


def test_read_source_file_with_symlinked_root(tmp_path: Path) -> None:
    from blastradius.indexer import read_source_file

    root = tmp_path / "real"
    root.mkdir()
    _write(root, "src.py", "def f(): return 1\n")
    link = tmp_path / "alias"
    try:
        link.symlink_to(root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks unavailable")
    rel, source, _, warnings = read_source_file(link / "src.py", link)
    assert (rel, source, warnings) == ("src.py", "def f(): return 1\n", [])


def test_junction_fallback_uses_reparse_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat
    from types import SimpleNamespace
    from blastradius.indexer import _is_link_or_junction

    monkeypatch.setattr(os.path, "isjunction", None, raising=False)
    monkeypatch.setattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024, raising=False)
    monkeypatch.setattr(os, "lstat", lambda _path: SimpleNamespace(st_file_attributes=1024))
    assert _is_link_or_junction(tmp_path / "junction")


def test_pre_edit_snapshot_preserves_source_text(tmp_path: Path) -> None:
    from blastradius.cache import load_pre_edit_snapshot, record_pre_edit_snapshot
    from blastradius.indexer import FileFacts

    source = "def fn(x): return x\n"
    facts = FileFacts(file="target.py")
    assert record_pre_edit_snapshot(
        tmp_path, "target.py", "hash", facts, source=source,
        modified_lines=[1], change_type="signature", mutation_kind="breaking_change",
        target_symbols=[], predicted_sites=[], predicted_tests=[], breaking_files=[],
        risk_factors=[],
    )
    snap = load_pre_edit_snapshot(tmp_path, "target.py")
    assert snap is not None and snap["source"] == source
