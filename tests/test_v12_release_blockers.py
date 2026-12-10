"""Regression tests for v1.2.0 pre-release hardening blockers."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import blastradius.server as br_server
from blastradius import cli
from blastradius.architecture import get_architecture_view_result
from blastradius.indexer import parse_python_source
from blastradius.response_budget import enforce_response_budget, estimate_tokens
from blastradius.setup.config_files import (
    claude_settings,
    remove_claude_hook,
    remove_json_key,
    set_json_key,
    toml_table,
)
from blastradius.setup.manifest import MANIFEST_REL, ManifestEntry, sha256_text
from blastradius.setup.removal import remove_owned_entry, run_uninstall
from blastradius.setup.runtime import (
    HandshakeResult,
    is_transient_cache_path,
    resolve_durable_runtime,
)
from blastradius.setup.wizard import apply_plan, build_install_plan
from blastradius.verify_checks import _classify_ast_diff


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_claude_hook_preserves_neighbor_user_hooks_and_preexisting_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Neighbor hooks in the same matcher and pre-existing files survive init/uninstall."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "hooks"\n')
    _write(tmp_path / ".mcp.json", '{"mcpServers": {}}\n')
    existing_claude = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Edit|Write|MultiEdit|Bash",
                    "hooks": [
                        {"type": "command", "command": "python scripts/my_pre_edit_guard.py"},
                        {"type": "command", "command": "python scripts/user_audit.py"},
                    ],
                }
            ]
        }
    }
    _write(tmp_path / ".claude" / "settings.json", json.dumps(existing_claude, indent=2) + "\n")

    fake_ok = HandshakeResult(ok=True, tools=("get_blast_radius",))
    with patch("blastradius.setup.wizard.verify_launcher", return_value=fake_ok):
        rc_init = cli.main(
            ["init", "--repo", str(tmp_path), "--client", "claude", "--yes", "--json"]
        )
    assert rc_init == 0
    capsys.readouterr()

    after_init = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands_init = [
        h["command"]
        for group in after_init["hooks"]["PreToolUse"] + after_init["hooks"]["Stop"]
        for h in group.get("hooks", [])
    ]
    assert "python scripts/my_pre_edit_guard.py" in commands_init
    assert "python scripts/user_audit.py" in commands_init
    assert any(".blastradius/hooks/pre_edit_guard.py" in cmd for cmd in commands_init)

    rc_un = cli.main(["uninstall", "--repo", str(tmp_path), "--yes", "--json"])
    assert rc_un == 0
    capsys.readouterr()

    assert (tmp_path / ".mcp.json").is_file()
    mcp_after = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert "blastradius" not in mcp_after.get("mcpServers", {})

    after_un = json.loads((tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8"))
    commands_after = [
        h["command"]
        for group in after_un["hooks"]["PreToolUse"]
        for h in group.get("hooks", [])
    ]
    assert commands_after == [
        "python scripts/my_pre_edit_guard.py",
        "python scripts/user_audit.py",
    ]

    keep_file = tmp_path / "user_owned.txt"
    _write(keep_file, "user content\n")
    updated_entry = ManifestEntry(
        path="user_owned.txt",
        kind="updated",
        operation="whole_file",
        anchor="",
        sha256=sha256_text("user content\n"),
    )
    assert remove_owned_entry(tmp_path, updated_entry) == "kept (pre-existing)"
    assert keep_file.is_file()


def test_interrupted_install_persists_manifest_and_failed_handshake_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Manifest is written before mutating configs and handshake failure returns exit 1."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "manifest-first"\n')
    _write(tmp_path / ".mcp.json", '{"mcpServers": {"other": {"command": "x"}}}\n')
    plan = build_install_plan(tmp_path, ("claude",), package_version="1.2.0")

    with patch("blastradius.setup.wizard.verify_launcher", side_effect=RuntimeError("abort")):
        with pytest.raises(RuntimeError, match="abort"):
            apply_plan(plan)

    assert (tmp_path / MANIFEST_REL).is_file()
    rc_un = run_uninstall(
        tmp_path, yes=True, dry_run=False, remove_cache=False, json_output=True
    )
    assert rc_un == 0
    capsys.readouterr()
    mcp_restored = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert "blastradius" not in mcp_restored["mcpServers"]
    assert "other" in mcp_restored["mcpServers"]

    failed = HandshakeResult(ok=False, error="broken handshake")
    with patch("blastradius.setup.wizard.verify_launcher", return_value=failed):
        rc = cli.main(["init", "--repo", str(tmp_path), "--client", "cursor", "--yes", "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed_handshake"
    assert out["launcher_verified"] is False


def test_transient_uvx_cache_rejected_and_jsonc_toml_edge_cases(tmp_path: Path) -> None:
    """Transient uvx caches are rejected, JSONC preserves comments, and TOML handles #/emoji."""
    assert is_transient_cache_path(r"C:\Users\dev\.cache\uv\archive-v0\abc\python.exe") is True
    assert is_transient_cache_path("/home/dev/.cache/uv/archive-v0/xyz/bin/python") is True
    assert is_transient_cache_path(tmp_path / ".venv" / "Scripts" / "python.exe") is False

    ephemeral_exe = "C:/Users/dev/.cache/uv/archive-v0/xyz/Scripts/python.exe"
    with (
        patch.object(sys, "executable", ephemeral_exe),
        patch("blastradius.setup.runtime._probe_durable_python", return_value=None),
        patch("blastradius.setup.runtime.shutil.which", return_value=None),
    ):
        with pytest.raises(ValueError, match="transient uv/uvx cache"):
            resolve_durable_runtime()

    raw_jsonc = (
        "// top header comment\n"
        "{\n"
        "  /* block comment */\n"
        '  "mcpServers": {\n'
        '    "other": { "command": "npx" }, // inline note\n'
        "  },\n"
        "}\n"
    )
    added = set_json_key(
        raw_jsonc,
        ".cursor/mcp.json",
        "mcpServers.blastradius",
        {"args": ["serve"], "command": "br"},
    )
    assert "// top header comment" in added
    assert "/* block comment */" in added
    assert '"blastradius"' in added
    removed = remove_json_key(added, ".cursor/mcp.json", "mcpServers.blastradius")
    assert "// top header comment" in removed
    assert "/* block comment */" in removed
    assert '"blastradius"' not in removed

    unsupported_jsonc = (
        '{\n  "mcpServers": {\n    "blastradius": {\n      /* keep */ "command": "old"\n'
        "    }\n  }\n}\n"
    )
    with pytest.raises(ValueError, match="add this snippet manually"):
        set_json_key(unsupported_jsonc, ".cursor/mcp.json", "mcpServers.blastradius", {"a": 1})

    # Also ensure claude_settings + remove_claude_hook handle JSONC cleanly
    raw_claude_jsonc = '// claude comment\n{\n  "hooks": {\n    "PreToolUse": [],\n  }\n}\n'
    hooks_added = claude_settings(raw_claude_jsonc, "python .blastradius/hooks/pre_edit_guard.py")
    assert "// claude comment" in hooks_added
    hooks_removed = remove_claude_hook(hooks_added)
    assert "// claude comment" in hooks_removed
    assert "pre_edit_guard.py" not in hooks_removed

    raw_toml = (
        '[mcp_servers.blastradius] # inline table comment\n'
        'command = "old"\n'
        'args = [\n'
        '  "serve",\n'
        ']\n\n'
        '[other]\n'
        'keep = true\n'
    )
    updated_toml = toml_table(raw_toml, ("/tmp/🚀/blastradius",))
    if sys.version_info >= (3, 11):
        import tomllib

        parsed = tomllib.loads(updated_toml)
        assert parsed["mcp_servers"]["blastradius"]["command"] == "/tmp/🚀/blastradius"
        assert parsed["other"]["keep"] is True
    else:
        assert updated_toml.count("[mcp_servers.blastradius]") == 1
        assert "[other]" in updated_toml

    with pytest.raises(ValueError, match="surrogate"):
        toml_table(None, ("/bad/\ud800/bin",))


def test_collision_isolation_dataclasses_tests_ast_diff_and_paths(tmp_path: Path) -> None:
    """Module/package collisions stay isolated across graph, context, diff, and architecture."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "collide"\n')
    _write(
        tmp_path / "pkg.py",
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class A:\n"
        "    x: int\n\n"
        "def f(v: int) -> int:\n"
        "    return v\n\n"
        "def entry() -> int:\n"
        "    return 0\n",
    )
    _write(
        tmp_path / "pkg" / "__init__.py",
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class A:\n"
        "    y: str\n\n"
        "def f(v: str) -> str:\n"
        "    return v\n\n"
        "def g() -> str:\n"
        '    return f("ok")\n\n'
        "def h() -> str:\n"
        "    return g()\n\n"
        "def entry() -> str:\n"
        "    return h()\n",
    )
    _write(
        tmp_path / "use_pkg.py",
        "from pkg import h\n\n"
        "def caller_one() -> str:\n"
        "    return h()\n\n"
        "def caller_two() -> str:\n"
        "    return h()\n",
    )
    _write(
        tmp_path / "tests" / "test_pkg.py",
        "from pkg import f, g\n\n"
        "def test_g() -> None:\n"
        '    assert f("ok") == "ok" and g() == "ok"\n',
    )

    br_server._graph_cache.clear()
    graph, _, _ = br_server.ensure_graph_state(tmp_path)
    mod_init = graph.module_node("pkg/__init__.py")
    mod_file = graph.module_node("pkg.py")
    assert mod_init is not None and graph.get_node_data(mod_init)["file"] == "pkg/__init__.py"
    assert mod_file is not None and graph.get_node_data(mod_file)["file"] == "pkg.py"

    blast_mod = br_server.run_get_blast_radius("pkg.py", 7, repo_path=str(tmp_path))
    assert not any(a["file"] == "pkg/__init__.py" for a in blast_mod["affected"])

    ctx = br_server.run_get_symbol_context("A", repo_path=str(tmp_path))
    by_file = {d["file"]: d for d in ctx["definitions"]}
    assert set(by_file) == {"pkg.py", "pkg/__init__.py"}
    assert [f["name"] for f in by_file["pkg.py"]["structured_fields"]] == ["x"]
    assert [f["name"] for f in by_file["pkg/__init__.py"]["structured_fields"]] == ["y"]

    init_f = [d for d in graph.find_definitions("pkg.f") if d.file == "pkg/__init__.py"][0]
    mod_f = [d for d in graph.find_definitions("pkg.f") if d.file == "pkg.py"][0]
    assert {tf.file for tf in graph.find_test_files([init_f.key], [])} >= {"tests/test_pkg.py"}
    assert "tests/test_pkg.py" not in {
        tf.file for tf in graph.find_test_files([mod_f.key], [])
    }

    pre_src = (
        "def dup(a: int) -> int:\n    return a\n\n"
        "def dup(a: int) -> int:\n    return a + 1\n"
    )
    post_src = (
        "def dup(a: int) -> int:\n    return a\n\n"
        "def dup(a: int, b: int) -> int:\n    return a + b\n"
    )
    pre_facts = parse_python_source("dup.py", pre_src, pre_src.splitlines())
    post_facts = parse_python_source("dup.py", post_src, post_src.splitlines())
    assert _classify_ast_diff(pre_facts, post_facts, target_lines=[4]) == "signature_changed"

    arch = get_architecture_view_result(graph, scope="repo", view="critical_paths")
    assert any(
        item["entry"] == "pkg.entry" and item["target"] == "pkg.h"
        for item in arch["items"]
    ), arch


def test_budget_monotonicity_and_safety_first_trim_order(tmp_path: Path) -> None:
    """Higher token budgets monotonically pack sites and keep safety diagnostics last."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "budget"\n')
    _write(tmp_path / "core.py", "def work(x: int) -> int:\n    return x\n")
    lines = ["from core import work", ""]
    for i in range(12):
        lines.extend(
            [
                f"def caller_{i:02d}() -> int:",
                f"    a = work({i})",
                f"    b = work({i + 1})",
                "    return a + b",
                "",
            ]
        )
    _write(tmp_path / "use.py", "\n".join(lines))

    prev_sites = 0
    for budget in (450, 600, 800, 1000, 1400, 2000):
        br_server._graph_cache.clear()
        res = br_server.run_get_blast_radius(
            "core.py", 1, repo_path=str(tmp_path), max_tokens=budget
        )
        assert estimate_tokens(res) <= budget
        sites = sum(len(item.get("sites", [])) for item in res["affected"])
        assert sites + res["omitted_direct_sites"] == 24
        assert sites >= prev_sites
        prev_sites = sites

    sample: dict[str, Any] = {
        "affected": [
            {
                "confidence": "direct",
                "file": f"m_{i}.py",
                "function": f"fn_{i}",
                "line": i + 1,
                "snippet": "return target(" + ("x, " * 12) + "y)",
                "sites": [
                    {
                        "confidence": "direct",
                        "depth": 1,
                        "edge_type": "call",
                        "file": f"m_{i}.py",
                        "line": i + 1,
                    }
                ],
            }
            for i in range(6)
        ],
        "blind_spots": [{"kind": "dynamic_dispatch", "file": "m_0.py", "line": 1}],
        "boundary_violations": [
            {"client_file": "c.tsx", "server_file": "s.ts", "severity": "high"}
        ],
        "change_type": "signature",
        "co_change_files": [{"file": "extra.py", "score": 0.9}],
        "contracts": [],
        "layer_2_modules": [],
        "mutation_kind": "breaking_change",
        "omitted_direct_sites": 0,
        "risk_factors": ["factor_a", "factor_b", "factor_c"],
        "risk_level": "medium",
        "risk_score": 0.5,
        "stale_files": [{"file": "bad.py", "error": "syntax error"}],
        "test_files": [{"file": "tests/test_m.py"}],
        "total_affected": 6,
        "total_contracts": 0,
        "truncated": False,
        "warnings": ["important warning"],
    }
    no_op_budget = estimate_tokens(sample)
    # Trim enough to drop snippets + low-priority optional fields while keeping safety diagnostics.
    trimmed = enforce_response_budget(sample, max_tokens=no_op_budget - 90)
    assert all("snippet" not in item for item in trimmed["affected"])
    for safety_key in (
        "warnings",
        "blind_spots",
        "boundary_violations",
        "stale_files",
        "test_files",
    ):
        assert safety_key in trimmed
    # Extremely tight budget that forces stripping sites preserves omitted_direct_sites.
    stripped = enforce_response_budget(sample, max_tokens=260)
    assert stripped["omitted_direct_sites"] + sum(
        len(item.get("sites", [])) for item in stripped["affected"]
    ) == 6


def test_barrel_server_only_and_cold_stale_and_warm_cache_serialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Barrel server-only triggers violation; cold restart keeps stale_files; warm skips."""
    _write(tmp_path / "pyproject.toml", '[project]\nname = "mixed"\n')
    _write(tmp_path / "tsconfig.json", "{}\n")
    _write(
        tmp_path / "app" / "secret.ts",
        'import "server-only";\nexport function secretFn() { return 1; }\n',
    )
    _write(tmp_path / "app" / "barrel.ts", 'export { secretFn } from "./secret";\n')
    _write(
        tmp_path / "app" / "client.tsx",
        '"use client";\nimport { secretFn } from "./barrel";\n'
        "export function C() { return <span>{secretFn()}</span>; }\n",
    )
    _write(tmp_path / "broken.py", "def bad(:\n")
    for idx in range(4):
        _write(tmp_path / f"m_{idx}.py", f"def fn_{idx}(v: int) -> int:\n    return v + {idx}\n")

    br_server._graph_cache.clear()
    blast = br_server.run_get_blast_radius("app/secret.ts", 2, repo_path=str(tmp_path))
    violations = blast["boundary_violations"]
    assert any(
        v["client_file"] == "app/client.tsx" and v["server_file"] == "app/secret.ts"
        for v in violations
    ), violations
    assert any(item["file"] == "broken.py" for item in blast["stale_files"])

    # Cold restart (in-memory caches cleared) preserves stale_files from cached FileFacts.
    br_server._graph_cache.clear()
    br_server._stale_files_cache.clear()
    br_server._disk_entries_cache.clear()
    _, _, cold_stale = br_server.ensure_graph_state(tmp_path)
    assert any(item["file"] == "broken.py" for item in cold_stale)

    # Editing 1 file on a warm graph only re-serializes that 1 file.
    serialize_calls: list[str] = []
    orig_build = br_server.build_cache_entry

    def _counting_build(file_hash: str, facts: Any) -> dict[str, Any]:
        serialize_calls.append(facts.file)
        return orig_build(file_hash, facts)

    monkeypatch.setattr(br_server, "build_cache_entry", _counting_build)
    _write(tmp_path / "m_0.py", "def fn_0(v: int) -> int:\n    return v + 99\n")
    br_server.ensure_graph_state(tmp_path)
    assert serialize_calls == ["m_0.py"]
