"""Tests for blast.py, cache.py, server.py tools, truncation, and path resolution."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import sys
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
    get_symbol_context as mcp_get_symbol_context,
    mcp,
    resolve_repo_root,
    run_get_blast_radius,
    run_get_symbol_callers,
    run_get_symbol_context,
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
    assert "repo_root" not in res_abs
    assert tmp_path.resolve().as_posix() not in json.dumps(res_abs)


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
    assert (tmp_path / ".blastradius" / "cache.sqlite").is_file()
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
    (tmp_path / "a.py").write_text("def foo() -> int:\n    return 2\n", encoding="utf-8")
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
    """All tool calls emit zero bytes on stdout and MCPServer registers exact 5 tools."""
    (tmp_path / "x.py").write_text("def hello() -> None:\n    pass\n", encoding="utf-8")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        run_get_symbol_context("hello", repo_path=str(tmp_path))
        run_get_blast_radius("x.py", 1, repo_path=str(tmp_path))
        mcp_res = _run_coro_sync(mcp_get_blast_radius("x.py", 1, repo_path=str(tmp_path)))
        mcp_ctx = _run_coro_sync(mcp_get_symbol_context("hello", repo_path=str(tmp_path)))
    assert buf.getvalue() == ""
    assert mcp_res["source_definitions"][0]["name"] == "hello"
    assert mcp_ctx["symbol"] == "hello"
    assert mcp_ctx["definitions"][0]["name"] == "hello"

    tools = mcp._tool_manager.list_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "get_blast_radius",
        "get_symbol_context",
        "verify_edit_impact",
        "trace_error",
        "get_architecture_view",
    }
    schema_payload = json.dumps(
        [
            {"description": t.description, "inputSchema": t.parameters, "name": t.name}
            for t in tools
        ],
        sort_keys=True,
    )
    # Measured v0.5.0 9-tool baseline was 5040 chars (~1327 tokens); 5-tool surface must be lean.
    assert len(schema_payload) < 5040


def test_structured_errors_and_path_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing repo_root, invalid inputs, and out-of-repo paths return structured errors."""
    isolated = tmp_path / "no_markers"
    isolated.mkdir()
    monkeypatch.delenv("BLASTRADIUS_REPO_ROOT", raising=False)
    monkeypatch.chdir(isolated)

    # No repo_path / env / markers -> structured error (never guess cwd)
    for res in (
        run_get_symbol_callers("foo"),
        run_get_blast_radius("a.py", 1),
        run_get_type_definition("foo"),
    ):
        assert res["truncated"] is False
        assert "error" in res and res["error"]

    # Non-existent repo_path -> structured error
    missing_repo = run_get_symbol_callers("foo", repo_path=str(tmp_path / "does_not_exist"))
    assert missing_repo["truncated"] is False
    assert "error" in missing_repo

    # Path containment rejects traversal, external absolute paths, and invalid ranges
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def ok() -> None:\n    pass\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("def secret() -> None:\n    pass\n", encoding="utf-8")

    for bad_path in ("../outside.py", str(outside), ""):
        bad = run_get_blast_radius(bad_path, 1, repo_path=str(repo))
        assert bad["truncated"] is False
        assert bad["affected"] == []
        assert "error" in bad

    bad_scope = run_get_symbol_callers("ok", scope="../outside", repo_path=str(repo))
    assert bad_scope["truncated"] is False
    assert bad_scope["callers"] == []
    assert "error" in bad_scope

    bad_lines = run_get_blast_radius("mod.py", "10-5", repo_path=str(repo))
    assert bad_lines["truncated"] is False
    assert "error" in bad_lines


def test_symlink_escape_rejected_by_tools(tmp_path: Path) -> None:
    """File symlinks resolving outside repo_root are rejected with a structured error."""
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "secret.py"
    outside.write_text("def secret() -> None:\n    pass\n", encoding="utf-8")
    link = repo / "escape.py"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted in this Windows environment")

    res = run_get_blast_radius("escape.py", 1, repo_path=str(repo))
    assert res["truncated"] is False
    assert "outside" in res.get("error", "")


def test_byte_identical_deterministic_output_and_crlf_vs_lf(tmp_path: Path) -> None:
    """Identical repos in different dirs with LF vs CRLF+BOM emit byte-identical JSON."""
    repo_lf = tmp_path / "copy_alpha"
    repo_crlf = tmp_path / "copy_beta"
    repo_lf.mkdir()
    repo_crlf.mkdir()

    files = {
        "core.py": "def greet(name: str, count: int = 1) -> str:\n    return name * count\n",
        "use.py": "from core import greet\n\ndef run() -> str:\n    return greet('hi')\n",
        "test_use.py": (
            "from use import run\n\ndef test_run() -> None:\n    assert run() == 'hi'\n"
        ),
    }
    for rel, content in files.items():
        (repo_lf / rel).write_bytes(content.encode("utf-8"))
        crlf_bytes = b"\xef\xbb\xbf" + content.replace("\n", "\r\n").encode("utf-8")
        (repo_crlf / rel).write_bytes(crlf_bytes)

    alpha_callers = json.dumps(run_get_symbol_callers("greet", repo_path=str(repo_lf)))
    beta_callers = json.dumps(run_get_symbol_callers("greet", repo_path=str(repo_crlf)))
    assert alpha_callers == beta_callers

    alpha_blast = json.dumps(run_get_blast_radius("core.py", "1-2", repo_path=str(repo_lf)))
    beta_blast = json.dumps(run_get_blast_radius("core.py", "1-2", repo_path=str(repo_crlf)))
    assert alpha_blast == beta_blast

    alpha_typedef = run_get_type_definition("greet", repo_path=str(repo_lf))
    beta_typedef = run_get_type_definition("greet", repo_path=str(repo_crlf))
    assert json.dumps(alpha_typedef) == json.dumps(beta_typedef)
    assert list(alpha_typedef.keys()) == sorted(alpha_typedef.keys())
    params = alpha_typedef["definitions"][0]["parameter_annotations"]
    assert list(params.keys()) == ["count", "name"]
    assert tmp_path.resolve().as_posix() not in alpha_blast


def test_atomic_cache_write_and_stderr_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cache uses os.replace atomically, writes '*', and main() logs only to stderr."""
    (tmp_path / "a.py").write_text("def ping() -> None:\n    pass\n", encoding="utf-8")
    replace_calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def tracked_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_calls.append((str(src), str(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", tracked_replace)
    run_get_symbol_callers("ping", repo_path=str(tmp_path))

    assert (tmp_path / ".blastradius" / "cache.sqlite").is_file()
    assert any(dst.endswith(".gitignore") for _, dst in replace_calls)
    assert (tmp_path / ".blastradius" / ".gitignore").read_text(encoding="utf-8") == "*\n"
    assert list((tmp_path / ".blastradius").glob("*.tmp")) == []

    import blastradius.server as srv

    monkeypatch.setattr(srv.mcp, "run", lambda: None)
    buf_out = io.StringIO()
    with contextlib.redirect_stdout(buf_out):
        srv.main()
    assert buf_out.getvalue() == ""
    stream_handlers = [
        h for h in logging.getLogger().handlers if isinstance(h, logging.StreamHandler)
    ]
    assert stream_handlers
    assert all(h.stream is sys.stderr for h in stream_handlers)


def test_symlink_escape_rejected_without_os_privilege(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Symlink containment check rejects resolved escape targets even without OS symlinks."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod.py").write_text("def ok() -> None:\n    pass\n", encoding="utf-8")
    escape = (repo / "escape.py").resolve()
    outside = (tmp_path / "outside.py").resolve()
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        resolved = real_resolve(self, strict=strict)
        return outside if resolved == escape else resolved

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    res = run_get_blast_radius("escape.py", 1, repo_path=str(repo))
    assert res["truncated"] is False
    assert "outside" in res.get("error", "")


def test_extract_mcp_roots_respects_client_capability(tmp_path: Path) -> None:
    """Do not send roots/list unless client declared roots capability."""
    from types import SimpleNamespace

    from blastradius.server import _extract_mcp_roots

    called = False

    class _NoRootsSession:
        def check_client_capability(self, _cap: object) -> bool:
            return False

        async def list_roots(self) -> object:
            nonlocal called
            called = True
            return SimpleNamespace(roots=[])

    assert _run_coro_sync(_extract_mcp_roots(SimpleNamespace(session=_NoRootsSession()))) == []
    assert called is False

    class _WithRootsSession:
        def check_client_capability(self, _cap: object) -> bool:
            return True

        async def list_roots(self) -> object:
            return SimpleNamespace(roots=[SimpleNamespace(uri=tmp_path.resolve().as_uri())])

    roots = _run_coro_sync(_extract_mcp_roots(SimpleNamespace(session=_WithRootsSession())))
    assert roots == [tmp_path.resolve()]
