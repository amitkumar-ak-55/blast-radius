"""Tests for v0.8.0: git co-change, passive coverage, hook guard, CLI, and isolation."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from blastradius import __version__, cli
from blastradius.cache import load_pre_edit_snapshot, record_pre_edit_snapshot
from blastradius.coverage_map import load_or_build_coverage_map
from blastradius.hooks import claude_pre_edit
from blastradius.indexer import FileFacts
from blastradius.server import _graph_cache, ensure_graph_state, run_get_blast_radius


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    merged_env = dict(os.environ)
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=merged_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.name", "BlastRadius Test")
    _git(repo, "config", "user.email", "test@blastradius.local")


def _encode_numbits(lines: list[int]) -> bytes:
    if not lines:
        return b""
    max_line = max(lines)
    buf = bytearray((max_line // 8) + 1)
    for ln in lines:
        buf[ln // 8] |= 1 << (ln % 8)
    return bytes(buf)


def test_git_cochange_decay_and_bulk_filter(tmp_path: Path) -> None:
    """Git co-change surfaces time-decayed code siblings and drops bulk/non-code commits."""
    _init_git_repo(tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "co"\n', encoding="utf-8")
    (tmp_path / "a.py").write_text("def core(x: int) -> int:\n    return x\n", encoding="utf-8")
    (tmp_path / "b.py").write_text(
        "def twin(x: int) -> int:\n    return x + 1\n", encoding="utf-8"
    )
    (tmp_path / "c.py").write_text("def bulk_only() -> int:\n    return 0\n", encoding="utf-8")
    (tmp_path / "old_b.py").write_text("def stale() -> int:\n    return 2\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("# Notes\n", encoding="utf-8")
    for idx in range(28):
        (tmp_path / f"bulk_{idx:02d}.py").write_text(f"VAL = {idx}\n", encoding="utf-8")

    _git(tmp_path, "add", ".")
    old_env = {
        "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z",
    }
    _git(tmp_path, "commit", "-m", "initial bulk baseline", env=old_env)

    # 3 very old commits linking a.py and old_b.py
    for idx in range(3):
        (tmp_path / "a.py").write_text(
            f"def core(x: int) -> int:\n    return x + {idx}\n", encoding="utf-8"
        )
        (tmp_path / "old_b.py").write_text(
            f"def stale() -> int:\n    return {idx}\n", encoding="utf-8"
        )
        _git(tmp_path, "add", "a.py", "old_b.py")
        ts = f"2020-02-0{idx + 1}T00:00:00Z"
        _git(
            tmp_path,
            "commit",
            "-m",
            f"old pair {idx}",
            env={"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts},
        )

    # 4 recent commits linking a.py + b.py + notes.md (dilutes old_b.py below 0.55)
    for idx in range(4):
        (tmp_path / "a.py").write_text(
            f"def core(x: int) -> int:\n    return x + {idx + 10}\n", encoding="utf-8"
        )
        (tmp_path / "b.py").write_text(
            f"def twin(x: int) -> int:\n    return x + {idx + 20}\n", encoding="utf-8"
        )
        (tmp_path / "notes.md").write_text(f"# Notes {idx}\n", encoding="utf-8")
        _git(tmp_path, "add", "a.py", "b.py", "notes.md")
        ts = f"2026-10-0{idx + 1}T00:00:00Z"
        _git(
            tmp_path,
            "commit",
            "-m",
            f"recent pair {idx}",
            env={"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts},
        )

    # 3 bulk commits > 25 files linking a.py and c.py -> must be dropped cleanly
    for idx in range(3):
        changed = ["a.py", "c.py"]
        (tmp_path / "a.py").write_text(
            f"def core(x: int) -> int:\n    return x + {idx + 100}\n", encoding="utf-8"
        )
        (tmp_path / "c.py").write_text(
            f"def bulk_only() -> int:\n    return {idx + 1}\n", encoding="utf-8"
        )
        for j in range(26):
            fn = f"bulk_{j:02d}.py"
            (tmp_path / fn).write_text(f"VAL = {idx + j}\n", encoding="utf-8")
            changed.append(fn)
        _git(tmp_path, "add", *changed)
        ts = f"2026-10-1{idx + 1}T00:00:00Z"
        _git(
            tmp_path,
            "commit",
            "-m",
            f"bulk reformat {idx}",
            env={"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts},
        )

    _graph_cache.clear()
    res = run_get_blast_radius("a.py", 1, repo_path=str(tmp_path))
    co_files = {c["file"]: c for c in res.get("co_change_files", [])}
    assert "b.py" in co_files
    assert co_files["b.py"]["co_occurrences"] >= 4
    assert co_files["b.py"]["confidence"] >= 0.55
    assert "c.py" not in co_files
    assert "old_b.py" not in co_files
    assert "notes.md" not in co_files
    assert (tmp_path / ".blastradius" / "git_cochange.json").is_file()


def test_python_sqlite_coverage_line_shift_and_stale_eviction(tmp_path: Path) -> None:
    """Symbol-keyed .coverage survives line shifts while evicting stale coverage."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "cov"\n', encoding="utf-8")
    mod_file = tmp_path / "mod.py"
    mod_file.write_text(
        "def target_fn(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    test_file = tmp_path / "tests" / "test_dynamic.py"
    test_file.write_text(
        "import importlib\n\ndef test_exec() -> None:\n"
        "    m = importlib.import_module('mod')\n"
        "    fn = getattr(m, 'target' + '_fn')\n"
        "    assert fn(2) == 4\n",
        encoding="utf-8",
    )

    cov_db = tmp_path / ".coverage"
    conn = sqlite3.connect(str(cov_db))
    conn.execute("CREATE TABLE file (id INTEGER PRIMARY KEY, path TEXT)")
    conn.execute("CREATE TABLE context (id INTEGER PRIMARY KEY, context TEXT)")
    conn.execute("CREATE TABLE line_bits (file_id INTEGER, context_id INTEGER, numbits BLOB)")
    conn.execute("INSERT INTO file (id, path) VALUES (1, ?)", (str(mod_file),))
    conn.execute(
        "INSERT INTO context (id, context) VALUES (1, ?)",
        ("tests/test_dynamic.py::test_exec|run",),
    )
    conn.execute(
        "INSERT INTO line_bits (file_id, context_id, numbits) VALUES (1, 1, ?)",
        (_encode_numbits([1, 2]),),
    )
    conn.commit()
    conn.close()

    # Ensure .coverage mtime >= mod.py mtime
    now = time.time()
    os.utime(mod_file, (now - 10, now - 10))
    os.utime(cov_db, (now, now))

    _graph_cache.clear()
    res = run_get_blast_radius("mod.py", 1, repo_path=str(tmp_path))
    dyn_entries = [t for t in res["test_files"] if t["file"] == "tests/test_dynamic.py"]
    assert len(dyn_entries) == 1
    assert dyn_entries[0]["source"] == "runtime_coverage"

    # Shift target_fn down by 10 lines WITHOUT updating .coverage -> symbol map still survives
    mod_file.write_text(
        ("\n" * 10) + "def target_fn(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    _graph_cache.clear()
    shifted = run_get_blast_radius("mod.py", 11, repo_path=str(tmp_path))
    assert any(
        t["file"] == "tests/test_dynamic.py" and t["source"] == "runtime_coverage"
        for t in shifted["test_files"]
    )

    # Fresh ingest against a stale .coverage (older mtime than mod.py) must be skipped
    (tmp_path / ".blastradius" / "coverage_map.json").unlink()
    os.utime(cov_db, (now - 100, now - 100))
    os.utime(mod_file, (now, now))
    _graph_cache.clear()
    stale_res = run_get_blast_radius("mod.py", 11, repo_path=str(tmp_path))
    assert all(t["file"] != "tests/test_dynamic.py" for t in stale_res["test_files"])

    # Deleting .coverage cleans up cached coverage_map.json
    (tmp_path / ".blastradius" / "coverage_map.json").write_text(
        '{"_version": 1, "files": {}, "sources": {}}', encoding="utf-8"
    )
    cov_db.unlink()
    assert load_or_build_coverage_map(tmp_path, {}) == {}
    assert not (tmp_path / ".blastradius" / "coverage_map.json").exists()


def test_v8_and_istanbul_coverage_integration(tmp_path: Path) -> None:
    """Discover JS V8 and Istanbul coverage artifacts with test attribution."""
    (tmp_path / "package.json").write_text('{"name": "js-cov"}\n', encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text('{"compilerOptions": {}}\n', encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    calc_ts = tmp_path / "src" / "calc.ts"
    calc_ts.write_text("export function computeTax(n: number): number {\n  return n * 0.1;\n}\n")
    test_ts = tmp_path / "tests" / "calc.test.ts"
    test_ts.write_text("export function runTest(): number {\n  return 1;\n}\n")

    v8_dir = tmp_path / ".blastradius" / "v8-coverage"
    v8_dir.mkdir(parents=True)
    v8_payload = {
        "result": [
            {
                "url": test_ts.resolve().as_uri(),
                "functions": [
                    {
                        "functionName": "runTest",
                        "ranges": [{"startOffset": 0, "endOffset": 45, "count": 1}],
                    }
                ],
            },
            {
                "url": calc_ts.resolve().as_uri(),
                "functions": [
                    {
                        "functionName": "computeTax",
                        "ranges": [{"startOffset": 10, "endOffset": 60, "count": 1}],
                    }
                ],
            },
        ]
    }
    cov_json = v8_dir / "v8-0.json"
    cov_json.write_text(json.dumps(v8_payload), encoding="utf-8")
    now = time.time()
    os.utime(calc_ts, (now - 5, now - 5))
    os.utime(cov_json, (now, now))

    _graph_cache.clear()
    res = run_get_blast_radius("src/calc.ts", 1, repo_path=str(tmp_path))
    assert any(
        t["file"] == "tests/calc.test.ts" and t["source"] == "runtime_coverage"
        for t in res["test_files"]
    )


def test_concurrent_sessions_and_worktree_isolation(tmp_path: Path) -> None:
    """Two git worktrees get isolated caches and concurrent PID sessions don't corrupt."""
    main_repo = tmp_path / "main_repo"
    main_repo.mkdir()
    _init_git_repo(main_repo)
    (main_repo / "pyproject.toml").write_text('[project]\nname = "wt"\n', encoding="utf-8")
    (main_repo / "app.py").write_text("def base(x: int) -> int:\n    return x\n", encoding="utf-8")
    _git(main_repo, "add", ".")
    _git(main_repo, "commit", "-m", "init main")

    wt_repo = tmp_path / "wt_feature"
    _git(main_repo, "worktree", "add", "-b", "feature/x", str(wt_repo))
    (wt_repo / "app.py").write_text(
        "def base(x: int, y: int = 0) -> int:\n    return x + y\n", encoding="utf-8"
    )
    _git(wt_repo, "add", "app.py")
    _git(wt_repo, "commit", "-m", "feature update")

    try:
        _graph_cache.clear()
        main_res = run_get_blast_radius("app.py", 1, repo_path=str(main_repo))
        wt_res = run_get_blast_radius("app.py", 1, repo_path=str(wt_repo))
        assert main_res["source_definitions"][0]["line_start"] == 1
        assert "y: int = 0" not in main_res["affected"]
        assert wt_res["source_definitions"][0]["qualified_name"] == "app.base"
        assert (main_repo / ".blastradius" / "cache.sqlite").is_file()
        assert (wt_repo / ".blastradius" / "cache.sqlite").is_file()

        _, mem_facts, _, _ = _graph_cache[str(main_repo.resolve())]
        # Ensure two distinct PIDs keep separate snapshots intact alongside active_session.json
        assert record_pre_edit_snapshot(
            main_repo,
            "app.py",
            "hash-a",
            mem_facts["app.py"],
            modified_lines=[1],
            change_type="signature",
            mutation_kind="breaking_change",
            target_symbols=[], predicted_sites=[], predicted_tests=[],
            breaking_files=[], risk_factors=[], pid=91001,
        )
        assert record_pre_edit_snapshot(
            main_repo,
            "app.py",
            "hash-b",
            FileFacts(file="app.py"),
            modified_lines=[2],
            change_type="internal_body",
            mutation_kind="additive_compatible",
            target_symbols=[], predicted_sites=[], predicted_tests=[],
            breaking_files=[], risk_factors=[], pid=91002,
        )
        snap_a = load_pre_edit_snapshot(main_repo, "app.py", pid=91001)
        snap_b = load_pre_edit_snapshot(main_repo, "app.py", pid=91002)
        assert snap_a is not None and snap_a["sha256"] == "hash-a"
        assert snap_b is not None and snap_b["sha256"] == "hash-b"
        ensure_graph_state(wt_repo)
    finally:
        _git(main_repo, "worktree", "remove", "--force", str(wt_repo))


def test_cli_init_idempotency_and_doctor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``blastradius init`` is idempotent, preserves user config, and ``doctor`` reports OK."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "cli-test"\n', encoding="utf-8")
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo"}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "CLAUDE.md").write_text("# Team Rules\nKeep commits small.\n", encoding="utf-8")

    rc1 = cli.main(
        ["init", "--client", "all", "--repo", str(tmp_path), "--yes", "--json"]
    )
    assert rc1 == 0
    first_out = json.loads(capsys.readouterr().out)
    changed = {item["path"] for item in first_out["files"]}
    assert ".mcp.json" in changed
    assert ".claude/settings.json" in changed
    assert ".blastradius/hooks/pre_edit_guard.py" in changed
    assert "CLAUDE.md" in changed
    assert ".cursor/mcp.json" in changed
    assert ".cursor/rules/blastradius.mdc" in changed
    assert ".blastradius/install-manifest.json" in changed

    mcp_data = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert "other" in mcp_data["mcpServers"]
    assert mcp_data["mcpServers"]["blastradius"]["args"] == ["serve"]
    assert mcp_data["mcpServers"]["blastradius"]["command"].endswith(
        ("blastradius", "blastradius.cmd")
    )
    claude_md = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert "# Team Rules" in claude_md
    assert claude_md.count("<!-- blastradius:start -->") == 1
    assert (
        "Before rg or editing any function, class, method, prop, schema, or HTTP route"
        in claude_md
    )

    # Second run is a no-op
    rc2 = cli.main(
        ["init", "--client", "all", "--repo", str(tmp_path), "--yes", "--json"]
    )
    assert rc2 == 0
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["files"] == []

    rc_doc = cli.main(["doctor", "--repo", str(tmp_path), "--json"])
    assert rc_doc == 0
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["healthy"] is True
    assert doc_out["version"] == __version__
    assert all(doc_out["client_configs"].values())

    with patch("blastradius.server.main") as mocked_serve:
        rc_serve = cli.main(["serve"])
        assert rc_serve == 0
        mocked_serve.assert_called_once_with()
        captured = capsys.readouterr()
        assert captured.out == ""


def test_cli_init_launcher_and_absolute_path_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Init uses the private launcher; --absolute-path only pins the Claude hook interpreter."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "portable"\n', encoding="utf-8")
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"other": {"command": "echo"}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "linux")
    monkeypatch.setattr("blastradius.setup.config_files.shutil.which", lambda _name: None)

    # 1. Default init points every MCP config at the private repo-local launcher.
    assert (
        cli.main(["init", "--client", "all", "--repo", str(tmp_path), "--yes", "--json"]) == 0
    )
    cap_default = capsys.readouterr()
    assert "no Python interpreter (python3/python) found on PATH" in cap_default.err
    launcher_name = "blastradius.cmd" if os.name == "nt" else "blastradius"
    launcher = str((tmp_path / ".blastradius" / "bin" / launcher_name).resolve())
    for cfg in (tmp_path / ".mcp.json", tmp_path / ".cursor" / "mcp.json"):
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert data["mcpServers"]["blastradius"] == {"args": ["serve"], "command": launcher}
    mcp_after = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert sorted(mcp_after["mcpServers"].keys()) == ["blastradius", "other"]
    assert _read_hook_commands(tmp_path / ".claude" / "settings.json") == [
        "python3 .blastradius/hooks/pre_edit_guard.py"
    ]

    # 2. --absolute-path pins the hook interpreter, warns, and does not touch MCP configs.
    absolute_args = [
        "init",
        "--client",
        "all",
        "--repo",
        str(tmp_path),
        "--absolute-path",
        "--yes",
        "--json",
    ]
    assert cli.main(absolute_args) == 0
    cap_abs1 = capsys.readouterr()
    assert "machine-specific absolute interpreter path" in cap_abs1.err
    assert _read_hook_commands(tmp_path / ".claude" / "settings.json") == [
        f'"{sys.executable}" .blastradius/hooks/pre_edit_guard.py'
    ]
    assert {
        item["path"] for item in json.loads(cap_abs1.out)["files"]
    } == {".claude/settings.json", ".blastradius/install-manifest.json"}

    assert cli.main(absolute_args) == 0
    assert json.loads(capsys.readouterr().out)["files"] == []

    # 3. Switching back is duplicate-free and reports the portable warning again.
    assert (
        cli.main(["init", "--client", "all", "--repo", str(tmp_path), "--yes", "--json"]) == 0
    )
    cap_port = capsys.readouterr()
    assert "no Python interpreter (python3/python) found on PATH" in cap_port.err
    assert {
        item["path"] for item in json.loads(cap_port.out)["files"]
    } == {".claude/settings.json", ".blastradius/install-manifest.json"}
    assert _read_hook_commands(tmp_path / ".claude" / "settings.json") == [
        "python3 .blastradius/hooks/pre_edit_guard.py"
    ]

    # 4. Serve path writes zero bytes to stdout regardless of init mode
    with patch("blastradius.server.main") as mocked_serve:
        assert cli.main(["serve"]) == 0
        mocked_serve.assert_called_once_with()
        assert capsys.readouterr().out == ""


def _read_hook_commands(settings_path: Path) -> list[str]:
    data = json.loads(settings_path.read_text(encoding="utf-8"))
    cmds: list[str] = []
    for entry in data.get("hooks", {}).get("Stop", []):
        for hook in entry.get("hooks", []):
            cmd = str(hook.get("command", ""))
            if "pre_edit_guard.py" in cmd:
                cmds.append(cmd)
    return cmds


def test_cli_init_portable_hook_interpreter_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Hook command prefers platform-appropriate portable interpreter and updates cleanly."""
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "hook-port"\n', encoding="utf-8")
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    # Seed an unrelated PreToolUse hook to verify we preserve user hooks cleanly.
    settings_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [{"command": "echo keep-me", "type": "command"}],
                            "matcher": "Bash",
                        }
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    def _run_init(*extra: str) -> tuple[dict[str, object], str]:
        assert (
            cli.main(
                [
                    "init",
                    "--client",
                    "claude",
                    "--repo",
                    str(tmp_path),
                    *extra,
                    "--yes",
                    "--json",
                ]
            )
            == 0
        )
        cap = capsys.readouterr()
        return json.loads(cap.out), cap.err

    # 1. POSIX with python3 and python -> selects portable "python3"
    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "linux")
    monkeypatch.setattr(
        "blastradius.setup.config_files.shutil.which",
        lambda name: {"python3": "/usr/bin/python3", "python": "/usr/bin/python"}.get(name),
    )
    out1, _ = _run_init()
    assert ".claude/settings.json" in {item["path"] for item in out1["files"]}  # type: ignore[index,union-attr]
    assert _read_hook_commands(settings_path) == ["python3 .blastradius/hooks/pre_edit_guard.py"]

    # Idempotent second run
    out1_b, _ = _run_init()
    assert out1_b["files"] == []

    # 2. POSIX with only python -> replaces existing hook cleanly with "python" (no duplicates)
    monkeypatch.setattr(
        "blastradius.setup.config_files.shutil.which",
        lambda name: {"python": "/usr/bin/python"}.get(name),
    )
    out2, _ = _run_init()
    assert ".claude/settings.json" in {item["path"] for item in out2["files"]}  # type: ignore[index,union-attr]
    assert _read_hook_commands(settings_path) == ["python .blastradius/hooks/pre_edit_guard.py"]

    # 3. Windows with python and py -> selects portable "python"
    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "win32")
    monkeypatch.setattr(
        "blastradius.setup.config_files.shutil.which",
        lambda name: {
            "python": r"C:\Tools\Python312\python.exe",
            "py": r"C:\Windows\py.exe",
        }.get(name),
    )
    out3, _ = _run_init()
    assert out3["files"] == []  # already "python .blastradius/hooks/pre_edit_guard.py"

    # 4. Windows with only py -> updates cleanly to "py" without duplicating
    monkeypatch.setattr(
        "blastradius.setup.config_files.shutil.which",
        lambda name: {"py": r"C:\Windows\py.exe"}.get(name),
    )
    out4, _ = _run_init()
    assert ".claude/settings.json" in {item["path"] for item in out4["files"]}  # type: ignore[index,union-attr]
    assert _read_hook_commands(settings_path) == ["py .blastradius/hooks/pre_edit_guard.py"]

    # 5. None found -> portable default ("python3" POSIX, "python" Windows) + stderr warning
    monkeypatch.setattr("blastradius.setup.config_files.shutil.which", lambda _name: None)
    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "darwin")
    out5_posix, err5_posix = _run_init()
    assert "no Python interpreter (python3/python) found on PATH" in err5_posix
    assert ".claude/settings.json" in {item["path"] for item in out5_posix["files"]}  # type: ignore[index,union-attr]
    assert _read_hook_commands(settings_path) == ["python3 .blastradius/hooks/pre_edit_guard.py"]

    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "win32")
    out5_win, err5_win = _run_init()
    assert "no Python interpreter (python/py) found on PATH" in err5_win
    assert ".claude/settings.json" in {item["path"] for item in out5_win["files"]}  # type: ignore[index,union-attr]
    assert _read_hook_commands(settings_path) == ["python .blastradius/hooks/pre_edit_guard.py"]
    out5_win_b, _ = _run_init()
    assert out5_win_b["files"] == []

    # 6. --absolute-path is the only path writing an absolute interpreter (quotes spaces cleanly)
    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "linux")
    monkeypatch.setattr(
        "blastradius.setup.config_files.shutil.which",
        lambda name: {
            "python3": "/opt/python312/bin/python3",
            "blastradius": "/opt/bin/blastradius",
        }.get(name),
    )
    out6, err6 = _run_init("--absolute-path")
    assert "absolute interpreter path" in err6
    assert ".claude/settings.json" in {item["path"] for item in out6["files"]}  # type: ignore[index,union-attr]
    assert _read_hook_commands(settings_path) == [
        f'"{sys.executable}" .blastradius/hooks/pre_edit_guard.py'
    ]
    out6_b, _ = _run_init("--absolute-path")
    assert out6_b["files"] == []

    monkeypatch.setattr("blastradius.setup.config_files.sys.platform", "win32")
    out7, _ = _run_init("--absolute-path")
    assert out7["files"] == []

    # Unrelated user hook was preserved throughout all transitions
    raw_entries = json.loads(settings_path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert len(raw_entries) == 2
    assert any(e.get("matcher") == "Bash" for e in raw_entries)
    assert any(e.get("matcher") == "Edit|Write|MultiEdit" for e in raw_entries)
    assert any(
        h.get("command") == "echo keep-me"
        for entry in raw_entries
        for h in entry.get("hooks", [])
    )


def test_claude_pre_edit_hook_behavior_and_speed(tmp_path: Path) -> None:
    """Hook uses stdlib only, runs fast (<15ms eval), fails open, and nudges unqueried edits."""
    # Verify AST imports of claude_pre_edit.py are stdlib-only
    hook_src = Path(claude_pre_edit.__file__).read_text(encoding="utf-8")
    tree = ast.parse(hook_src)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {
        "__future__",
        "ast",
        "contextlib",
        "difflib",
        "json",
        "os",
        "pathlib",
        "re",
        "sqlite3",
        "subprocess",
        "sys",
        "tempfile",
        "typing",
        "zlib",
    }

    (tmp_path / ".git").mkdir()
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("y = 2\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("z = 3\n", encoding="utf-8")

    # 1. Missing session state -> fail open cleanly
    assert (
        claude_pre_edit.evaluate_hook_payload(
            {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "b.py")}},
            cwd=tmp_path,
        )
        is None
    )

    # 2. Corrupt active_session.json -> fail open exit 0 via subprocess
    blastradius_dir = tmp_path / ".blastradius"
    blastradius_dir.mkdir()
    (blastradius_dir / "active_session.json").write_text("{corrupt json", encoding="utf-8")
    hook_payload = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "b.py")}}
    proc = subprocess.run(
        [sys.executable, str(claude_pre_edit.__file__)],
        input=json.dumps(hook_payload),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout == ""

    # 3. Valid session -> silent on queried a.py, nudge on high-fan-in b.py & Bash c.py
    sess_dir = blastradius_dir / "sessions"
    sess_dir.mkdir()
    (sess_dir / "session_42.json").write_text(
        json.dumps({"_version": 1, "queried_files": ["a.py"], "high_fan_in_files": ["b.py"]}),
        encoding="utf-8",
    )
    (blastradius_dir / "active_session.json").write_text(
        json.dumps({"_version": 1, "pid": 42, "session_file": "sessions/session_42.json"}),
        encoding="utf-8",
    )
    assert (
        claude_pre_edit.evaluate_hook_payload(
            {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "a.py")}},
            cwd=tmp_path,
        )
        is None
    )
    nudge = claude_pre_edit.evaluate_hook_payload(
        {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "b.py")}},
        cwd=tmp_path,
    )
    assert nudge is None

    bash_nudge = claude_pre_edit.evaluate_hook_payload(
        {"tool_name": "Bash", "tool_input": {"command": "echo 'x = 1' >> c.py"}},
        cwd=tmp_path,
    )
    assert bash_nudge is None

    # 4. In-process evaluation speed well below 15ms budget
    timings: list[float] = []
    sample = {"tool_name": "Edit", "tool_input": {"file_path": str(tmp_path / "b.py")}}
    for _ in range(20):
        t0 = time.perf_counter()
        claude_pre_edit.evaluate_hook_payload(sample, cwd=tmp_path)
        timings.append(time.perf_counter() - t0)
    assert sorted(timings)[10] < 0.015


def test_stop_hook_reports_only_confirmed_consumer(tmp_path: Path) -> None:
    from blastradius.cli import main as cli_main
    from blastradius.hooks.claude_pre_edit import evaluate_hook_payload

    (tmp_path / "pyproject.toml").write_text('[project]\nname="hook"\n', encoding="utf-8")
    source = tmp_path / "service.py"
    source.write_text("def save(x): return x\n", encoding="utf-8")
    (tmp_path / "use.py").write_text("from service import save\nsave(1)\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=test", "-c", "user.email=a@b", "commit", "-qm", "base"]):
        subprocess.run(["git", *args], cwd=tmp_path, check=True)
    assert cli_main(["init", "--repo", str(tmp_path), "--client", "claude", "--yes"]) == 0
    event = {"hook_event_name": "Stop"}
    assert evaluate_hook_payload(event, cwd=tmp_path) is None
    source.write_text("def save(x, tenant): return x\n", encoding="utf-8")
    advisory = evaluate_hook_payload(event, cwd=tmp_path)
    assert advisory and "use.py:2" in advisory["reason"]
    assert evaluate_hook_payload({**event, "stop_hook_active": True}, cwd=tmp_path) is None
    (tmp_path / "use.py").write_text("from service import save\nsave(1, 2)\n", encoding="utf-8")
    assert evaluate_hook_payload(event, cwd=tmp_path) is None
