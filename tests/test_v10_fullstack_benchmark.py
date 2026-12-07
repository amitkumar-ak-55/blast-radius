"""End-to-end v1.0.0 verification on fullstack_rbac_repo and committed benchmarks."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from blastradius import __version__
from blastradius.server import (
    _graph_cache,
    ensure_graph_state,
    run_get_blast_radius,
    run_get_symbol_context,
    run_verify_edit_impact,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FULLSTACK_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "fullstack_rbac_repo"
BENCHMARKS_DIR = REPO_ROOT / "benchmarks"


def test_fullstack_anchor_case_fastapi_di_pydantic_and_cross_stack() -> None:
    """Verify nested FastAPI routers, DI factory closures, Pydantic DTOs, and HTTP contracts."""
    _graph_cache.clear()
    try:
        graph, _, _ = ensure_graph_state(FULLSTACK_FIXTURE)
        server_paths = {
            ep.path
            for _norm, items in graph._endpoints_by_norm_path.items()
            for ep, _is_param in items
            if ep.role == "server"
        }
        assert len(server_paths) >= 11
        assert "/api/v1/auth/me" in server_paths
        assert "/api/v1/orders/{order_id}/cancel" in server_paths
        assert "/api/v1/admin/users/{user_id}/role" in server_paths

        # Editing get_current_user reaches orders, auth, admin (via require_role closure), and TS
        user_blast = run_get_blast_radius(
            "backend/app/deps.py", 22, repo_path=str(FULLSTACK_FIXTURE), change_type="signature"
        )
        aff_files = {a["file"] for a in user_blast["affected"]}
        assert {
            "backend/app/routers/auth.py",
            "backend/app/routers/orders.py",
            "backend/app/routers/admin.py",
            "frontend/src/lib/apiClient.ts",
            "frontend/src/hooks/useAuth.ts",
            "frontend/src/app/dashboard/page.tsx",
        } <= aff_files

        # Editing read_me surfaces explicit GET /api/v1/auth/me API contract to apiClient.ts
        me_blast = run_get_blast_radius(
            "backend/app/routers/auth.py",
            20,
            repo_path=str(FULLSTACK_FIXTURE),
            change_type="return_type",
        )
        assert any(
            c["kind"] == "api_contract" and c["name"] == "GET /api/v1/auth/me"
            for c in me_blast["contracts"]
        )
        assert any(
            a["file"] == "frontend/src/lib/apiClient.ts" and a["confidence"] == "direct"
            for a in me_blast["affected"]
        )

        # TokenPayload schema change captures all dependencies, routers, and tests
        dto_blast = run_get_blast_radius(
            "backend/app/models/auth.py",
            8,
            repo_path=str(FULLSTACK_FIXTURE),
            change_type="schema_or_dto",
        )
        test_files = {t["file"] for t in dto_blast["test_files"]}
        assert {
            "backend/tests/test_rbac_api.py",
            "backend/tests/test_orders_api.py",
            "frontend/src/components/Navbar.test.tsx",
            "frontend/src/hooks/useAuth.test.ts",
        } <= test_files
    finally:
        shutil.rmtree(FULLSTACK_FIXTURE / ".blastradius", ignore_errors=True)


def test_fullstack_nextjs_edit_scope_jsx_props_and_mocks() -> None:
    """Verify tight edit_scope in 300-line Navbar.tsx, JSX props, and vi.mock test hit."""
    _graph_cache.clear()
    try:
        blast = run_get_blast_radius(
            "frontend/src/components/Navbar.tsx",
            213,
            repo_path=str(FULLSTACK_FIXTURE),
            change_type="jsx_prop",
        )
        scope = blast.get("edit_scope")
        assert scope is not None
        assert scope["file_total_lines"] >= 300
        start, end = scope["editable_line_span"]
        assert (end - start) <= 35

        aff = {a["file"]: a["confidence"] for a in blast["affected"]}
        assert aff["frontend/src/app/dashboard/page.tsx"] == "direct"
        assert aff["frontend/src/app/layout.tsx"] == "via-import"
        assert any(
            t["file"] == "frontend/src/components/Navbar.test.tsx" for t in blast["test_files"]
        )

        ctx = run_get_symbol_context(
            "ThemeIconButton", include_body=True, repo_path=str(FULLSTACK_FIXTURE)
        )
        assert ctx["definitions"]
        assert "theme" in str(ctx["definitions"][0]) or ctx["callers"]
        assert any(c["file"] == "frontend/src/app/dashboard/page.tsx" for c in ctx["callers"])
    finally:
        shutil.rmtree(FULLSTACK_FIXTURE / ".blastradius", ignore_errors=True)


def test_fullstack_post_edit_verify_impact_diff_containment(tmp_path: Path) -> None:
    """Verify verify_edit_impact flags undeclared breakage and un-updated callers on copy."""
    repo_copy = tmp_path / "rbac"
    shutil.copytree(
        FULLSTACK_FIXTURE,
        repo_copy,
        ignore=shutil.ignore_patterns(".blastradius", "__pycache__", ".pytest_cache"),
    )
    _graph_cache.clear()
    run_get_blast_radius(
        "backend/app/deps.py", 29, repo_path=str(repo_copy), change_type="signature"
    )

    deps_path = repo_copy / "backend" / "app" / "deps.py"
    old_src = deps_path.read_text(encoding="utf-8")
    new_src = old_src.replace(
        "def require_role(required_role: str)",
        "def require_role(required_role: str, audit: bool)",
    )
    deps_path.write_text(new_src, encoding="utf-8")

    diff_text = (
        "--- a/backend/app/deps.py\n"
        "+++ b/backend/app/deps.py\n"
        "@@ -29 +29 @@\n"
        "-def require_role(required_role: str) -> Callable[[TokenPayload], TokenPayload]:\n"
        "+def require_role(required_role: str, audit: bool) -> "
        "Callable[[TokenPayload], TokenPayload]:\n"
    )
    res = run_verify_edit_impact(
        filepath="backend/app/deps.py",
        modified_lines=29,
        diff_text=diff_text,
        failed_tests=["backend/tests/test_rbac_api.py"],
        repo_path=str(repo_copy),
        run_typecheck=False,
    )
    actual_changes = {c["actual_change"] for c in res["ast_change_classifications"]}
    assert "signature_changed" in actual_changes
    assert "backend/app/routers/admin.py" in res["unmodified_predicted_files"]
    assert "backend/tests/test_rbac_api.py" in res["predicted_test_hits"]
    assert res["missed_test_files"] == []
    assert res["test_recall"] == 1.0


def test_committed_fullstack_and_git_replay_benchmarks() -> None:
    """Validate committed fullstack and git-replay benchmark artifacts."""
    assert __version__ == "1.3.0"
    tasks = json.loads((BENCHMARKS_DIR / "tasks" / "tasks_fullstack.json").read_text("utf-8"))
    fs_eval = json.loads((BENCHMARKS_DIR / "results" / "fullstack_eval.json").read_text("utf-8"))
    git_eval = json.loads((BENCHMARKS_DIR / "results" / "git_replay_eval.json").read_text("utf-8"))

    assert fs_eval["mode"] == "static_fullstack"
    assert fs_eval["task_count"] == len(tasks) == 8
    assert fs_eval["runs_per_task"] == 3
    assert fs_eval["schema_overhead"]["tool_count"] == 5
    assert fs_eval["schema_overhead"]["pct_reduction_vs_v05"] > 20.0
    assert (
        fs_eval["summary"]["v1_f1"]["median"]
        > fs_eval["summary"]["lexical_baseline_f1"]["median"]
    )
    assert fs_eval["summary"]["v1_recall"]["median"] == 1.0
    assert fs_eval["summary"]["v1_test_recall"]["median"] == 1.0

    assert git_eval["mode"] == "git_replay"
    assert git_eval["commit_count"] >= 5
    assert (
        git_eval["summary"]["v1_f1"]["mean"]
        > git_eval["summary"]["lexical_baseline_f1"]["mean"]
    )
    assert (
        git_eval["summary"]["v1_recall"]["mean"]
        > git_eval["summary"]["lexical_baseline_recall"]["mean"]
    )
    assert "ast_routed_test_recall" in git_eval["summary"]


def test_pinned_git_replay_commits_exist_unless_shallow() -> None:
    """Verify pinned 40-char git-replay SHAs exist on full clones; skip cleanly when shallow."""
    manifest_path = BENCHMARKS_DIR / "tasks" / "git_replay_commits.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    commits = manifest["commits"]
    assert len(commits) == 9
    assert all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in commits)

    shallow_proc = subprocess.run(
        ["git", "rev-parse", "--is-shallow-repository"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if shallow_proc.returncode != 0:
        pytest.skip("git repository metadata unavailable")
    is_shallow = shallow_proc.stdout.strip().lower() == "true"

    missing: list[str] = []
    for sha in commits:
        probe = subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            missing.append(sha)

    if missing and is_shallow:
        pytest.skip("shallow git checkout; historical git-replay SHAs unavailable")
    assert missing == [], f"Missing pinned git-replay commits in full clone: {missing}"


def test_run_fullstack_agent_benchmark_mocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise run_fullstack_agent_benchmark with a mocked Codex subprocess.

    Verifies the JSON schema, out_of_scope_lines calculation, and that a
    throwaway git repo is initialized -- without making real LLM API calls.
    """
    import benchmarks.fullstack_agent as fa

    _graph_cache.clear()
    tasks = [
        {
            "id": "fs-py-get-current-user",
            "filepath": "backend/app/deps.py",
            "modified_lines": 22,
            "symbol": "backend.app.deps.get_current_user",
            "change_type": "signature",
            "expected_caller_files": ["backend/app/routers/auth.py"],
            "expected_test_files": ["backend/tests/test_rbac_api.py"],
            "agent_prompt": "Change get_current_user.",
            "kind": "signature",
            "test_command": "pytest backend/tests -q",
        }
    ]

    jsonl = "\n".join(
        [
            '{"type":"turn.started"}',
            '{"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":0,"output_tokens":50,"reasoning_output_tokens":0}}',
            '{"type":"item.completed","item":{"type":"mcp_tool_call","tool":"get_blast_radius"}}',
            '{"type":"item.completed","item":{"type":"command_execution"}}',
        ]
    )

    class _FakeCompletedProcess:
        def __init__(self, returncode: int, stdout: str, stderr: str = "") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    original_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "codex" in cmd_str:
            return _FakeCompletedProcess(0, jsonl)
        if "pytest" in cmd_str:
            return _FakeCompletedProcess(0, "collected 0 items\n\nno tests ran\n")
        return original_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fake_run)

    report = fa.run_fullstack_agent_benchmark(tasks, FULLSTACK_FIXTURE, runs=1, timeout_s=60)

    assert report["mode"] == "agent_fullstack"
    assert report["fixture"] == "tests/fixtures/fullstack_rbac_repo"
    assert report["task_count"] == 1
    assert report["runs_per_condition"] == 1
    assert "schema_overhead" in report
    assert report["schema_overhead"]["tool_count"] == 5
    assert report["schema_overhead"]["pct_reduction_vs_v05"] > 20.0

    runs = report["runs"]
    assert len(runs) == 2  # without_tools + with_tools
    assert {r["condition"] for r in runs} == {"without_tools", "with_tools"}

    for r in runs:
        assert r["task_id"] == "fs-py-get-current-user"
        assert r["repo"] == "fullstack_rbac_repo"
        assert r["run"] == 1
        assert r["wall_time_s"] >= 0
        assert r["turns"] == 1
        assert r["input_tokens"] == 100
        assert r["output_tokens"] == 50
        assert r["total_tool_calls"] == 2
        for key in (
            "passed",
            "target_changed",
            "changed_files",
            "unexpected_edits",
            "stale_files",
        ):
            assert key in r
        # Line-level containment metrics (no edits were made by the mocked agent).
        assert r["out_of_scope_lines"] == 0
        assert "diff_containment_warnings" in r
        assert isinstance(r["diff_containment_warnings"], list)

    # Condition summaries present and well-formed.
    for cond in ("without_tools", "with_tools"):
        s = report["summary"][cond]
        for key in (
            "runs",
            "passed",
            "pass_rate",
            "wall_time_s",
            "turns",
            "total_tool_calls",
            "input_tokens",
            "output_tokens",
            "wrong_edit_count",
            "median_out_of_scope_lines",
        ):
            assert key in s
        assert s["median_out_of_scope_lines"] == 0


def test_build_codex_cmd_and_tool_reminder_use_venv_and_5_tools() -> None:
    """_build_codex_cmd pins sys.executable, startup timeout, required=true, and 5-tool names."""
    import benchmarks.fullstack_agent as fa
    from benchmarks.run import _build_codex_cmd

    cmd = _build_codex_cmd(FULLSTACK_FIXTURE, with_tools=True, prompt="hi")
    py_posix = Path(sys.executable).as_posix()
    assert f'mcp_servers.blastradius.command="{py_posix}"' in cmd
    assert "mcp_servers.blastradius.startup_timeout_sec=30" in cmd
    assert "mcp_servers.blastradius.required=true" in cmd
    assert "get_blast_radius" in fa._TOOL_REMINDER
    assert "get_symbol_context" in fa._TOOL_REMINDER
    assert "verify_edit_impact" in fa._TOOL_REMINDER
    assert "get_symbol_callers" not in fa._TOOL_REMINDER


def test_git_replay_scoring_separates_code_precision_from_test_recall() -> None:
    """_score_git_replay_prediction isolates non-test code precision from test_files."""
    from benchmarks.eval_modes import _score_git_replay_prediction

    # When gt_code is non-empty, predicted test_files must not inflate code denominator,
    # while test_recall uses recall (1.0 when gt_tests is empty, or hit ratio otherwise).
    m = _score_git_replay_prediction(
        pred_affected={"src/a.py", "tests/test_a.py"},
        pred_tests={"tests/test_a.py", "tests/test_b.py"},
        gt_code={"src/a.py", "src/b.py"},
        gt_tests=set(),
    )
    assert m == {"f1": 0.6667, "precision": 1.0, "recall": 0.5, "test_recall": 1.0}

    # Test-only external commit (gt_code empty): evaluates predicted test coverage cleanly.
    m_test_only = _score_git_replay_prediction(
        pred_affected=set(),
        pred_tests={"tests/test_a.py"},
        gt_code=set(),
        gt_tests={"tests/test_a.py", "tests/test_c.py"},
    )
    assert m_test_only == {"f1": 0.6667, "precision": 1.0, "recall": 0.5, "test_recall": 0.5}
