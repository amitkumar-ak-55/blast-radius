"""Tests for TypeScript/TSX indexing, module resolution, and trace_error."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from blastradius.indexer import MAX_FILE_BYTES, index_repo, parse_file
from blastradius.server import (
    _graph_cache,
    mcp,
    run_get_blast_radius,
    run_get_symbol_callers,
    run_get_type_definition,
    run_trace_error,
    trace_error as mcp_trace_error,
)

FIXTURE_ROOT = Path(__file__).resolve().parent / "fixtures"
MINI_REPO = FIXTURE_ROOT / "mini_repo"
MINI_TS_REPO = FIXTURE_ROOT / "mini_ts_repo"
EXPECTED_TS = json.loads((FIXTURE_ROOT / "expected_outputs_ts.json").read_text(encoding="utf-8"))


def _ts_copy(tmp_path: Path) -> Path:
    dest = tmp_path / "mini_ts_repo"
    shutil.copytree(MINI_TS_REPO, dest)
    return dest


def test_ts_fixture_exact_callers_blast_and_typedefs(tmp_path: Path) -> None:
    """Verify TS/TSX barrel re-exports, @/ path aliases, inheritance, JSX, and interfaces."""
    repo = _ts_copy(tmp_path)

    for sym, key in (
        ("formatEmail", "callers_of_formatEmail"),
        ("UserCard", "callers_of_UserCard"),
        ("slugify", "callers_of_slugify"),
        ("audit", "callers_of_audit"),
    ):
        res = run_get_symbol_callers(sym, repo_path=str(repo))
        actual = [
            {
                "file": c["file"],
                "function": c["enclosing_function"],
                "confidence": c["confidence"],
            }
            for c in res["callers"]
        ]
        assert actual == EXPECTED_TS[key], f"Mismatch for {sym}"

    blast = run_get_blast_radius("src/utils/format.ts", "2-4", repo_path=str(repo))
    actual_aff = [
        {"file": a["file"], "function": a["function"], "confidence": a["confidence"]}
        for a in blast["affected"]
    ]
    assert actual_aff == EXPECTED_TS["blast_radius_of_formatEmail"]["affected"]
    assert [t["file"] for t in blast["test_files"]] == EXPECTED_TS[
        "blast_radius_of_formatEmail"
    ]["test_files"]

    typedef = run_get_type_definition("User", repo_path=str(repo))
    user_def = typedef["definitions"][0]
    exp_def = EXPECTED_TS["type_definition_of_User"]
    assert user_def["kind"] == exp_def["kind"]
    assert user_def["docstring"] == exp_def["docstring"]
    assert user_def["signature"] == exp_def["signature"]

    svc_def = run_get_type_definition("UserService", repo_path=str(repo))["definitions"][0]
    assert svc_def["base_classes"] == ["BaseService"]
    assert svc_def["docstring"] == "Persistence service for user records."


def test_ts_nodenext_js_import_commonjs_and_decorators(tmp_path: Path) -> None:
    """Support NodeNext .js->.ts specifiers, require(), and TS @Decorator edges."""
    (tmp_path / "dec.ts").write_text(
        "export function Injectable() { return (target: any) => target; }\n",
        encoding="utf-8",
    )
    (tmp_path / "core.ts").write_text(
        "export function compute(x: number): number { return x * 2; }\n",
        encoding="utf-8",
    )
    (tmp_path / "svc.ts").write_text(
        'import { Injectable } from "./dec.js";\n'
        'import { compute } from "./core.js";\n\n'
        "@Injectable()\n"
        "export class CalcService {\n"
        "  run(v: number): number {\n"
        "    return compute(v);\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (tmp_path / "legacy.js").write_text(
        'const { compute } = require("./core");\n'
        "function main() { return compute(3); }\n",
        encoding="utf-8",
    )

    callers = run_get_symbol_callers("compute", repo_path=str(tmp_path))
    assert callers["total_callers"] == 2
    assert {(c["file"], c["confidence"]) for c in callers["callers"]} == {
        ("legacy.js", "direct"),
        ("svc.ts", "direct"),
    }

    dec_blast = run_get_blast_radius("dec.ts", 1, repo_path=str(tmp_path))
    assert any(
        a["file"] == "svc.ts" and a["function"] == "CalcService"
        for a in dec_blast["affected"]
    )


def test_mixed_python_and_typescript_monorepo(tmp_path: Path) -> None:
    """Index Python backend and TS frontend together cleanly in a single repository."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "mono"\n', encoding="utf-8")
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "api.py").write_text(
        "def get_token(uid: str) -> str:\n    return uid\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "routes.py").write_text(
        "from backend.api import get_token\n\ndef route() -> str:\n    return get_token('1')\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "client.ts").write_text(
        "export function fetchToken(uid: string): string { return uid; }\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend" / "App.tsx").write_text(
        'import { fetchToken } from "./client";\n'
        "export function App() { return <div>{fetchToken('1')}</div>; }\n",
        encoding="utf-8",
    )

    py_callers = run_get_symbol_callers("get_token", repo_path=str(tmp_path))
    ts_callers = run_get_symbol_callers("fetchToken", repo_path=str(tmp_path))
    assert [c["file"] for c in py_callers["callers"]] == ["backend/routes.py"]
    assert [c["file"] for c in ts_callers["callers"]] == ["frontend/App.tsx"]


def test_ts_bom_crlf_syntax_error_node_modules_and_guards(tmp_path: Path) -> None:
    """Verify TS enforces BOM+CRLF parity, syntax warnings, node_modules skip, and 1MB/NUL."""
    repo_lf = tmp_path / "lf"
    repo_crlf = tmp_path / "crlf"
    repo_lf.mkdir()
    repo_crlf.mkdir()

    files = {
        "util.ts": "export function ping(x: number): number {\n  return x + 1;\n}\n",
        "app.tsx": (
            'import { ping } from "./util";\n'
            "export function App() {\n  return <span>{ping(1)}</span>;\n}\n"
        ),
    }
    for rel, text in files.items():
        (repo_lf / rel).write_bytes(text.encode("utf-8"))
        (repo_crlf / rel).write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))

    lf_json = json.dumps(run_get_blast_radius("util.ts", "1-3", repo_path=str(repo_lf)))
    crlf_json = json.dumps(run_get_blast_radius("util.ts", "1-3", repo_path=str(repo_crlf)))
    assert lf_json == crlf_json

    # Ignored node_modules, >1MB TS file, binary TS file, and TS syntax error
    (repo_lf / "node_modules" / "pkg").mkdir(parents=True)
    (repo_lf / "node_modules" / "pkg" / "index.ts").write_text(
        "export function externalOnly() {}\n", encoding="utf-8"
    )
    (repo_lf / "broken.ts").write_text("export function broken( {", encoding="utf-8")
    (repo_lf / "huge.ts").write_bytes(b"// x\n" * ((MAX_FILE_BYTES // 5) + 50))
    (repo_lf / "bin.ts").write_bytes(b"export const x = 1;\x00\x01")

    indexed = index_repo(repo_lf)
    assert "node_modules/pkg/index.ts" not in indexed
    assert any("syntax error" in w for w in indexed["broken.ts"].warnings)
    assert any("oversized" in w for w in indexed["huge.ts"].warnings)
    assert any("binary" in w for w in indexed["bin.ts"].warnings)

    # Verify parse_file warns cleanly on non-UTF-8 TS
    bad_utf8 = repo_lf / "latin1.ts"
    bad_utf8.write_bytes(b"export const x = '\xff\xfe';\n")
    assert any("non-UTF-8" in w for w in parse_file(bad_utf8, repo_lf).warnings)


def test_trace_error_browser_python_firefox_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify trace_error parses browser/Python/Firefox stacks and enforces containment."""
    ts_repo = _ts_copy(tmp_path)
    abs_card = (ts_repo / "src" / "components" / "UserCard.tsx").resolve()
    outside = tmp_path / "secret.ts"
    outside.write_text("export function secret() {}\n", encoding="utf-8")

    # 1. Mixed Vite URL, webpack-internal, absolute repo path, node_modules, and escape attempt
    browser_trace = (
        "TypeError: Cannot read properties of undefined\n"
        "    at formatEmail (http://localhost:5173/src/utils/format.ts?t=99:3:10)\n"
        f"    at UserCard ({abs_card}:10:15)\n"
        "    at render (http://localhost:5173/node_modules/react-dom/index.js:50:3)\n"
        "    at anon (<anonymous>:1:1)\n"
        f"    at leak ({outside}:1:1)\n"
        "    at escape (../../secret.ts:1:1)\n"
    )
    res = run_trace_error(browser_trace, repo_path=str(ts_repo))
    assert res["total_frames"] == 6
    assert res["in_repo_frames"] == 2
    assert res["external_frames"] == 4
    assert [(f["file"], f["enclosing_function"]) for f in res["frames"]] == [
        ("src/utils/format.ts", "formatEmail"),
        ("src/components/UserCard.tsx", "UserCard"),
    ]
    assert "src/pages/ProfilePage.tsx" in {c["file"] for c in res["callers"]}
    assert {t["file"] for t in res["test_files"]} >= {
        "src/components/UserCard.test.tsx",
        "src/services/userService.test.ts",
    }
    # Host temp directory / absolute path must never leak in deterministic output
    serialized = json.dumps(res)
    assert tmp_path.resolve().as_posix() not in serialized
    assert str(ts_repo) not in serialized

    # 2. Firefox / Safari format (`symbol@path:line:col`) and Vite `/@fs/` filesystem URLs
    ff_res = run_trace_error(
        "formatEmail@webpack:///./src/utils/format.ts:3:10\n",
        repo_path=str(ts_repo),
    )
    assert ff_res["in_repo_frames"] == 1
    assert ff_res["frames"][0]["enclosing_function"] == "formatEmail"

    fs_url = (
        f"    at UserCard (http://localhost:5173/@fs/{abs_card.as_posix().lstrip('/')}:10:15)\n"
        if abs_card.as_posix().startswith("/")
        else f"    at UserCard (http://localhost:5173/@fs/{abs_card.as_posix()}:10:15)\n"
    )
    fs_res = run_trace_error(fs_url, repo_path=str(ts_repo))
    assert fs_res["in_repo_frames"] == 1
    assert fs_res["frames"][0]["file"] == "src/components/UserCard.tsx"

    # 3. Python traceback against mini_repo copy
    py_repo = tmp_path / "mini_repo"
    shutil.copytree(MINI_REPO, py_repo)
    py_trace = (
        "Traceback (most recent call last):\n"
        f'  File "{(py_repo / "routes.py").resolve()}", line 20, in handle_register\n'
        '  File "/usr/lib/python3.12/json/__init__.py", line 10, in loads\n'
    )
    py_res = run_trace_error(py_trace, repo_path=str(py_repo))
    assert py_res["in_repo_frames"] == 1
    assert py_res["external_frames"] == 1
    assert py_res["frames"][0]["enclosing_function"] == "handle_register"
    assert "cli.py" in {c["file"] for c in py_res["callers"]}
    assert "tests/test_routes.py" in {t["file"] for t in py_res["test_files"]}

    # 4. Symlink escape inside repo rejected by trace_error without OS symlink privilege
    escape_in_repo = (ts_repo / "escape.ts").resolve()
    outside_target = outside.resolve()
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        r = real_resolve(self, strict=strict)
        return outside_target if r == escape_in_repo else r

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    esc_res = run_trace_error("    at evil (escape.ts:1:1)\n", repo_path=str(ts_repo))
    assert esc_res["in_repo_frames"] == 0
    assert esc_res["external_frames"] == 1


def _run_coro_sync(coro: Any) -> Any:
    """Drive a non-blocking coroutine to completion without spawning an OS socket loop."""
    try:
        coro.send(None)
    except StopIteration as exc:
        return exc.value
    raise AssertionError("Expected coroutine to complete without yielding")


def test_trace_error_truncation_errors_and_mcp_registration(tmp_path: Path) -> None:
    """Verify confidence sorting before cap, structured errors, zero stdout, and tool wiring."""
    repo = tmp_path / "trunc_ts"
    repo.mkdir()
    (repo / "core.ts").write_text(
        "export function ping(): number { return 1; }\n",
        encoding="utf-8",
    )
    (repo / "direct_use.ts").write_text(
        'import { ping } from "./core";\nexport function d() { return ping(); }\n',
        encoding="utf-8",
    )
    (repo / "guess.ts").write_text(
        "export function g(x: any) { return x.ping(); }\n",
        encoding="utf-8",
    )

    _graph_cache.clear()
    capped: dict[str, Any] = run_trace_error(
        "    at ping (core.ts:1:10)\n", repo_path=str(repo), cap=1
    )
    assert capped["truncated"] is True
    assert capped["total_callers"] == 2
    assert len(capped["callers"]) == 1
    assert capped["callers"][0]["confidence"] == "direct"
    assert capped["callers"][0]["file"] == "direct_use.ts"

    # Empty traceback -> structured error; unparseable text -> warning
    err = run_trace_error("   ", repo_path=str(repo))
    assert err["truncated"] is False
    assert "error" in err and err["error"]

    no_frames = run_trace_error("Something went wrong with no stack frames", repo_path=str(repo))
    assert no_frames["total_frames"] == 0
    assert any("no stack frames" in w for w in no_frames.get("warnings", []))

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        mcp_res = _run_coro_sync(
            mcp_trace_error("    at ping (core.ts:1:10)\n", repo_path=str(repo))
        )
    assert buf.getvalue() == ""
    assert mcp_res["in_repo_frames"] == 1
    assert "trace_error" in {t.name for t in mcp._tool_manager.list_tools()}


def test_jsx_raw_ampersand_text_and_attr_urls_parse_cleanly_while_real_errors_remain() -> None:
    """Raw '&' in JSX text/attrs recovers without masking real TS/JSX syntax errors."""
    from blastradius.ts_parser import parse_ts_source

    valid_jsx = (
        'import { helper } from "./helper";\n'
        "export function Banner({ saving }) {\n"
        "  const ok = saving && helper();\n"
        "  return (\n"
        "    <>\n"
        '      <img src="https://example.com/photo?auto=format&fit=crop&w=800&q=85" '
        'alt="hero" />\n'
        "      <p>Terms & Conditions</p>\n"
        "      <button disabled={saving}>{saving && <span>Wait</span>} Save & Continue</button>\n"
        "    </>\n"
        "  );\n"
        "}\n"
    )
    facts = parse_ts_source("src/Banner.jsx", valid_jsx, valid_jsx.splitlines())
    assert facts.parse_status == "ok", facts.warnings
    assert facts.warnings == []
    assert any(d.name == "Banner" for d in facts.definitions)
    assert any(c.raw_name == "helper" for c in facts.calls)

    broken_expr = "export const bad = a & ;\n"
    bad_facts = parse_ts_source("src/Broken.jsx", broken_expr, broken_expr.splitlines())
    assert bad_facts.parse_status == "parse_error_stale"
    assert any("syntax error" in w for w in bad_facts.warnings)

    unclosed = "export function Broken() { return <p>hi;\n"
    unclosed_facts = parse_ts_source("src/Unclosed.jsx", unclosed, unclosed.splitlines())
    assert unclosed_facts.parse_status == "parse_error_stale"
