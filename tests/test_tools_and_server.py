"""Tests for blast.py, cache.py, server.py tools, truncation, and path resolution."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

import pytest

from blastradius.blast import compute_blast_radius, get_symbol_callers_result, parse_modified_lines
from blastradius.graph import build_graph
from blastradius.indexer import index_repo
from blastradius.resolver import resolve_references
from blastradius.server import (
    _file_uri_to_path,
    _graph_cache,
    get_blast_radius as mcp_get_blast_radius,
    get_symbol_callers as mcp_get_symbol_callers,
    get_type_definition as mcp_get_type_definition,
    mcp,
    resolve_repo_root,
    run_get_blast_radius,
    run_get_symbol_callers,
    run_get_type_definition,
)


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    _graph_cache.clear()


def test_repo_root_resolution_priority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """repo_path arg > MCP roots > BLASTRADIUS_REPO_ROOT > upward .git/pyproject.toml."""
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    r3 = tmp_path / "r3"
    r4 = tmp_path / "r4"
    for d in (r1, r2, r3, r4):
        d.mkdir()
    (r4 / ".git").mkdir()
    nested = r4 / "pkg" / "sub"
    nested.mkdir(parents=True)

    monkeypatch.setenv("BLASTRADIUS_REPO_ROOT", str(r3))
    monkeypatch.chdir(nested)

    # 1. repo_path beats everything
    assert resolve_repo_root(str(r1), mcp_roots=[r2]) == r1.resolve()
    # 2. mcp_roots beats env var and cwd
    assert resolve_repo_root(None, mcp_roots=[r2]) == r2.resolve()
    # 3. BLASTRADIUS_REPO_ROOT beats cwd
    assert resolve_repo_root(None) == r3.resolve()
    # 4. Upward .git / pyproject.toml from cwd when env unset
    monkeypatch.delenv("BLASTRADIUS_REPO_ROOT")
    assert resolve_repo_root(None) == r4.resolve()


def test_windows_and_posix_file_uri_conversion() -> None:
    """file:// URIs convert cleanly to Path on both Windows and POSIX."""
    win_p = _file_uri_to_path("file:///D:/blastradius/repo")
    assert win_p == Path("D:/blastradius/repo")
    posix_p = _file_uri_to_path("file:///home/user/repo")
    assert posix_p == Path("/home/user/repo")


def test_windows_backslash_and_absolute_filepath_normalization(tmp_path: Path) -> None:
    """Windows backslashes and absolute paths normalize to POSIX relative paths."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    mod = pkg / "helper.py"
    mod.write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "from pkg.helper import greet\n\ndef run() -> str:\n    return greet()\n",
        encoding="utf-8",
    )

    res_backslash = run_get_blast_radius("pkg\\helper.py", 1, repo_path=str(tmp_path))
    assert res_backslash["source_definitions"][0]["file"] == "pkg/helper.py"
    assert res_backslash["affected"][0]["file"] == "app.py"

    res_abs = run_get_blast_radius(str(mod), 1, repo_path=str(tmp_path))
    assert res_abs["source_definitions"][0]["file"] == "pkg/helper.py"
    assert res_abs["repo_root"] == tmp_path.resolve().as_posix()


def test_modified_lines_formats_and_innermost_method(tmp_path: Path) -> None:
    """Line ranges, lists, decorator lines, and innermost method selection all work."""
    assert parse_modified_lines(5) == [5]
    assert parse_modified_lines([7, 5, 5]) == [5, 7]
    assert parse_modified_lines("5-7") == [5, 6, 7]
    with pytest.raises(ValueError):
        parse_modified_lines("10-5")
    with pytest.raises(ValueError):
        parse_modified_lines(0)

    (tmp_path / "models.py").write_text(
        "class Item:\n"
        "    def save(self) -> None:\n"
        "        pass\n"
        "    def delete(self) -> None:\n"
        "        pass\n",
        encoding="utf-8",
    )
    (tmp_path / "use.py").write_text(
        "from models import Item\n\n"
        "def do_delete(x: Item) -> None:\n"
        "    x.delete()\n",
        encoding="utf-8",
    )

    # Line 3 is inside Item.save, NOT Item.delete -> do_delete should NOT be affected
    res = run_get_blast_radius("models.py", 3, repo_path=str(tmp_path))
    assert [d["name"] for d in res["source_definitions"]] == ["save"]
    assert res["affected"] == []


def test_ambiguous_bare_name_grouped_and_sorted_before_truncation(tmp_path: Path) -> None:
    """Results sort direct -> via-import -> name-match-only BEFORE truncating at cap."""
    (tmp_path / "a.py").write_text("def process() -> None:\n    pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("def process() -> None:\n    pass\n", encoding="utf-8")

    # Create 55 noisy name-match-only callers and 2 direct callers in reverse file order
    noise_lines = ["def caller(x) -> None:"]
    for i in range(60):
        noise_lines.append(f"    x.process()  # {i}")
    (tmp_path / "z_noise.py").write_text("\n".join(noise_lines) + "\n", encoding="utf-8")
    (tmp_path / "z_direct.py").write_text(
        "from a import process\n\ndef entry() -> None:\n    process()\n",
        encoding="utf-8",
    )

    facts = index_repo(tmp_path)
    graph = build_graph(resolve_references(facts, tmp_path), facts)

    res = get_symbol_callers_result("process", graph, cap=50)
    assert res["ambiguous"] is True
    assert len(res["definitions"]) == 2
    assert res["truncated"] is True
    assert len(res["callers"]) == 50
    assert res["total_callers"] > 50
    # Even though z_direct.py sorts alphabetically after z_noise.py, direct comes FIRST!
    assert res["callers"][0]["confidence"] == "direct"
    assert res["callers"][0]["file"] == "z_direct.py"
    assert "a.process" in res["grouped_callers"]


def test_blast_radius_truncation_order(tmp_path: Path) -> None:
    """get_blast_radius sorts by confidence before capping and sets truncated=True."""
    (tmp_path / "core.py").write_text("def ping() -> None:\n    pass\n", encoding="utf-8")
    (tmp_path / "mid.py").write_text(
        "from core import ping\n\ndef wrap() -> None:\n    ping()\n",
        encoding="utf-8",
    )
    lines = ["from mid import wrap\n"]
    for i in range(55):
        lines.append(f"def fn_{i:02d}() -> None:\n    wrap()\n")
    (tmp_path / "many.py").write_text("\n".join(lines), encoding="utf-8")

    facts = index_repo(tmp_path)
    graph = build_graph(resolve_references(facts, tmp_path), facts)
    res = compute_blast_radius("core.py", 1, graph, cap=50, repo_root=tmp_path)

    assert res["truncated"] is True
    assert res["total_affected"] == 56
    assert len(res["affected"]) == 50
    # Direct caller mid.wrap MUST be first before the 55 via-import callers
    assert res["affected"][0]["file"] == "mid.py"
    assert res["affected"][0]["confidence"] == "direct"
    assert all(a["confidence"] == "via-import" for a in res["affected"][1:])


def test_incremental_cache_update_and_readonly_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cache updates incrementally on file edit/delete and survives cache write failures."""
    (tmp_path / "a.py").write_text("def foo() -> int:\n    return 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "from a import foo\n\ndef bar() -> int:\n    return foo()\n",
        encoding="utf-8",
    )

    res1 = run_get_symbol_callers("foo", repo_path=str(tmp_path))
    assert res1["total_callers"] == 1
    assert (tmp_path / ".blastradius" / "cache.json").is_file()
    assert (tmp_path / ".blastradius" / ".gitignore").is_file()

    # Second call uses in-memory cache cleanly (no AttributeError!)
    res2 = run_get_symbol_callers("foo", repo_path=str(tmp_path))
    assert res2["total_callers"] == 1

    # Clear memory cache so disk cache path is exercised
    _graph_cache.clear()
    res3 = run_get_symbol_callers("foo", repo_path=str(tmp_path))
    assert res3["total_callers"] == 1

    # Add a new caller file and delete b.py
    (tmp_path / "b.py").unlink()
    (tmp_path / "c.py").write_text(
        "from a import foo\n\ndef baz() -> int:\n    return foo()\n",
        encoding="utf-8",
    )
    res4 = run_get_symbol_callers("foo", repo_path=str(tmp_path))
    assert [(c["file"], c["enclosing_function"]) for c in res4["callers"]] == [("c.py", "baz")]

    # Simulate read-only filesystem during save_cache -> warning returned, no crash
    import blastradius.server as srv

    monkeypatch.setattr(srv, "save_cache", lambda *_args, **_kwargs: False)
    _graph_cache.clear()
    res5 = run_get_type_definition("foo", repo_path=str(tmp_path))
    assert res5["definitions"][0]["name"] == "foo"
    assert any("in-memory" in w for w in res5.get("warnings", []))


def _run_coro_sync(coro):
    """Drive a non-blocking coroutine to completion without spawning an OS socket loop."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Expected coroutine to complete without yielding")


def test_zero_stdout_and_mcp_tool_registration(tmp_path: Path) -> None:
    """All tool calls emit zero bytes on stdout and MCPServer registers exact tool names."""
    (tmp_path / "x.py").write_text("def hello() -> None:\n    pass\n", encoding="utf-8")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        run_get_symbol_callers("hello", repo_path=str(tmp_path))
        run_get_blast_radius("x.py", 1, repo_path=str(tmp_path))
        run_get_type_definition("hello", repo_path=str(tmp_path))
        mcp_res = _run_coro_sync(mcp_get_blast_radius("x.py", 1, repo_path=str(tmp_path)))
        mcp_callers = _run_coro_sync(mcp_get_symbol_callers("hello", repo_path=str(tmp_path)))
        mcp_typedef = _run_coro_sync(mcp_get_type_definition("hello", repo_path=str(tmp_path)))
    assert buf.getvalue() == ""
    assert mcp_res["source_definitions"][0]["name"] == "hello"
    assert mcp_callers["symbol"] == "hello"
    assert mcp_typedef["definitions"][0]["name"] == "hello"

    tool_names = {t.name for t in mcp._tool_manager.list_tools()}
    assert {"get_symbol_callers", "get_blast_radius", "get_type_definition"}.issubset(tool_names)
