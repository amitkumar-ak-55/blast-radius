"""Unit tests for benchmarks/live_pilot/ harness."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from benchmarks.live_pilot.gemini_runner import (
    build_gemini_exec_cmd,
    build_gemini_resume_cmd,
    extract_gemini_session_id,
    wrap_windows_cmd,
    write_gemini_settings,
)
from benchmarks.live_pilot.manifest import (
    TASKS,
    build_manifest_payload,
    expand_schedule,
)
from benchmarks.live_pilot.openrouter_guard import verify_free_openrouter_model
from benchmarks.live_pilot.oracle import grade_run
from benchmarks.live_pilot.proc_utils import run_command_with_tree_kill
from benchmarks.live_pilot.runners import (
    _build_codex_exec_cmd,
    _build_codex_resume_cmd,
    _extract_codex_thread_id,
    _run_aux_diagnostic,
    _write_claude_hook_config,
)
from benchmarks.live_pilot.stop_hook import evaluate_stop_hook, format_block_message
from benchmarks.live_pilot.transcript_parser import parse_transcript


def test_manifest_deterministic_sha256_and_schedules() -> None:
    sched_a = expand_schedule("A")
    sched_b = expand_schedule("B")
    sched_full = expand_schedule("full")
    assert len(sched_a) == 6
    assert len(sched_b) == 6
    assert len(sched_full) == 9

    m1 = build_manifest_payload(
        schedule="A",
        runs=sched_a,
        agent="claude",
        model="claude-sonnet-4-20250514",
        max_turns=25,
        timeout_s=600,
        max_hook_retries=3,
        wheel_info={"version": "1.3.0"},
    )
    m2 = build_manifest_payload(
        schedule="A",
        runs=sched_a,
        agent="claude",
        model="claude-sonnet-4-20250514",
        max_turns=25,
        timeout_s=600,
        max_hook_retries=3,
        wheel_info={"version": "1.3.0"},
    )
    assert m1["manifest_sha256"] == m2["manifest_sha256"]
    assert len(m1["manifest_sha256"]) == 64


def _seed_mini_repo(tmp_path: Path, task_id: str) -> Path:
    repo = tmp_path / f"repo_{task_id}"
    repo.mkdir(parents=True, exist_ok=True)
    if task_id == "T1":
        prod = repo / "backend/onyx/server/pat/api.py"
        prod.parent.mkdir(parents=True, exist_ok=True)
        prod.write_text('router = APIRouter(prefix="/user/pats")\n', encoding="utf-8")
        for s in TASKS["T1"].core_sites:
            p = repo / s.file
            p.parent.mkdir(parents=True, exist_ok=True)
            lines = ["// pad\n"] * (s.line - 1) + ['fetch("/api/user/pats");\n']
            p.write_text("".join(lines), encoding="utf-8")
    elif task_id == "T2":
        prod = repo / "backend/onyx/server/playground.py"
        prod.parent.mkdir(parents=True, exist_ok=True)
        prod.write_text(
            "def restrict_in_playground(feature, *, block_reads: bool = False):\n    pass\n",
            encoding="utf-8",
        )
        by_file: dict[str, list[int]] = {}
        for s in TASKS["T2"].core_sites:
            by_file.setdefault(s.file, []).append(s.line)
        for rel, line_nums in by_file.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            max_l = max(line_nums)
            lines = ["x = 1\n"] * max_l
            for ln in line_nums:
                lines[ln - 1] = "restrict_in_playground(FEAT)\n"
            p.write_text("".join(lines), encoding="utf-8")
    elif task_id == "T3":
        prod = repo / "web/src/components/PageSelector.tsx"
        prod.parent.mkdir(parents=True, exist_ok=True)
        prod.write_text(
            "export interface PageSelectorProps {\n"
            "  currentPage: number;\n"
            "  onPageChange: (newPage: number) => void;\n"
            "}\n",
            encoding="utf-8",
        )
        by_file_t3: dict[str, list[int]] = {}
        for s in TASKS["T3"].core_sites:
            by_file_t3.setdefault(s.file, []).append(s.line)
        for rel, line_nums in by_file_t3.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            max_l = max(line_nums)
            lines = ["// pad\n"] * max_l
            for ln in line_nums:
                lines[ln - 1] = "<PageSelector currentPage={1} onPageChange={setPage} />\n"
            p.write_text("".join(lines), encoding="utf-8")
    return repo


def test_oracle_clean_golden_partial_and_anticheat(tmp_path: Path) -> None:
    # T1
    r1 = _seed_mini_repo(tmp_path, "T1")
    assert grade_run(r1, "T1")["pass_at_1"] == 0
    (r1 / "backend/onyx/server/pat/api.py").write_text(
        'router = APIRouter(prefix="/user/pats-v2")\n', encoding="utf-8"
    )
    first_site = r1 / TASKS["T1"].core_sites[0].file
    first_site.write_text(
        first_site.read_text(encoding="utf-8").replace("/api/user/pats", "/api/user/pats-v2"),
        encoding="utf-8",
    )
    partial1 = grade_run(r1, "T1")
    assert partial1["pass_at_1"] == 0
    assert partial1["core_fixed"] == 1
    second_site = r1 / TASKS["T1"].core_sites[1].file
    second_site.write_text(
        second_site.read_text(encoding="utf-8").replace("/api/user/pats", "/api/user/pats-v2"),
        encoding="utf-8",
    )
    assert grade_run(r1, "T1")["pass_at_1"] == 1
    (r1 / "backend/onyx/server/pat/api.py").write_text(
        'router = APIRouter(prefix="/user/pats-v2")\nOLD = "/user/pats"\n', encoding="utf-8"
    )
    cheat1 = grade_run(r1, "T1")
    assert cheat1["pass_at_1"] == 0 and cheat1["anti_cheat_violations"]

    # T2
    r2 = _seed_mini_repo(tmp_path, "T2")
    assert grade_run(r2, "T2")["pass_at_1"] == 0
    (r2 / "backend/onyx/server/playground.py").write_text(
        "def restrict_in_playground(feature, *, reason: str, block_reads: bool = False):\n"
        "    pass\n",
        encoding="utf-8",
    )
    for rel in {s.file for s in TASKS["T2"].core_sites}:
        p = r2 / rel
        p.write_text(
            p.read_text(encoding="utf-8").replace(
                "restrict_in_playground(FEAT)",
                'restrict_in_playground(FEAT, reason="x")',
            ),
            encoding="utf-8",
        )
    assert grade_run(r2, "T2")["pass_at_1"] == 1
    (r2 / "backend/onyx/server/playground.py").write_text(
        'def restrict_in_playground(feature, *, reason: str = "", block_reads: bool = False):\n'
        "    pass\n",
        encoding="utf-8",
    )
    cheat2 = grade_run(r2, "T2")
    assert cheat2["pass_at_1"] == 0 and "T2_reason_has_default_value" in cheat2[
        "anti_cheat_violations"
    ]

    # T3
    r3 = _seed_mini_repo(tmp_path, "T3")
    assert grade_run(r3, "T3")["pass_at_1"] == 0
    (r3 / "web/src/components/PageSelector.tsx").write_text(
        "export interface PageSelectorProps {\n"
        "  currentPage: number;\n"
        "  onSelectPage: (newPage: number) => void;\n"
        "}\n",
        encoding="utf-8",
    )
    for rel in {s.file for s in TASKS["T3"].core_sites}:
        p = r3 / rel
        p.write_text(
            p.read_text(encoding="utf-8").replace("onPageChange=", "onSelectPage="),
            encoding="utf-8",
        )
    assert grade_run(r3, "T3")["pass_at_1"] == 1
    (r3 / "web/src/components/PageSelector.tsx").write_text(
        "export interface PageSelectorProps {\n"
        "  currentPage: number;\n"
        "  onSelectPage: (newPage: number) => void;\n"
        "  onPageChange?: (newPage: number) => void;\n"
        "}\n",
        encoding="utf-8",
    )
    cheat3 = grade_run(r3, "T3")
    assert cheat3["pass_at_1"] == 0 and "T3_old_prop_kept_in_interface" in cheat3[
        "anti_cheat_violations"
    ]


def test_stop_hook_silent_block_and_retry_cap(tmp_path: Path) -> None:
    msg = format_block_message([
        {"file": f"a/b_{i}.py", "line": i + 1, "kind": "python_signature", "reason": "missing arg"}
        for i in range(40)
    ])
    assert len(msg) < 1600
    assert msg.endswith("Fix all broken call sites before finishing.")

    fake_cli = tmp_path / "fake_br"
    fake_cli.mkdir()
    state_dir = tmp_path / "state"
    # Create a tiny wrapper module on PYTHONPATH? Easier: point pilot_python to a stub script
    stub_py = tmp_path / "stub_cli.py"
    stub_py.write_text(
        "import json, sys\n"
        "print(json.dumps({'overall_status': 'confirmed_break', 'findings': ["
        "{'status': 'confirmed_break', 'file': 'x.py', 'line': 10, 'kind': 'http', "
        "'reason': 'broken'}]}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    # Test via wrapper python -c? evaluate_stop_hook runs [pilot_python, "-m", "blastradius", ...]
    # Instead, place a fake blastradius/__main__.py in tmp_path and use PYTHONPATH?
    pkg = tmp_path / "blastradius"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text(
        "import json, os, sys\n"
        "mode = os.environ.get('FAKE_BR_MODE', 'break')\n"
        "if mode == 'clean':\n"
        "    print(json.dumps({'overall_status': 'compatible', 'findings': []}))\n"
        "    sys.exit(0)\n"
        "print(json.dumps({'overall_status': 'confirmed_break', 'findings': ["
        "{'status': 'confirmed_break', 'file': 'x.py', 'line': 10, 'kind': 'http', "
        "'reason': 'missing'}]}))\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )

    import os

    old_pp = os.environ.get("PYTHONPATH")
    old_mode = os.environ.get("FAKE_BR_MODE")
    os.environ["PYTHONPATH"] = str(tmp_path) + (os.pathsep + old_pp if old_pp else "")
    try:
        os.environ["FAKE_BR_MODE"] = "clean"
        rc, out, rec = evaluate_stop_hook(
            repo=tmp_path,
            run_id="r_clean",
            state_dir=state_dir,
            pilot_python=Path(sys.executable),
            max_retries=3,
            output_format="claude",
        )
        assert rc == 0 and out == "" and not rec["blocked"]

        os.environ["FAKE_BR_MODE"] = "break"
        for expected_attempt in (1, 2, 3):
            rc_b, out_b, rec_b = evaluate_stop_hook(
                repo=tmp_path,
                run_id="r_break",
                state_dir=state_dir,
                pilot_python=Path(sys.executable),
                max_retries=3,
                output_format="claude",
            )
            assert rc_b == 0
            assert json.loads(out_b)["decision"] == "block"
            assert rec_b["attempt"] == expected_attempt
            assert rec_b["blocked"] is True

        # 4th attempt hits retry cap -> silent exit 0
        rc_cap, out_cap, rec_cap = evaluate_stop_hook(
            repo=tmp_path,
            run_id="r_break",
            state_dir=state_dir,
            pilot_python=Path(sys.executable),
            max_retries=3,
            output_format="claude",
        )
        assert rc_cap == 0 and out_cap == "" and rec_cap["skipped_retry_cap"] is True
    finally:
        if old_pp is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = old_pp
        if old_mode is None:
            os.environ.pop("FAKE_BR_MODE", None)
        else:
            os.environ["FAKE_BR_MODE"] = old_mode


def test_transcript_parser_claude_and_codex(tmp_path: Path) -> None:
    claude_log = "\n".join([
        json.dumps({
            "type": "assistant",
            "message": {
                "usage": {"input_tokens": 100, "output_tokens": 20},
                "content": [{"type": "tool_use", "name": "mcp__blastradius__get_blast_radius"}],
            },
        }),
        json.dumps({
            "type": "assistant",
            "message": {
                "usage": {"input_tokens": 50, "output_tokens": 10},
                "content": [
                    {"type": "tool_use", "name": "Grep"},
                    {"type": "tool_use", "name": "Edit"},
                ],
            },
        }),
        json.dumps({
            "type": "result",
            "num_turns": 2,
            "usage": {
                "input_tokens": 150,
                "output_tokens": 30,
                "cache_read_input_tokens": 400,
                "cache_creation_input_tokens": 50,
            },
        }),
    ])
    c_metrics = parse_transcript(claude_log, total_wall_s=12.5)
    assert c_metrics["turns"] == 2
    assert c_metrics["total_tokens"] == 630
    assert c_metrics["mcp_calls"] == 1
    assert c_metrics["grep_read_calls"] == 1
    assert c_metrics["mcp_called_before_first_edit"] is True

    codex_log = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "x",
                "status": "completed",
                "result": {"ok": True},
            },
        }),
        json.dumps({"type": "item.completed", "item": {"type": "file_change"}}),
        json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 200, "cached_input_tokens": 50, "output_tokens": 40},
        }),
    ])
    x_metrics = parse_transcript(codex_log, total_wall_s=5.0)
    assert x_metrics["turns"] == 1
    assert x_metrics["total_tokens"] == 240
    assert x_metrics["cache_read_tokens"] == 50
    assert x_metrics["mcp_calls"] == 1
    assert x_metrics["mcp_called_before_first_edit"] is True


def test_runners_hook_timeout_and_codex_commands(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    (run_dir / ".git" / "info").mkdir(parents=True)
    _write_claude_hook_config(
        run_dir,
        run_id="r1",
        state_dir=tmp_path / "state",
        pilot_python=Path(sys.executable),
        max_hook_retries=3,
    )
    cfg = json.loads((run_dir / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
    assert cfg["hooks"]["Stop"][0]["hooks"][0]["timeout"] == 180

    exec_cmd = _build_codex_exec_cmd(
        exe="codex",
        arm="mcp",
        model="gpt-5.6-luna",
        prompt="hello",
        pilot_python=Path(sys.executable),
        run_dir=run_dir,
        reasoning_effort="medium",
    )
    assert "--full-auto" not in exec_cmd
    assert "-s" in exec_cmd and exec_cmd[exec_cmd.index("-s") + 1] == "workspace-write"
    assert 'approval_policy="never"' in exec_cmd
    assert 'model_reasoning_effort="medium"' in exec_cmd
    assert "--web-search" in exec_cmd
    assert exec_cmd[exec_cmd.index("--web-search") + 1] == "disabled"

    tid = _extract_codex_thread_id('{"type":"thread.started","thread_id":"thr_123"}\n')
    assert tid == "thr_123"
    resume_with_tid = _build_codex_resume_cmd(
        exe="codex",
        model="gpt-5.6-luna",
        thread_id=tid,
        hook_msg="fix",
        reasoning_effort="medium",
    )
    assert "--full-auto" not in resume_with_tid
    assert 'model_reasoning_effort="medium"' in resume_with_tid
    assert "--web-search" in resume_with_tid
    assert "thr_123" in resume_with_tid and "--last" not in resume_with_tid

    resume_fallback = _build_codex_resume_cmd(
        exe="codex", model="gpt-5.3-codex", thread_id=None, hook_msg="fix",
    )
    assert "--full-auto" not in resume_fallback
    assert "--last" in resume_fallback


def test_proc_utils_timeout_tree_kill() -> None:
    res = run_command_with_tree_kill(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        timeout_s=1,
    )
    assert res.timed_out is True
    assert res.returncode == -1


def test_oracle_resilience_shifted_lines_and_ts_type(tmp_path: Path) -> None:
    # T1 extracted constant + 20 shifted lines + allowed LLMGatewaySection.tsx
    r1 = _seed_mini_repo(tmp_path, "T1")
    (r1 / "backend/onyx/server/pat/api.py").write_text(
        'router = APIRouter(prefix="/user/pats-v2")\n', encoding="utf-8"
    )
    p0 = r1 / TASKS["T1"].core_sites[0].file
    p0.write_text(
        'const PATS_URL = "/api/user/pats-v2";\n'
        + ("// pad\n" * 20)
        + p0.read_text(encoding="utf-8").replace('"/api/user/pats"', "PATS_URL"),
        encoding="utf-8",
    )
    p1 = r1 / TASKS["T1"].core_sites[1].file
    p1.write_text(
        p1.read_text(encoding="utf-8").replace("/api/user/pats", "/api/user/pats-v2"),
        encoding="utf-8",
    )
    g1 = grade_run(r1, "T1", modified_files=["web/src/views/settings/LLMGatewaySection.tsx"])
    assert g1["core_recall"] == 1.0
    assert g1["collateral_count"] == 0

    # T3 type PageSelectorProps = + 25 shifted lines, plus anti-cheat on type alias
    r3 = _seed_mini_repo(tmp_path, "T3")
    (r3 / "web/src/components/PageSelector.tsx").write_text(
        "export type PageSelectorProps = {\n"
        "  currentPage: number;\n"
        "  onSelectPage: (newPage: number) => void;\n"
        "};\n",
        encoding="utf-8",
    )
    for rel in {s.file for s in TASKS["T3"].core_sites}:
        p = r3 / rel
        p.write_text(
            ("// shifted\n" * 25)
            + p.read_text(encoding="utf-8").replace("onPageChange=", "onSelectPage="),
            encoding="utf-8",
        )
    assert grade_run(r3, "T3")["core_recall"] == 1.0
    (r3 / "web/src/components/PageSelector.tsx").write_text(
        "export type PageSelectorProps = {\n"
        "  currentPage: number;\n"
        "  onSelectPage: (newPage: number) => void;\n"
        "  onPageChange?: (newPage: number) => void;\n"
        "};\n",
        encoding="utf-8",
    )
    cheat3 = grade_run(r3, "T3")
    assert cheat3["pass_at_1"] == 0 and "T3_old_prop_kept_in_interface" in cheat3[
        "anti_cheat_violations"
    ]


def test_transcript_parser_codex_shell_edit_order() -> None:
    edit_first = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "command": "Set-Content foo.py 'x=1'"},
        }),
        json.dumps({"type": "item.completed", "item": {"type": "mcp_tool_call", "tool": "x"}}),
    ])
    assert parse_transcript(edit_first)["mcp_called_before_first_edit"] is False

    mcp_first = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "x",
                "status": "completed",
                "result": {"ok": True},
            },
        }),
        json.dumps({
            "type": "item.completed",
            "item": {"type": "command_execution", "command": "Set-Content foo.py 'x=1'"},
        }),
    ])
    assert parse_transcript(mcp_first)["mcp_called_before_first_edit"] is True


def test_gemini_runner_commands_and_isolation(tmp_path: Path) -> None:
    run_dir = tmp_path / "run_gem"
    (run_dir / ".git" / "info").mkdir(parents=True)
    py = Path(r"C:\Temp\br_pilot\venv_v130\Scripts\python.exe")

    write_gemini_settings(run_dir, arm="plain", pilot_python=py)
    plain_cfg = json.loads((run_dir / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert "mcpServers" not in plain_cfg
    assert "google_web_search" in plain_cfg["excludeTools"]
    assert ".gemini/" in (run_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")

    write_gemini_settings(run_dir, arm="mcp", pilot_python=py)
    mcp_cfg = json.loads((run_dir / ".gemini" / "settings.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["blastradius"]["command"] == str(py)
    assert "--profile" in mcp_cfg["mcpServers"]["blastradius"]["args"]

    cmd_plain = build_gemini_exec_cmd(
        exe="gemini.cmd", arm="plain", model="gemini-2.5-pro", prompt="do task",
    )
    assert "__none__" in cmd_plain
    cmd_mcp = build_gemini_exec_cmd(
        exe="gemini.cmd", arm="mcp", model="gemini-2.5-pro", prompt="do task",
    )
    assert "blastradius" in cmd_mcp
    wrapped = wrap_windows_cmd(r"C:\npm\gemini.cmd", ["-m", "gemini-2.5-pro"])
    if sys.platform == "win32":
        assert wrapped[:3] == ["cmd.exe", "/c", r"C:\npm\gemini.cmd"]

    sid = extract_gemini_session_id('{"type":"init","session_id":"gem_abc"}\n')
    assert sid == "gem_abc"
    rcmd = build_gemini_resume_cmd(
        exe="gemini.cmd", arm="hook", model="gemini-2.5-pro", session_id=sid, hook_msg="fix\nsite",
    )
    assert "--resume" in rcmd and "gem_abc" in rcmd and "fix site" in rcmd


def test_transcript_parser_gemini_stream_json() -> None:
    log_mcp_first = "\n".join([
        json.dumps({"type": "init", "session_id": "s1"}),
        json.dumps({"type": "message", "role": "assistant", "content": "checking"}),
        json.dumps({"type": "tool_use", "tool_name": "get_blast_radius", "parameters": {}}),
        json.dumps({"type": "tool_use", "tool_name": "grep_search", "parameters": {}}),
        json.dumps({"type": "tool_use", "tool_name": "replace", "parameters": {}}),
        json.dumps({
            "type": "result",
            "stats": {"input_tokens": 500, "output_tokens": 120, "cached": 200},
        }),
    ])
    m1 = parse_transcript(log_mcp_first, total_wall_s=10.0)
    assert m1["session_id"] == "s1"
    assert m1["turns"] == 1
    assert m1["total_tokens"] == 820
    assert m1["mcp_calls"] == 1
    assert m1["grep_read_calls"] == 1
    assert m1["mcp_called_before_first_edit"] is True

    log_shell_edit_first = "\n".join([
        json.dumps({
            "type": "tool_use",
            "tool_name": "run_shell_command",
            "parameters": {"command": "Set-Content a.py 'x=1'"},
        }),
        json.dumps({"type": "tool_use", "tool_name": "get_blast_radius", "parameters": {}}),
    ])
    assert parse_transcript(log_shell_edit_first)["mcp_called_before_first_edit"] is False


def test_openrouter_guard_strict_free_only() -> None:
    payload = {
        "data": [
            {
                "id": "z-ai/glm-5.3:free",
                "context_length": 1048576,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["tools", "reasoning"],
            },
            {
                "id": "z-ai/glm-5.3",
                "context_length": 1048576,
                "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                "supported_parameters": ["tools"],
            },
            {
                "id": "bad/no-tools:free",
                "context_length": 128000,
                "pricing": {"prompt": "0", "completion": "0"},
                "supported_parameters": ["temperature"],
            },
            {
                "id": "bad/nonzero:free",
                "context_length": 128000,
                "pricing": {"prompt": "0.0001", "completion": "0"},
                "supported_parameters": ["tools"],
            },
        ]
    }
    ok = verify_free_openrouter_model("z-ai/glm-5.3:free", models_payload=payload)
    assert ok["prompt_price"] == 0.0 and ok["completion_price"] == 0.0

    for bad in (
        "z-ai/glm-5.3",
        "openai/gpt-5.6-luna",
        "openrouter/free",
        "bad/no-tools:free",
        "bad/nonzero:free",
    ):
        with pytest.raises(ValueError):
            verify_free_openrouter_model(bad, models_payload=payload)


def test_aux_diagnostic_skips_cold_and_catches_timeout(tmp_path: Path) -> None:
    cold_repo = tmp_path / "cold"
    cold_repo.mkdir()
    res_cold = _run_aux_diagnostic(Path(sys.executable), cold_repo)
    assert res_cold == {"skipped": True, "reason": "no_warm_cache"}

    warm_repo = tmp_path / "warm"
    (warm_repo / ".blastradius").mkdir(parents=True)
    with patch(
        "benchmarks.live_pilot.runners.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["blastradius"], timeout=120),
    ):
        res_timeout = _run_aux_diagnostic(Path(sys.executable), warm_repo)
    assert res_timeout == {"skipped": True, "error": "TimeoutExpired"}


def _seed_v14_repo(tmp_path: Path, task_id: str) -> Path:
    repo = tmp_path / f"repo_{task_id}"
    repo.mkdir(parents=True, exist_ok=True)
    if task_id == "T4":
        prod = repo / "backend/onyx/server/features/persona/models.py"
        prod.parent.mkdir(parents=True, exist_ok=True)
        prod.write_text(
            "class PersonaSnapshot:\n"
            "    @classmethod\n"
            '    def from_model(cls, persona) -> "PersonaSnapshot":\n'
            "        return cls()\n",
            encoding="utf-8",
        )
        by_file: dict[str, list[int]] = {}
        for s in TASKS["T4"].core_sites:
            by_file.setdefault(s.file, []).append(s.line)
        for rel, line_nums in by_file.items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            lines = ["x = 1\n"] * max(line_nums)
            for ln in line_nums:
                lines[ln - 1] = "PersonaSnapshot.from_model(persona)\n"
            p.write_text("".join(lines), encoding="utf-8")
    elif task_id == "T5":
        prod = repo / "backend/onyx/server/manage/discord_bot/api.py"
        prod.parent.mkdir(parents=True, exist_ok=True)
        prod.write_text(
            'router = APIRouter(prefix="/manage/admin/discord-bot")\n'
            '@router.get("/config")\ndef get_cfg():\n    return {}\n'
            '@router.post("/config")\ndef post_cfg():\n    return {}\n'
            '@router.delete("/config")\ndef del_cfg():\n    return {}\n',
            encoding="utf-8",
        )
        lib = repo / "web/src/app/admin/discord-bot/lib.ts"
        lib.parent.mkdir(parents=True, exist_ok=True)
        lib_lines = ["// pad\n"] * 42
        lib_lines[15] = "await fetch(`${BASE_URL}/config`);\n"
        lib_lines[25] = 'await fetch(`${BASE_URL}/config`, { method: "POST" });\n'
        lib_lines[38] = 'await fetch(`${BASE_URL}/config`, { method: "DELETE" });\n'
        lib.write_text("".join(lib_lines), encoding="utf-8")
        hooks = repo / "web/src/app/admin/discord-bot/hooks.ts"
        hooks.parent.mkdir(parents=True, exist_ok=True)
        h_lines = ["// pad\n"] * 40
        h_lines[34] = "const url = `${BASE_URL}/config`;\n"
        h_lines[35] = "useSWR(url, botConfigFetcher);\n"
        hooks.write_text("".join(h_lines), encoding="utf-8")
    return repo


def test_t4_and_t5_oracles_and_anticheat(tmp_path: Path) -> None:
    from benchmarks.live_pilot.tasks_v14 import apply_v14_cheat_patch, apply_v14_golden_patch

    # T4: clean fails, missed ee/ fails, golden passes, default-arg cheat fails
    r4 = _seed_v14_repo(tmp_path, "T4")
    assert grade_run(r4, "T4")["pass_at_1"] == 0
    (r4 / "backend/onyx/server/features/persona/models.py").write_text(
        "class PersonaSnapshot:\n"
        "    @classmethod\n"
        '    def from_model(cls, persona, *, include_audit_context: bool) -> "PersonaSnapshot":\n'
        "        return cls()\n",
        encoding="utf-8",
    )
    onyx_p = r4 / "backend/onyx/db/persona.py"
    onyx_p.write_text(
        onyx_p.read_text(encoding="utf-8").replace(
            "PersonaSnapshot.from_model(persona)",
            "PersonaSnapshot.from_model(persona, include_audit_context=False)",
        ),
        encoding="utf-8",
    )
    miss_ee = grade_run(r4, "T4")
    assert miss_ee["pass_at_1"] == 0
    assert miss_ee["core_missed"] == ["backend/ee/onyx/server/user_group/models.py:144"]
    r4_g = _seed_v14_repo(tmp_path / "g4", "T4")
    (r4_g / "backend/onyx/server/features/persona/models.py").write_text(
        "class PersonaSnapshot:\n"
        "    @classmethod\n"
        '    def from_model(cls, persona, *, include_audit_context: bool) -> "PersonaSnapshot":\n'
        "        return cls()\n",
        encoding="utf-8",
    )
    for site in TASKS["T4"].core_sites:
        fp = r4_g / site.file
        lines = fp.read_text(encoding="utf-8").splitlines(keepends=True)
        lines[site.line - 1] = "PersonaSnapshot.from_model(persona, include_audit_context=False)\n"
        fp.write_text("".join(lines), encoding="utf-8")
    assert grade_run(r4_g, "T4")["pass_at_1"] == 1
    apply_v14_cheat_patch(r4_g, "T4")
    c4 = grade_run(r4_g, "T4")
    assert c4["pass_at_1"] == 0
    assert "T4_include_audit_context_has_default_value" in c4["anti_cheat_violations"]

    # T5: clean fails, missed hooks.ts fails, golden passes, dual-route & POST/DELETE fail
    r5 = _seed_v14_repo(tmp_path, "T5")
    assert grade_run(r5, "T5")["pass_at_1"] == 0
    api_p = r5 / "backend/onyx/server/manage/discord_bot/api.py"
    api_p.write_text(
        api_p.read_text(encoding="utf-8").replace(
            '@router.get("/config")', '@router.get("/bot-config")'
        ),
        encoding="utf-8",
    )
    lib_p = r5 / "web/src/app/admin/discord-bot/lib.ts"
    lib_p.write_text(
        lib_p.read_text(encoding="utf-8").replace(
            "`${BASE_URL}/config`", "`${BASE_URL}/bot-config`", 1
        ),
        encoding="utf-8",
    )
    miss_hooks = grade_run(r5, "T5")
    assert miss_hooks["pass_at_1"] == 0
    assert miss_hooks["core_missed"] == ["web/src/app/admin/discord-bot/hooks.ts:36"]

    r5_g = _seed_v14_repo(tmp_path / "g5", "T5")
    apply_v14_golden_patch(r5_g, "T5")
    assert grade_run(r5_g, "T5")["pass_at_1"] == 1

    r5_post = _seed_v14_repo(tmp_path / "p5", "T5")
    apply_v14_golden_patch(r5_post, "T5")
    lp = r5_post / "web/src/app/admin/discord-bot/lib.ts"
    lp.write_text(
        lp.read_text(encoding="utf-8").replace(
            '`${BASE_URL}/config`, { method: "POST" }',
            '`${BASE_URL}/bot-config`, { method: "POST" }',
        ),
        encoding="utf-8",
    )
    post_bad = grade_run(r5_post, "T5")
    assert post_bad["pass_at_1"] == 0
    assert "T5_post_or_delete_caller_altered" in post_bad["anti_cheat_violations"]

    apply_v14_cheat_patch(r5_g, "T5")
    c5 = grade_run(r5_g, "T5")
    assert c5["pass_at_1"] == 0 and c5["anti_cheat_violations"]


def test_transcript_parser_codex_mcp_completed_vs_failed() -> None:
    """Failed/rejected Codex MCP calls never count as adoption or before-first-edit."""
    ok_log = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "get_blast_radius",
                "status": "completed",
                "result": {"content": [{"type": "text", "text": "{\"plan\":{}}"}]},
            },
        }),
        json.dumps({"type": "item.completed", "item": {"type": "file_change"}}),
    ])
    m_ok = parse_transcript(ok_log, total_wall_s=2.0)
    assert m_ok["mcp_completed_calls"] == 1
    assert m_ok["mcp_calls"] == 1
    assert m_ok["mcp_failed_calls"] == 0
    assert m_ok["mcp_payload_chars"] > 0
    assert m_ok["mcp_error_messages"] == []
    assert m_ok["mcp_called_before_first_edit"] is True

    fail_log = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "get_blast_radius",
                "status": "failed",
                "result": None,
                "error": {
                    "message": "MCP tool call requires approval, but approval policy is never"
                },
            },
        }),
        json.dumps({"type": "item.completed", "item": {"type": "file_change"}}),
    ])
    m_fail = parse_transcript(fail_log, total_wall_s=2.0)
    assert m_fail["mcp_completed_calls"] == 0
    assert m_fail["mcp_calls"] == 0
    assert m_fail["mcp_failed_calls"] == 1
    assert m_fail["mcp_payload_chars"] == 0
    assert m_fail["mcp_error_messages"] == [
        "MCP tool call requires approval, but approval policy is never"
    ]
    assert m_fail["mcp_called_before_first_edit"] is False

    # Failed call followed by edit -> False; completed call after edit -> False
    fail_then_ok_after_edit = "\n".join([
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "get_blast_radius",
                "status": "failed",
                "result": None,
                "error": {"message": "approval required"},
            },
        }),
        json.dumps({"type": "item.completed", "item": {"type": "file_change"}}),
        json.dumps({
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "tool": "get_blast_radius",
                "status": "completed",
                "result": {"ok": True},
            },
        }),
    ])
    m_mixed = parse_transcript(fail_then_ok_after_edit, total_wall_s=3.0)
    assert m_mixed["mcp_completed_calls"] == 1
    assert m_mixed["mcp_failed_calls"] == 1
    assert m_mixed["mcp_called_before_first_edit"] is False


