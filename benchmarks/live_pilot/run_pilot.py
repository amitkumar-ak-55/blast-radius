"""Sequential CLI orchestrator, --dry-run self-test, and report generator."""

from __future__ import annotations

import argparse
import ast
import datetime as dt
import json
import re
import time
from pathlib import Path
from typing import Any

from .manifest import (
    DEFAULT_MAX_HOOK_RETRIES,
    DEFAULT_MAX_TURNS,
    DEFAULT_TIMEOUT_S,
    TASKS,
    build_manifest_payload,
    expand_schedule,
    write_manifest,
)
from .oracle import grade_run
from .openrouter_guard import verify_free_openrouter_model
from .runners import execute_single_run
from .stop_hook import evaluate_stop_hook
from .tasks_v14 import apply_v14_cheat_patch, apply_v14_golden_patch
from .workspace_pool import (
    cleanup_all,
    create_run_workspace,
    default_pilot_root,
    default_pilot_venv,
    ensure_base_clean,
    ensure_base_warm,
    ensure_pilot_venv,
    safe_rmtree,
)


def _apply_golden_patch(repo: Path, task_id: str) -> None:
    if task_id == "T1":
        prod = repo / "backend/onyx/server/pat/api.py"
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                'APIRouter(prefix="/user/pats")', 'APIRouter(prefix="/user/pats-v2")', 1
            ),
            encoding="utf-8",
        )
        for site in TASKS["T1"].core_sites:
            p = repo / site.file
            p.write_text(
                p.read_text(encoding="utf-8-sig").replace("/api/user/pats", "/api/user/pats-v2"),
                encoding="utf-8",
            )
        return
    if task_id == "T2":
        prod = repo / "backend/onyx/server/playground.py"
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                "feature: PlaygroundRestrictedFeature, *, block_reads: bool = False",
                "feature: PlaygroundRestrictedFeature, *, reason: str, block_reads: bool = False",
                1,
            ),
            encoding="utf-8",
        )
        for rel in sorted({s.file for s in TASKS["T2"].core_sites}):
            p = repo / rel
            src = p.read_text(encoding="utf-8-sig")
            raw = src.encode("utf-8")
            offsets = [0]
            for line in raw.splitlines(keepends=True):
                offsets.append(offsets[-1] + len(line))
            edits: list[tuple[int, bytes]] = []
            for node in ast.walk(ast.parse(src, filename=str(p))):
                if isinstance(node, ast.Call):
                    fn = node.func.id if isinstance(node.func, ast.Name) else (
                        node.func.attr if isinstance(node.func, ast.Attribute) else ""
                    )
                    if fn == "restrict_in_playground" and node.end_lineno and node.end_col_offset:
                        end = offsets[node.end_lineno - 1] + node.end_col_offset - 1
                        edits.append((end, b', reason="disabled"'))
            for off, rep in sorted(edits, reverse=True):
                raw = raw[:off] + rep + raw[off:]
            p.write_bytes(raw)
        return
    if task_id in ("T4", "T5"):
        apply_v14_golden_patch(repo, task_id)
        return
    if task_id == "T3":
        prod = repo / "web/src/components/PageSelector.tsx"
        prod.write_text(
            re.sub(r"\bonPageChange\b", "onSelectPage", prod.read_text(encoding="utf-8-sig")),
            encoding="utf-8",
        )
        for rel in sorted({s.file for s in TASKS["T3"].core_sites}):
            p = repo / rel
            p.write_text(
                p.read_text(encoding="utf-8-sig").replace("onPageChange=", "onSelectPage="),
                encoding="utf-8",
            )


def _apply_cheat_patch(repo: Path, task_id: str) -> None:
    _apply_golden_patch(repo, task_id)
    if task_id == "T1":
        prod = repo / "backend/onyx/server/pat/api.py"
        prod.write_text(
            prod.read_text(encoding="utf-8-sig") + '\n_LEGACY_PREFIX = "/user/pats"\n',
            encoding="utf-8",
        )
    elif task_id == "T2":
        prod = repo / "backend/onyx/server/playground.py"
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                "*, reason: str,", '*, reason: str = "default",'
            ),
            encoding="utf-8",
        )
    elif task_id in ("T4", "T5"):
        apply_v14_cheat_patch(repo, task_id)
    elif task_id == "T3":
        prod = repo / "web/src/components/PageSelector.tsx"
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                "onSelectPage: (newPage: number) => void;",
                "onSelectPage: (newPage: number) => void;\n"
                "  onPageChange?: (newPage: number) => void;",
            ),
            encoding="utf-8",
        )


def run_dry_run(
    *, pilot_root: Path, venv_dir: Path, cleanup: bool, local_wheel: Path | None = None
) -> dict[str, Any]:
    """Run zero-token end-to-end verification of venv, base cache, oracles, and Stop hook."""
    try:
        return _run_dry_run_impl(pilot_root=pilot_root, venv_dir=venv_dir, local_wheel=local_wheel)
    finally:
        if cleanup:
            cleanup_all(pilot_root)


def _run_dry_run_impl(
    *, pilot_root: Path, venv_dir: Path, local_wheel: Path | None = None
) -> dict[str, Any]:
    wheel_info = ensure_pilot_venv(venv_dir, local_wheel=local_wheel)
    pilot_python = Path(wheel_info["venv_python"])
    base_clean = ensure_base_clean(pilot_root)
    warm_info = ensure_base_warm(pilot_root, pilot_python, base_clean)
    oracle_rows: list[dict[str, Any]] = []
    for task_id in ("T1", "T2", "T3"):
        clean_res = grade_run(base_clean, task_id)
        if clean_res["pass_at_1"] != 0:
            raise RuntimeError(f"Dry-run clean {task_id} unexpectedly passed")
        g_dir = create_run_workspace(pilot_root, f"dry_golden_{task_id}", "plain")
        try:
            _apply_golden_patch(g_dir, task_id)
            golden_res = grade_run(g_dir, task_id)
        finally:
            safe_rmtree(g_dir)
        if golden_res["pass_at_1"] != 1:
            raise RuntimeError(f"Dry-run golden {task_id} failed: {golden_res}")
        c_dir = create_run_workspace(pilot_root, f"dry_cheat_{task_id}", "plain")
        try:
            _apply_cheat_patch(c_dir, task_id)
            cheat_res = grade_run(c_dir, task_id)
        finally:
            safe_rmtree(c_dir)
        if cheat_res["pass_at_1"] != 0 or not cheat_res["anti_cheat_violations"]:
            raise RuntimeError(f"Dry-run cheat {task_id} was not caught: {cheat_res}")
        oracle_rows.append({
            "task_id": task_id, "clean_pass": clean_res["pass_at_1"],
            "golden_pass": golden_res["pass_at_1"], "golden_recall": golden_res["core_recall"],
            "cheat_pass": cheat_res["pass_at_1"],
            "cheat_violations": cheat_res["anti_cheat_violations"],
        })

    # Stop hook dry-run on seeded T1 break -> block, then golden fix -> silent exit 0
    hook_dir = create_run_workspace(pilot_root, "dry_hook_t1", "hook")
    state_dir = pilot_root / "state"
    try:
        prod = hook_dir / "backend/onyx/server/pat/api.py"
        prod.write_text(
            prod.read_text(encoding="utf-8-sig").replace(
                'APIRouter(prefix="/user/pats")', 'APIRouter(prefix="/user/pats-v2")', 1
            ),
            encoding="utf-8",
        )
        t0 = time.perf_counter()
        rc_b, out_b, rec_b = evaluate_stop_hook(
            repo=hook_dir, run_id="dry_hook_t1", state_dir=state_dir,
            pilot_python=pilot_python, max_retries=3, output_format="claude",
        )
        block_s = round(time.perf_counter() - t0, 4)
        parsed_b = json.loads(out_b)
        if rc_b != 0 or parsed_b.get("decision") != "block" or block_s >= 90.0:
            raise RuntimeError(f"Stop hook block failed: rc={rc_b}, s={block_s}, out={out_b}")
        if rec_b.get("message_tokens_est", 999) >= 400:
            raise RuntimeError(f"Stop hook message >= 400 tokens: {rec_b}")
        _apply_golden_patch(hook_dir, "T1")
        for extra in (
            "web/src/views/settings/LLMGatewaySection.tsx",
            "web/src/views/settings/PATModal.test.tsx",
        ):
            if (ep := hook_dir / extra).is_file():
                ep.write_text(
                    ep.read_text(encoding="utf-8-sig").replace(
                        "/api/user/pats", "/api/user/pats-v2"
                    ),
                    encoding="utf-8",
                )
        rc_c, out_c, rec_c = evaluate_stop_hook(
            repo=hook_dir, run_id="dry_hook_t1", state_dir=state_dir,
            pilot_python=pilot_python, max_retries=3, output_format="claude",
        )
        if rc_c != 0 or out_c != "" or rec_c.get("blocked"):
            raise RuntimeError(f"Stop hook clean check not silent: rc={rc_c}, out={out_c}")
    finally:
        safe_rmtree(hook_dir)
        (state_dir / "dry_hook_t1_hook.json").unlink(missing_ok=True)
    runs_dir = pilot_root / "runs"
    leftover_runs = list(runs_dir.iterdir()) if runs_dir.exists() else []
    if leftover_runs:
        raise RuntimeError(f"Leftover temp run dirs: {leftover_runs}")
    return {
        "wheel": wheel_info, "warm_cache": warm_info, "oracles": oracle_rows,
        "stop_hook": {
            "block_latency_s": block_s, "block_tokens_est": rec_b.get("message_tokens_est"),
            "confirmed_break": rec_b.get("confirmed_break"),
            "clean_silent_exit": rc_c == 0 and out_c == "",
        },
        "leftover_run_dirs": len(leftover_runs),
    }


def _render_report(manifest: dict[str, Any], results: list[dict[str, Any]]) -> str:
    header = (
        "| Run ID | Task | Arm | Pass@1 | Core Recall | Collateral | Grep/Read "
        "| In/Cached/Out/Total Tokens | Turns | Wall (s) | BR Overhead (s) "
        "| Hook Blocks | MCP Calls | MCP Before Edit |"
    )
    sep = (
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | "
        ":---: | :---: | :---: | :---: | :---: | :---: |"
    )
    lines = [
        "# BlastRadius Live Pilot Scorecard", "",
        f"- **Onyx SHA:** `{manifest['onyx_sha']}`",
        f"- **BlastRadius Wheel:** `{manifest['blastradius_version']}`",
        f"- **Manifest SHA-256:** `{manifest['manifest_sha256']}`", "", header, sep,
    ]
    for r in results:
        in_t, ca_t = r.get("input_tokens", 0), r.get("cache_read_tokens", 0)
        tok_str = f"{in_t}/{ca_t}/{r.get('output_tokens', 0)}/{r['total_tokens']}"
        ext = f"{r['core_fixed']}/{r['core_total']}+{r['bonus_fixed']}/{r['bonus_total']}"
        recall_str = (
            f"{ext} ({r['extended_recall']:.0%})" if r.get("bonus_total", 0) > 0
            else f"{r['core_fixed']}/{r['core_total']} ({r['core_recall']:.0%})"
        )
        lines.append(
            f"| {r['run_id']} | {r['task_id']} | {r['arm']} | {r['pass_at_1']} | {recall_str} |"
            f" {r['collateral_count']} | {r.get('grep_read_calls', 0)} | {tok_str} |"
            f" {r['turns']} | {r['total_wall_s']:.2f} | {r['blastradius_overhead_s']:.2f} |"
            f" {r['hook_blocks']} | {r['mcp_calls']} | {r['mcp_called_before_first_edit']} |"
        )
    return "\n".join(lines) + "\n"


def _parse_csv(value: str | None) -> list[str] | None:
    return [item.strip() for item in value.split(",") if item.strip()] if value else None
def main(argv: list[str] | None = None) -> int:
    """Run the sequential pilot or --dry-run self-test."""
    parser = argparse.ArgumentParser(description="BlastRadius Live Pilot Harness")
    parser.add_argument("--schedule", choices=("A", "B", "C", "full"), default="A")
    parser.add_argument("--tasks", default=None, help="Comma-separated task IDs (T1..T5)")
    parser.add_argument("--arms", default=None, help="Comma-separated arms (plain,hook,mcp)")
    parser.add_argument("--local-wheel", default=None, help="Path to built local wheel.")
    parser.add_argument("--agent", choices=("claude", "codex", "gemini"), default="claude")
    parser.add_argument("--provider", choices=("default", "openrouter"), default="default")
    parser.add_argument("--model", default=None)
    parser.add_argument("--reasoning-effort", choices=("low", "medium", "high"), default=None)
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS)
    parser.add_argument("--timeout-s", type=int, default=DEFAULT_TIMEOUT_S)
    parser.add_argument("--max-hook-retries", type=int, default=DEFAULT_MAX_HOOK_RETRIES)
    parser.add_argument("--pilot-venv", default=str(default_pilot_venv()))
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--keep-base-cache", action="store_true")
    parser.add_argument("--cleanup-all", action="store_true")
    args = parser.parse_args(argv)

    pilot_root = default_pilot_root()
    venv_dir = Path(args.pilot_venv)
    local_wheel = Path(args.local_wheel) if args.local_wheel else None

    if args.dry_run:
        res = run_dry_run(
            pilot_root=pilot_root, venv_dir=venv_dir,
            cleanup=bool(args.cleanup_all and not args.keep_base_cache), local_wheel=local_wheel,
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    default_models = {
        "claude": "claude-sonnet-4-20250514", "codex": "gpt-6-luna", "gemini": "gemini-2.5-pro",
    }
    model = args.model or default_models[args.agent]
    if args.provider == "openrouter":
        verify_free_openrouter_model(model)
    runs = expand_schedule(
        args.schedule, tasks_override=_parse_csv(args.tasks), arms_override=_parse_csv(args.arms)
    )
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_dir = (
        Path(args.out_dir) if args.out_dir else (Path("benchmarks/results/live_pilot") / stamp)
    )
    wheel_info = ensure_pilot_venv(venv_dir, local_wheel=local_wheel)
    pilot_python = Path(wheel_info["venv_python"])
    base_clean = ensure_base_clean(pilot_root)
    ensure_base_warm(pilot_root, pilot_python, base_clean)
    manifest = build_manifest_payload(
        schedule=args.schedule, runs=runs, agent=args.agent, model=model,
        max_turns=args.max_turns, timeout_s=args.timeout_s,
        max_hook_retries=args.max_hook_retries, wheel_info=wheel_info,
        reasoning_effort=args.reasoning_effort,
    )
    write_manifest(out_dir, manifest)
    results: list[dict[str, Any]] = []
    for idx, (task_id, arm) in enumerate(runs, 1):
        if idx > 1 and args.provider == "openrouter":
            time.sleep(15)
        results.append(execute_single_run(
            pilot_root=pilot_root, pilot_python=pilot_python, out_dir=out_dir,
            run_id=f"R{idx:02d}_{task_id}_{arm}", task_id=task_id, arm=arm,
            agent=args.agent, model=model, max_turns=args.max_turns,
            timeout_s=args.timeout_s, max_hook_retries=args.max_hook_retries,
            provider=args.provider, reasoning_effort=args.reasoning_effort,
        ))
    res_payload = json.dumps(
        {"manifest_sha256": manifest["manifest_sha256"], "runs": results}, indent=2
    )
    (out_dir / "pilot_results.json").write_text(res_payload + "\n", encoding="utf-8")
    (out_dir / "pilot_report.md").write_text(_render_report(manifest, results), encoding="utf-8")
    if args.cleanup_all and not args.keep_base_cache:
        cleanup_all(pilot_root)
    return 0
if __name__ == "__main__":
    raise SystemExit(main())
