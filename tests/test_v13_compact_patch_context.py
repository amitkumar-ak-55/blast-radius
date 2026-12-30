"""Regression tests for PR 2 (`feat/v1.3-compact-patch-context-and-routing`)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from blastradius.blast import _compute_blast_radius_full
from blastradius.call_sites import CallSiteRecord, merge_call_sites, site_to_dict
from blastradius.coverage_map import load_or_build_coverage_map
from blastradius.graph import BlastGraph
from blastradius.indexer import index_repo
from blastradius.resolver import resolve_references
from blastradius.server import _graph_cache, run_get_blast_radius


def _write(repo: Path, rel: str, text: str, *, crlf: bool = False) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = text.replace("\n", "\r\n") if crlf else text
    path.write_bytes(raw.encode("utf-8"))


def test_same_line_two_calls_and_multibyte_utf8_byte_offsets(tmp_path: Path) -> None:
    """Two calls on one line after multi-byte UTF-8 emit 2 occurrences with exact byte spans."""
    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "occ"\n')
    _write(repo, "core.py", "def f(x: int) -> int:\n    return x\n")
    _write(
        repo,
        "use.py",
        'from core import f\n\ndef run() -> int:\n    label = "🚀 café"; return f(1) + f(2)\n',
    )

    _graph_cache.clear()
    res = run_get_blast_radius("core.py", 1, repo_path=str(repo))
    use_entries = [a for a in res["affected"] if a["file"] == "use.py"]
    assert len(use_entries) == 1
    assert len(use_entries[0]["sites"]) == 2

    facts = index_repo(repo)
    graph = BlastGraph(resolve_references(facts, repo), facts, repo_root=repo)
    _, _, _, affected_objs, _ = _compute_blast_radius_full("core.py", 1, graph, repo_root=repo)
    sites = [a for a in affected_objs if a.file == "use.py"][0].sites
    assert len(sites) == 2
    assert sites[0].line == 4 and sites[1].line == 4
    line_bytes = (repo / "use.py").read_bytes().splitlines()[3]
    slices = [line_bytes[s.start_col : s.end_col].decode("utf-8") for s in sites]
    assert slices == ["f(1)", "f(2)"]
    assert site_to_dict(sites[0], "use.py", include_cols=True)["start_col"] == sites[0].start_col


def test_crlf_line_endings_preserve_exact_utf8_spans(tmp_path: Path) -> None:
    """CRLF source files preserve clean lines and accurate UTF-8 byte spans."""
    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "crlf"\n', crlf=True)
    _write(repo, "core.py", "def f(x: int) -> int:\n    return x\n", crlf=True)
    _write(
        repo,
        "use.py",
        'from core import f\n\ndef run() -> int:\n    s = "café"; return f(10) + f(20)\n',
        crlf=True,
    )

    facts = index_repo(repo)
    graph = BlastGraph(resolve_references(facts, repo), facts, repo_root=repo)
    _, _, _, affected_objs, _ = _compute_blast_radius_full("core.py", 1, graph, repo_root=repo)
    sites = [a for a in affected_objs if a.file == "use.py"][0].sites
    assert len(sites) == 2
    line_bytes = (repo / "use.py").read_bytes().splitlines()[3]
    assert not line_bytes.endswith(b"\r")
    assert [line_bytes[s.start_col : s.end_col].decode("utf-8") for s in sites] == [
        "f(10)",
        "f(20)",
    ]

    r1 = CallSiteRecord("direct", 1, "call", "use.py", 4, start_col=10, end_col=15)
    r2 = CallSiteRecord("direct", 1, "call", "use.py", 4, start_col=18, end_col=23)
    assert len(merge_call_sites([r1, r2])) == 2


def test_coverage_map_no_artifacts_fast_path_skips_index_and_unlink(tmp_path: Path) -> None:
    """When no coverage artifacts exist, return {} without building DeclarationIndex."""
    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "nocov"\n')
    _write(repo, "mod.py", "def f() -> int:\n    return 1\n")
    facts = index_repo(repo)

    with patch(
        "blastradius.coverage_map.DeclarationIndex",
        side_effect=AssertionError("DeclarationIndex should not be built when no artifacts exist"),
    ):
        assert load_or_build_coverage_map(repo, facts) == {}


def test_adaptive_windows_expand_only_non_unique_blocks_and_merge(tmp_path: Path) -> None:
    """Duplicate 3-line blocks expand to 5 lines while unique sites stay 1 line; overlaps merge."""
    from blastradius.patch_windows import build_adaptive_windows

    lines = [
        "def unique_top():",
        "    return 42",
        "# pad 1",
        "# pad 2",
        "def dup_block():",
        "    x = 1",
        "    call_target()",
        "    return x",
        "def marker_1(): pass",
        "# pad 3",
        "# pad 4",
        "def dup_block_2():",
        "    x = 1",
        "    call_target()",
        "    return x",
        "def marker_2(): pass",
        "# pad 5",
        "# pad 6",
        "def adjacent_a(): call_target()",
        "def adjacent_b(): call_target()",
    ]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    # Line 2 is unique at r=0 (1 line); lines 7 & 14 need r=2 (5 lines) for unique def;
    # lines 19 & 20 are adjacent r=0 windows that merge into one block.
    bundle = build_adaptive_windows(raw, [2, 7, 14, 19, 20])
    assert bundle.windows_omitted == 0
    by_target = {ln: (uniq, reason) for ln, uniq, reason in bundle.site_status}
    assert by_target[2] == (True, "")
    assert by_target[7] == (True, "")
    assert by_target[14] == (True, "")
    assert by_target[19] == (True, "")
    assert by_target[20] == (True, "")
    w_map = {t: w for w in bundle.windows for t in w.target_lines}
    assert len(w_map[2].lines) == 1
    assert len(w_map[7].lines) == 5
    assert len(w_map[14].lines) == 5
    assert w_map[19] is w_map[20]
    assert list(w_map[19].lines) == [
        "def adjacent_a(): call_target()",
        "def adjacent_b(): call_target()",
    ]


def test_adaptive_windows_minified_line_and_non_unique_cap() -> None:
    """Minified >max_window_chars line is omitted safely; non-unique at r=4 flags anchor_unique."""
    from blastradius.patch_windows import build_adaptive_windows

    minified = ("const a = " + "1+" * 2600 + "0;\n").encode("utf-8")
    b1 = build_adaptive_windows(minified, [1], max_window_chars=1200)
    assert b1.windows == ()
    assert b1.windows_omitted == 1
    assert b1.site_status == ((1, False, "line_too_long"),)

    repeated = "\n".join(["    same_line()"] * 25) + "\n"
    b2 = build_adaptive_windows(repeated.encode("utf-8"), [12], max_radius=4)
    assert len(b2.windows) == 1
    assert b2.windows[0].anchor_unique is False
    assert b2.site_status == ((12, False, ""),)


def test_site_groups_preserves_varying_args_and_starred_exceptions() -> None:
    """5 identical Depends(require_permission($0)) + 1 starred call group with exceptions."""
    from blastradius.site_groups import SiteRecord, group_python_call_sites

    src = (
        b"from fastapi import Depends\n"
        b"def r1(_=Depends(require_permission('admin'))): pass\n"
        b"def r2(_=Depends(require_permission('admin'))): pass\n"
        b"def r3(_=Depends(require_permission('viewer'))): pass\n"
        b"def r4(_=Depends(require_permission('viewer'))): pass\n"
        b"def r5(_=Depends(require_permission('auditor'))): pass\n"
        b"def r6(_=Depends(require_permission(*perms))): pass\n"
    )
    sites = [
        SiteRecord(
            "routes.py", ln, None, None, "direct", "depends_inject", ("require_permission",)
        )
        for ln in (2, 3, 4, 5, 6, 7)
    ]
    grouped = group_python_call_sites({"routes.py": src}, sites, grouping="grouped")
    assert len(grouped["groups"]) == 1
    grp = grouped["groups"][0]
    assert grp["count"] == 5
    assert grp["shape"] == "Depends(require_permission($0))"
    assert grp["shape_note"] == "same_observed_shape"
    occs = grp["occurrences_by_file"]["routes.py"]
    assert [o["args"] for o in occs] == [
        ["'admin'"],
        ["'admin'"],
        ["'viewer'"],
        ["'viewer'"],
        ["'auditor'"],
    ]
    assert len(grouped["exceptions"]) == 1
    assert grouped["exceptions"][0]["line"] == 7
    assert grouped["exceptions"][0]["reason"] == "starred_or_dynamic_args"


def test_compact_output_profile_wire_savings_and_full_unchanged() -> None:
    """Compact output profile cuts RBAC wire JSON >=50% while preserving full profile unchanged."""
    import asyncio
    import json

    from blastradius.server import create_mcp_server

    rbac_root = str(Path(__file__).resolve().parent / "fixtures" / "fullstack_rbac_repo")
    full_srv = create_mcp_server(profile="full", output_profile="full")
    compact_srv = create_mcp_server(profile="full", output_profile="compact")

    async def _run() -> tuple[object, object]:
        r_full = await full_srv.call_tool(
            "get_blast_radius",
            {"filepath": "backend/app/deps.py", "modified_lines": 29, "repo_path": rbac_root},
        )
        r_compact = await compact_srv.call_tool(
            "get_blast_radius",
            {"filepath": "backend/app/deps.py", "modified_lines": 29, "repo_path": rbac_root},
        )
        return r_full, r_compact

    from mcp.types import CallToolResult, TextContent

    _graph_cache.clear()
    res_full, res_compact = asyncio.run(_run())
    assert isinstance(res_full, CallToolResult)
    assert isinstance(res_compact, CallToolResult)
    wire_full = res_full.model_dump_json(by_alias=True, exclude_none=True)
    wire_compact = res_compact.model_dump_json(by_alias=True, exclude_none=True)
    assert len(wire_compact) <= len(wire_full) * 0.50, (len(wire_compact), len(wire_full))
    assert res_compact.structured_content is None

    first_block = res_compact.content[0]
    assert isinstance(first_block, TextContent)
    compact_data = json.loads(first_block.text)
    assert "backend/app/routers/admin.py" in compact_data["sites_by_file"]
    assert compact_data["test_files"]
    assert compact_data["total_affected"] >= 5

    # Full run_get_blast_radius remains unchanged.
    _graph_cache.clear()
    direct_full = run_get_blast_radius("backend/app/deps.py", 29, repo_path=rbac_root)
    assert "affected" in direct_full and "risk_factors" in direct_full


def test_compact_symbol_context_removes_duplicate_callers_and_keeps_ambiguous(
    tmp_path: Path,
) -> None:
    """Compact get_symbol_context uses callers_by_file without grouped_callers duplication."""
    from blastradius.server import run_get_symbol_context

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "sym"\n')
    _write(repo, "a.py", "def dup(x: int) -> int:\n    return x\n")
    _write(repo, "b.py", "def dup(y: str) -> str:\n    return y\n")
    _write(repo, "use.py", "from a import dup\n\ndef main() -> int:\n    return dup(1)\n")

    _graph_cache.clear()
    compact = run_get_symbol_context("dup", repo_path=str(repo), output_profile="compact")
    assert compact["ambiguous"] is True
    assert len(compact["definitions"]) == 2
    assert "callers_by_file" in compact
    assert "grouped_callers" not in compact
    assert "use.py" in compact["callers_by_file"]


def _stdio_probe(
    repo: Path,
    serve_args: list[str],
    tool_call: dict[str, object] | None = None,
    *,
    extra_calls: list[dict[str, object]] | None = None,
    responses: list[dict[str, object]] | None = None,
) -> tuple[list[str], int, dict[str, object] | None]:
    import json
    import os
    import subprocess
    import sys

    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = {**os.environ, "PYTHONPATH": src_dir, "BLASTRADIUS_REPO_ROOT": str(repo)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "blastradius.cli", "serve", *serve_args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def _read_id(expected_id: int) -> dict[str, object]:
        assert proc.stdout is not None
        for line in proc.stdout:
            if not line.strip():
                continue
            msg = json.loads(line)
            if isinstance(msg, dict) and msg.get("id") == expected_id:
                return msg
        raise AssertionError(f"missing response for id={expected_id}")

    try:
        proc.stdin.write(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "test", "version": "1.0"},
                    },
                }
            )
            + "\n"
        )
        proc.stdin.flush()
        _read_id(1)
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        )
        proc.stdin.flush()
        list_msg = _read_id(2)
        call_msg: dict[str, object] | None = None
        if tool_call is not None:
            call_msg = {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": tool_call,
            }
            proc.stdin.write(json.dumps(call_msg) + "\n")
            proc.stdin.flush()
            call_msg = _read_id(3)
        for request_id, params in enumerate(extra_calls or [], start=4):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id,
                                        "method": "tools/call", "params": params}) + "\n")
            proc.stdin.flush()
            response = _read_id(request_id)
            if responses is not None:
                responses.append(response)
        proc.stdin.close()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    list_res = list_msg["result"]
    assert isinstance(list_res, dict)
    tools_raw = list_res["tools"]
    assert isinstance(tools_raw, list)
    tool_names = sorted(str(t["name"]) for t in tools_raw if isinstance(t, dict))
    tools_json_chars = len(json.dumps(tools_raw, separators=(",", ":")))
    return tool_names, tools_json_chars, call_msg


def test_stdio_profile_full_vs_core_compact_and_doctor(tmp_path: Path) -> None:
    """Real stdio serves 5 tools in full, 2 (<2600 chars) in core+compact, doctor passes."""
    from blastradius import cli
    from blastradius.setup.doctor import run_doctor

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "stdio-prof"\n')
    _write(repo, "core.py", "def f(x: int) -> int:\n    return x\n")
    _write(repo, "use.py", "from core import f\n\ndef g() -> int:\n    return f(1)\n")

    full_names, full_chars, _ = _stdio_probe(repo, ["--profile", "full"])
    assert full_names == [
        "get_architecture_view",
        "get_blast_radius",
        "get_symbol_context",
        "trace_error",
        "verify_edit_impact",
    ]
    assert full_chars > 2600

    core_names, core_chars, call_msg = _stdio_probe(
        repo,
        ["--profile", "core", "--output-profile", "compact"],
        tool_call={
            "name": "get_blast_radius",
            "arguments": {"filepath": "core.py", "modified_lines": 1, "repo_path": str(repo)},
        },
    )
    assert core_names == ["get_blast_radius", "verify_edit_impact"]
    assert core_chars < 2600
    assert call_msg is not None and "result" in call_msg

    # Init + doctor on core + compact runtime succeeds cleanly.
    rc = cli.main(
        [
            "init",
            "--repo",
            str(repo),
            "--client",
            "cursor",
            "--yes",
            "--profile",
            "core",
            "--output-profile",
            "compact",
            "--json",
        ]
    )
    assert rc == 0
    doc = run_doctor(repo)
    assert doc["healthy"] is True
    assert doc["launcher"]["handshake"]["tools"] == [
        "get_blast_radius",
        "verify_edit_impact",
    ]


def test_merged_window_respects_max_window_chars_and_marks_omitted() -> None:
    """Overlapping windows whose merge exceeds max_window_chars must not emit oversized."""
    from blastradius.patch_windows import build_adaptive_windows

    lines = [
        "def header_unique_top_0000():",
        "    shared_call_pad_00000()",
        "    target_call_alpha_000()",
        "    shared_call_pad_00000()",
        "    target_call_alpha_000()",
        "    shared_call_pad_00000()",
        "def footer_unique_bot_0000():",
    ]
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    # Line 3 and line 5 are identical so r=0 is non-unique; r=1 (3 lines, ~78 chars <= 90)
    # makes each individual window fit, but merging lines 2..6 (~130 chars) exceeds 90.
    bundle = build_adaptive_windows(raw, [3, 5], max_window_chars=90, max_total_chars=500)
    for w in bundle.windows:
        assert sum(len(s) for s in w.lines) + len(w.lines) <= 90
    assert bundle.windows_omitted >= 1
    status = dict((ln, (ok, reason)) for ln, ok, reason in bundle.site_status)
    assert status[5] == (False, "window_too_large")


def test_patch_budget_preserves_overall_compact_sites(tmp_path: Path) -> None:
    from blastradius.compact_format import project_blast_radius_compact

    _write(tmp_path, "caller.py", "def caller():\n    target()\n")
    full = {
        "total_affected": 1,
        "truncated": False,
        "affected": [{"file": "caller.py", "line": 2, "confidence": "direct"}],
    }
    result = project_blast_radius_compact(
        full, repo_root=tmp_path, view="patch", max_tokens=3500, patch_budget=300
    )
    assert result["total_affected"] == 1
    assert result["sites_by_file"]
    assert "windows_omitted" in result


def test_patch_budget_reports_omitted_windows() -> None:
    from blastradius.compact_budget import fit_compact_budget

    windows = {"caller.py": [{"start": i, "lines": ["x" * 80]} for i in range(10)]}
    result = fit_compact_budget(
        {"sites_by_file": {}, "windows_by_file": windows}, 100, "full", ()
    )
    assert result["windows_omitted"] == 10


def test_core_compact_truncation_preserves_recovery_hint_and_layer_2_modules(
    tmp_path: Path,
) -> None:
    """Truncated core+compact output keeps recovery_hint (no hidden tools) & layer_2_modules."""
    from blastradius.server import run_get_blast_radius

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "corehint"\n')
    _write(repo, "core.py", "def target_fn(x: int) -> int:\n    return x + 1\n")
    for idx in range(1, 7):
        _write(
            repo,
            f"caller_{idx:02d}.py",
            (
                f"from core import target_fn\n\n"
                f"def wrap_{idx}(v: int) -> int:\n    return target_fn(v)\n"
            ),
        )
        _write(
            repo,
            f"leaf_{idx:02d}.py",
            (
                f"from caller_{idx:02d} import wrap_{idx}\n\n"
                f"def run_{idx}() -> int:\n    return wrap_{idx}({idx})\n"
            ),
        )

    res = run_get_blast_radius(
        "core.py",
        1,
        max_tokens=240,
        repo_path=str(repo),
        output_profile="compact",
        profile="core",
    )
    assert res["truncated"] is True
    assert "recovery_hint" in res
    hint = res["recovery_hint"]
    assert "get_blast_radius" in hint
    for hidden in ("get_symbol_context", "trace_error", "get_architecture_view"):
        assert hidden not in hint
    assert "layer_2_modules" in res
    assert isinstance(res["layer_2_modules"], list)


def test_compact_views_and_shared_snapshot(tmp_path: Path) -> None:
    from blastradius.repo_contract_checks import run_repo_contract_checks
    from blastradius.snapshot_service import ensure_graph_state

    _write(tmp_path, "pyproject.toml", '[project]\nname="sample"\n')
    _write(tmp_path, "target.py", "def f(x): return x\n")
    _write(tmp_path, "use.py", "from target import f\ndef g(): return f(2)\n")
    args = {"target.py": "def f(): return 1\n"}
    cold = run_repo_contract_checks(tmp_path, baseline_sources=args, persist_cache=False)
    assert not (tmp_path / ".blastradius").exists()
    assert cold == run_repo_contract_checks(tmp_path, baseline_sources=args)
    graph, _, _ = ensure_graph_state(tmp_path)
    for view in ("summary", "patch"):
        result = run_get_blast_radius(
            "target.py", 1, repo_path=str(tmp_path), output_profile="compact", view=view
        )
        assert result["sites_by_file"]["use.py"]
        assert "groups" not in result
        assert result["risk_heuristic"] is True
        assert "risk" not in result
        assert ("windows_by_file" in result) == (view == "patch")
    assert run_get_blast_radius("target.py", 1, repo_path=str(tmp_path))["risk_heuristic"]
    assert graph is ensure_graph_state(tmp_path)[0]


def test_stdio_per_call_compact_views(tmp_path: Path) -> None:
    """One MCP process switches views per call and rejects unsupported views."""
    import json

    from benchmarks.eval_modes import measure_mcp_schema_overhead

    _write(tmp_path, "pyproject.toml", '[project]\nname="sample"\n')
    _write(tmp_path, "target.py", "def f(x): return x\n")
    _write(tmp_path, "use.py", "from target import f\ndef g(): return f(2)\n")
    responses: list[dict[str, object]] = []
    calls: list[dict[str, object]] = [
        {"name": "get_blast_radius", "arguments": {
            "filepath": "target.py", "modified_lines": 1, "view": view,
        }} for view in ("summary", "evidence", "patch", "invalid", "summary")
    ]
    names, _, _ = _stdio_probe(
        tmp_path, ["--output-profile", "compact"],
        extra_calls=calls, responses=responses,
    )
    assert len(names) == 5
    payloads = []
    for response in responses:
        result = response["result"]
        assert isinstance(result, dict) and not result.get("isError")
        payloads.append(json.loads(result["content"][0]["text"]))
    summary, evidence, patch_view, invalid, repeated = payloads
    assert summary["risk_heuristic"] is True
    assert "windows_by_file" not in summary and "groups" not in summary
    assert "risk" not in summary
    assert evidence["risk"]["heuristic"] is True
    assert evidence["source"]
    assert patch_view["windows_by_file"]
    assert "groups" not in patch_view
    assert invalid == {
        "error": "view must be summary, evidence, patch, or plan",
        "truncated": False,
        "risk_status": "unavailable",
        "risk_level": None,
        "risk_score": None,
        "total_affected": 0,
    }
    assert repeated == summary
    overhead = measure_mcp_schema_overhead()
    assert overhead["tool_count"] == 5
    assert overhead["chars"] <= 3663 and overhead["est_tokens"] <= 964


def test_high_fan_in_compact_summary_strictly_smaller_than_full(tmp_path: Path) -> None:
    """Compact summary is >=30% smaller than full on a 50+-site/20-file high-fan-in symbol."""
    import json

    repo = tmp_path / "repo"
    _write(repo, "pyproject.toml", '[project]\nname = "high-fanin"\n')
    _write(repo, "core.py", "def shared_transform(value: int) -> int:\n    return value + 1\n")
    for idx in range(20):
        calls = "\n".join(
            f"def service_handler_{idx:02d}_{k}(item: int) -> int:\n"
            f"    return shared_transform(item + {k})"
            for k in range(3)
        )
        _write(repo, f"mod_{idx:02d}.py", f"from core import shared_transform\n\n{calls}\n")
    _write(
        repo,
        "tests/test_core.py",
        "from core import shared_transform\nassert shared_transform(1) == 2\n",
    )

    _graph_cache.clear()
    full_res = run_get_blast_radius("core.py", 1, repo_path=str(repo), output_profile="full")
    compact_res = run_get_blast_radius(
        "core.py", 1, repo_path=str(repo), output_profile="compact", view="summary"
    )
    full_chars = len(json.dumps(full_res, sort_keys=True, separators=(",", ":")))
    compact_chars = len(json.dumps(compact_res, sort_keys=True, separators=(",", ":")))
    assert compact_chars <= full_chars * 0.70, (compact_chars, full_chars)
    assert compact_res["risk_heuristic"] is True
    assert compact_res["total_affected"] >= 50
    assert compact_res["test_files"]
    assert "next_action" not in compact_res
    assert "col_encoding" not in compact_res

    rbac_root = str(Path(__file__).resolve().parent / "fixtures" / "fullstack_rbac_repo")
    _graph_cache.clear()
    rbac_full = run_get_blast_radius(
        "backend/app/deps.py", 29, repo_path=rbac_root, output_profile="full"
    )
    rbac_compact = run_get_blast_radius(
        "backend/app/deps.py", 29, repo_path=rbac_root, output_profile="compact", view="summary"
    )
    assert len(json.dumps(rbac_compact, separators=(",", ":"))) < len(
        json.dumps(rbac_full, separators=(",", ":"))
    )

