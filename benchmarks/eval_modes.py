"""Additional credible evaluation modes for BlastRadius benchmarks."""

from __future__ import annotations

import ast
import io
import json
import math
import re
import shutil
import statistics
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

from blastradius.git_cochange import parse_git_numstat_log
from blastradius.graph import is_test_file
from blastradius.indexer import (
    FileFacts,
    iter_source_files,
    language_for_file,
    parse_python_source,
    posix_rel,
)
from blastradius.server import (
    _graph_cache,
    ensure_graph_state,
    mcp,
    run_get_blast_radius,
    run_get_symbol_context,
)
from blastradius.ts_parser import parse_ts_source
from blastradius.verify_checks import _classify_ast_diff

_BASELINE_V05_SCHEMA = {"chars": 5040, "est_tokens": 1327, "tools": 9}
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"max": 0.0, "mean": 0.0, "median": 0.0, "min": 0.0}
    ordered = sorted(values)
    return {
        "max": round(float(ordered[-1]), 4),
        "mean": round(float(statistics.mean(ordered)), 4),
        "median": round(float(statistics.median(ordered)), 4),
        "min": round(float(ordered[0]), 4),
    }


def _f1_score(precision: float, recall: float) -> float:
    return (2.0 * precision * recall) / (precision + recall) if precision + recall > 0 else 0.0


def _score_git_replay_prediction(
    pred_affected: set[str],
    pred_tests: set[str],
    gt_code: set[str],
    gt_tests: set[str],
) -> dict[str, float]:
    """Score one git-replay predictor on code callers and test_recall consistently."""
    if gt_code:
        pred_target = {f for f in pred_affected if not is_test_file(f)}
        expected = gt_code
    else:
        pred_target = pred_affected | pred_tests
        expected = gt_tests
    prec, rec, f1 = _eval_sets(pred_target, expected)
    _, test_rec, _ = _eval_sets(pred_tests, gt_tests)
    return {"f1": f1, "precision": prec, "recall": rec, "test_recall": test_rec}


def measure_mcp_schema_overhead() -> dict[str, Any]:
    """Measure live consolidated MCP tool schema chars/bytes and token estimate."""
    tool_manager = getattr(mcp, "_tool_manager", None)
    tools = list(tool_manager.list_tools()) if tool_manager is not None else []
    payload = json.dumps(
        [
            {"description": t.description, "inputSchema": t.parameters, "name": t.name}
            for t in sorted(tools, key=lambda x: x.name)
        ],
        sort_keys=True,
    )
    chars = len(payload)
    est_tokens = math.ceil(chars / 3.8)
    pct_reduction = round((1.0 - (est_tokens / _BASELINE_V05_SCHEMA["est_tokens"])) * 100.0, 2)
    return {
        "baseline_v05": dict(_BASELINE_V05_SCHEMA),
        "bytes": len(payload.encode("utf-8")),
        "chars": chars,
        "current_tools": sorted(t.name for t in tools),
        "delta_tokens_vs_v05": est_tokens - _BASELINE_V05_SCHEMA["est_tokens"],
        "est_tokens": est_tokens,
        "pct_reduction_vs_v05": pct_reduction,
        "token_formula": "ceil(chars / 3.8)",
        "tool_count": len(tools),
    }


def _lexical_grep_baseline(
    repo_root: Path, bare_symbol: str, target_file: str
) -> tuple[set[str], set[str]]:
    if not bare_symbol:
        return set(), set()
    pattern = re.compile(rf"\b{re.escape(bare_symbol)}\b")
    caller_hits: set[str] = set()
    test_hits: set[str] = set()
    for abs_path in iter_source_files(repo_root):
        rel_str = posix_rel(abs_path, repo_root)
        if rel_str == target_file:
            continue
        try:
            text = abs_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            continue
        if pattern.search(text):
            (test_hits if is_test_file(rel_str) else caller_hits).add(rel_str)
    return caller_hits, test_hits


def _eval_sets(pred: set[str], expected: set[str]) -> tuple[float, float, float]:
    prec = len(pred & expected) / len(pred) if pred else (1.0 if not expected else 0.0)
    rec = len(pred & expected) / len(expected) if expected else 1.0
    return round(prec, 4), round(rec, 4), round(_f1_score(prec, rec), 4)


def run_fullstack_benchmark(
    tasks: list[dict[str, Any]], repo_root: Path, runs: int = 3
) -> dict[str, Any]:
    """Benchmark BlastRadius v1.0.0 vs lexical baseline on the full-stack RBAC monorepo."""
    cache_dir = repo_root / ".blastradius"
    task_rows: list[dict[str, Any]] = []

    for task in tasks:
        cold_ms: list[float] = []
        warm_ms: list[float] = []
        last_blast: dict[str, Any] = {}
        last_ctx: dict[str, Any] = {}
        ct = str(task.get("change_type", "signature"))

        for _ in range(runs):
            _graph_cache.clear()
            if cache_dir.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
            t0 = time.perf_counter()
            last_blast = run_get_blast_radius(
                task["filepath"], task["modified_lines"], repo_path=str(repo_root), change_type=ct
            )
            last_ctx = run_get_symbol_context(task["symbol"], repo_path=str(repo_root))
            cold_ms.append((time.perf_counter() - t0) * 1000.0)

            t1 = time.perf_counter()
            run_get_blast_radius(
                task["filepath"], task["modified_lines"], repo_path=str(repo_root), change_type=ct
            )
            run_get_symbol_context(task["symbol"], repo_path=str(repo_root))
            warm_ms.append((time.perf_counter() - t1) * 1000.0)

        bare_sym = str(task["symbol"]).rsplit(".", 1)[-1]
        expected_callers = set(task["expected_caller_files"])
        expected_tests = set(task["expected_test_files"])

        pred_all = (
            {a["file"] for a in last_blast.get("affected", []) if not is_test_file(a["file"])}
            | {c["file"] for c in last_ctx.get("callers", []) if not is_test_file(c["file"])}
        )
        pred_conf = {
            a["file"]
            for a in last_blast.get("affected", [])
            if not is_test_file(a["file"]) and a.get("confidence") in ("direct", "via-import")
        } | {
            c["file"]
            for c in last_ctx.get("callers", [])
            if not is_test_file(c["file"]) and c.get("confidence") in ("direct", "via-import")
        }
        if task["filepath"] not in expected_callers:
            pred_all.discard(task["filepath"])
            pred_conf.discard(task["filepath"])

        pred_tests = {t["file"] for t in last_blast.get("test_files", [])}
        lex_callers, lex_tests = _lexical_grep_baseline(repo_root, bare_sym, task["filepath"])

        v1_p, v1_r, v1_f1 = _eval_sets(pred_all, expected_callers)
        conf_p, conf_r, conf_f1 = _eval_sets(pred_conf, expected_callers)
        _, v1_tr, _ = _eval_sets(pred_tests, expected_tests)
        lex_p, lex_r, lex_f1 = _eval_sets(lex_callers, expected_callers)
        _, lex_tr, _ = _eval_sets(lex_tests, expected_tests)

        task_rows.append({
            "change_type": ct,
            "cold_ms": _stats(cold_ms),
            "confirmed_only": {"f1": conf_f1, "precision": conf_p, "recall": conf_r},
            "contracts_detected": len(last_blast.get("contracts", [])),
            "has_edit_scope": "edit_scope" in last_blast,
            "id": task["id"],
            "lexical_baseline": {
                "f1": lex_f1,
                "precision": lex_p,
                "recall": lex_r,
                "test_recall": lex_tr,
            },
            "v1_graph": {
                "f1": v1_f1,
                "missed_callers": sorted(expected_callers - pred_all),
                "precision": v1_p,
                "recall": v1_r,
                "test_recall": v1_tr,
            },
            "warm_ms": _stats(warm_ms),
        })

    if cache_dir.exists():
        shutil.rmtree(cache_dir, ignore_errors=True)
    _graph_cache.clear()

    return {
        "fixture": "tests/fixtures/fullstack_rbac_repo",
        "mode": "static_fullstack",
        "runs_per_task": runs,
        "schema_overhead": measure_mcp_schema_overhead(),
        "summary": {
            "cold_query_ms": _stats([r["cold_ms"]["median"] for r in task_rows]),
            "confirmed_f1": _stats([r["confirmed_only"]["f1"] for r in task_rows]),
            "confirmed_precision": _stats([r["confirmed_only"]["precision"] for r in task_rows]),
            "lexical_baseline_f1": _stats([r["lexical_baseline"]["f1"] for r in task_rows]),
            "lexical_baseline_precision": _stats(
                [r["lexical_baseline"]["precision"] for r in task_rows]
            ),
            "lexical_baseline_recall": _stats(
                [r["lexical_baseline"]["recall"] for r in task_rows]
            ),
            "v1_f1": _stats([r["v1_graph"]["f1"] for r in task_rows]),
            "v1_precision": _stats([r["v1_graph"]["precision"] for r in task_rows]),
            "v1_recall": _stats([r["v1_graph"]["recall"] for r in task_rows]),
            "v1_test_recall": _stats([r["v1_graph"]["test_recall"] for r in task_rows]),
            "warm_query_ms": _stats([r["warm_ms"]["median"] for r in task_rows]),
        },
        "task_count": len(task_rows),
        "tasks": task_rows,
    }


def _git_bytes(repo_root: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=str(repo_root), capture_output=True, check=False)


def _extract_git_snapshot(repo_root: Path, rev: str, dest_dir: Path) -> bool:
    proc = _git_bytes(repo_root, ["archive", "--format=tar", rev])
    if proc.returncode != 0 or not proc.stdout:
        return False
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:*") as tf:
        tf.extractall(dest_dir)
    return True


def _changed_defs(file_path: Path, old_lines: list[int]) -> list[tuple[int, str]]:
    if not file_path.is_file() or file_path.suffix != ".py":
        return []
    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []
    spans: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            spans.append((node.lineno, end_ln, node.name))
    spans.sort(key=lambda s: (s[1] - s[0], s[0]))
    found: list[tuple[int, str]] = []
    seen_ln: set[int] = set()
    for ln in old_lines:
        for start, end, name in spans:
            if start <= ln <= end and start not in seen_ln:
                seen_ln.add(start)
                found.append((start, name))
                break
    return found


def _parse_deleted_hunk_lines(diff_text: str) -> list[int]:
    lines: list[int] = []
    for raw in diff_text.splitlines():
        m = _HUNK_HEADER_RE.match(raw)
        if m:
            start, cnt = int(m.group(1)), int(m.group(2) or "1")
            lines.append(max(1, start + min(1, cnt)))
    return lines


def _ast_query_for(actual_change: str) -> tuple[str, str]:
    """Map an AST schema classification to (change_type, mutation_kind).

    Additive schema classifications get the narrow additive-compatible query
    (which triggers additive-schema pruning); everything else keeps the full
    breaking traversal so recall is never reduced.
    """
    if actual_change in ("dataclass_schema_additive", "pydantic_schema_additive"):
        return "schema_or_dto", "additive_compatible"
    return "signature", "breaking_change"


def _parse_source_text(rel_file: str, source: str) -> FileFacts | None:
    """Parse in-memory source text into FileFacts, mirroring language dispatch."""
    try:
        lines = source.splitlines()
        if language_for_file(rel_file) == "typescript":
            return parse_ts_source(rel_file, source, lines)
        return parse_python_source(rel_file, source, lines)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None


def _pick_highest_fanin_target(
    snap_dir: Path, parent_sha: str, sha: str, non_test: list[str], repo_root: Path
) -> tuple[str, int, str] | None:
    """Among modified code files in commit, pick the symbol with highest parent caller count."""
    graph, _, _ = ensure_graph_state(snap_dir)
    candidates: list[tuple[int, str, int, str]] = []
    for cand in non_test:
        diff_proc = subprocess.run(
            ["git", "diff", "--unified=0", parent_sha, sha, "--", cand],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        old_lines = _parse_deleted_hunk_lines(diff_proc.stdout)
        for line_no, sym_name in _changed_defs(snap_dir / cand, old_lines):
            matches = [d.name for d in graph.find_definitions(sym_name) if d.file == cand]
            fan_in = sum(len(graph.get_callers(qn)) for qn in matches)
            candidates.append((fan_in, cand, line_no, sym_name))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1], item[2]))
    _fan, best_file, best_line, best_sym = candidates[0]
    return best_file, best_line, best_sym


def _load_pinned_git_replay_commits(repo_root: Path) -> list[str] | None:
    """Return fixed commit SHAs from ``benchmarks/tasks/git_replay_commits.json`` if present."""
    manifest = repo_root / "benchmarks" / "tasks" / "git_replay_commits.json"
    if not manifest.is_file():
        return None
    data = json.loads(manifest.read_text(encoding="utf-8"))
    raw = data.get("commits")
    if not isinstance(raw, list):
        return None
    return [str(sha).strip() for sha in raw if str(sha).strip()]


def run_git_replay_benchmark(
    repo_root: Path,
    runs: int = 1,
    max_commits: int = 15,
    pinned_commits: list[str] | None = None,
) -> dict[str, Any]:
    """Replay pinned (or recent) code-only commits from ``repo_root`` via ``git archive``."""
    target_shas = (
        pinned_commits
        if pinned_commits is not None
        else _load_pinned_git_replay_commits(repo_root)
    )
    if target_shas is not None:
        log_chunks: list[str] = []
        for sha in target_shas:
            one_proc = subprocess.run(
                [
                    "git", "-c", "core.quotepath=false", "log", "-n", "1",
                    "--numstat", "--format=COMMIT:%ct:%H", sha,
                ],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if one_proc.returncode == 0 and one_proc.stdout:
                log_chunks.append(one_proc.stdout)
        log_stdout = "\n".join(log_chunks)
    else:
        log_proc = subprocess.run(
            [
                "git", "-c", "core.quotepath=false", "log", "-n", "60",
                "--no-merges", "--numstat", "--format=COMMIT:%ct:%H",
            ],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if log_proc.returncode != 0:
            raise RuntimeError(f"git log failed in {repo_root}: {log_proc.stderr}")
        log_stdout = log_proc.stdout

    commits_raw: list[tuple[str, set[str]]] = []
    block: list[str] = []
    cur_sha: str | None = None
    for line in log_stdout.splitlines():
        if line.startswith("COMMIT:"):
            if cur_sha and block and (p := parse_git_numstat_log("\n".join(block))):
                commits_raw.append((cur_sha, p[0][1]))
            parts = line.split(":", 2)
            cur_sha, block = parts[2].strip(), [f"COMMIT:{parts[1]}"]
        elif cur_sha:
            block.append(line)
    if cur_sha and block and (p := parse_git_numstat_log("\n".join(block))):
        commits_raw.append((cur_sha, p[0][1]))

    evaluated: list[dict[str, Any]] = []
    skipped = {"no_parent_or_target": 0, "too_few_code_files": 0, "too_many_code_files": 0}

    for sha, code_files in commits_raw:
        if len(evaluated) >= max_commits:
            break
        if len(code_files) > 15:
            skipped["too_many_code_files"] += 1
            continue
        non_test = sorted(f for f in code_files if not is_test_file(f))
        has_tests = any(is_test_file(f) for f in code_files)
        if len(non_test) < 2 and not (len(non_test) == 1 and has_tests):
            skipped["too_few_code_files"] += 1
            continue

        parent_proc = _git_bytes(repo_root, ["rev-parse", f"{sha}^"])
        if parent_proc.returncode != 0:
            skipped["no_parent_or_target"] += 1
            continue
        parent_sha = parent_proc.stdout.decode("utf-8").strip()

        with tempfile.TemporaryDirectory() as tmp:
            snap_dir = Path(tmp)
            if not _extract_git_snapshot(repo_root, parent_sha, snap_dir):
                skipped["no_parent_or_target"] += 1
                continue

            _graph_cache.clear()
            pick = _pick_highest_fanin_target(snap_dir, parent_sha, sha, non_test, repo_root)
            if pick is None:
                skipped["no_parent_or_target"] += 1
                continue
            target_file, target_line, sym_name = pick
            gt_all = {f for f in code_files if f != target_file and (snap_dir / f).is_file()}
            gt_code = {f for f in gt_all if not is_test_file(f)}
            gt_tests = {f for f in gt_all if is_test_file(f)}
            if not gt_all:
                skipped["too_few_code_files"] += 1
                continue

            blast: dict[str, Any] = {}
            for _ in range(max(1, runs)):
                blast = run_get_blast_radius(
                    target_file, target_line, repo_path=str(snap_dir), change_type="signature"
                )
            if blast.get("error"):
                skipped["no_parent_or_target"] += 1
                continue

            pred_affected = {
                a["file"] for a in blast.get("affected", []) if a["file"] != target_file
            }
            pred_tests = {t["file"] for t in blast.get("test_files", [])}
            lex_callers, lex_tests = _lexical_grep_baseline(snap_dir, sym_name, target_file)

            v1_metrics = _score_git_replay_prediction(pred_affected, pred_tests, gt_code, gt_tests)
            lex_metrics = _score_git_replay_prediction(lex_callers, lex_tests, gt_code, gt_tests)

            ast_routed: dict[str, Any] | None = None
            try:
                pre_path = snap_dir / target_file
                if pre_path.is_file():
                    pre_text = pre_path.read_text(encoding="utf-8-sig")
                    post_proc = subprocess.run(
                        ["git", "-C", str(repo_root), "show", f"{sha}:{target_file}"],
                        capture_output=True,
                        check=False,
                        timeout=20,
                    )
                    if post_proc.returncode == 0 and post_proc.stdout:
                        post_text = post_proc.stdout.decode("utf-8-sig")
                        pre_facts = _parse_source_text(target_file, pre_text)
                        post_facts = _parse_source_text(target_file, post_text)
                        if pre_facts is not None and post_facts is not None:
                            actual = _classify_ast_diff(
                                pre_facts, post_facts, target_lines=[target_line]
                            )
                            ast_ct, ast_mk = _ast_query_for(actual)
                            blast_ast = run_get_blast_radius(
                                target_file,
                                target_line,
                                repo_path=str(snap_dir),
                                change_type=ast_ct,
                                mutation_kind=ast_mk,
                            )
                            ast_affected = {
                                a["file"] for a in blast_ast.get("affected", [])
                                if a["file"] != target_file
                            }
                            ast_tests = {t["file"] for t in blast_ast.get("test_files", [])}
                            ast_metrics = _score_git_replay_prediction(
                                ast_affected, ast_tests, gt_code, gt_tests
                            )
                            ast_routed = {
                                "change_type": ast_ct,
                                "mutation_kind": ast_mk,
                                "actual_change": actual,
                                **ast_metrics,
                            }
            except (OSError, subprocess.SubprocessError):
                ast_routed = None

            evaluated.append({
                "commit": sha[:10],
                "expected_impacted": sorted(gt_all),
                "expected_tests": sorted(gt_tests),
                "lexical_baseline": lex_metrics,
                "symbol": sym_name,
                "target_file": target_file,
                "v1_graph": v1_metrics,
                "ast_routed": ast_routed,
            })
            _graph_cache.clear()

    return {
        "commit_count": len(evaluated),
        "commits": evaluated,
        "mode": "git_replay",
        "repo": repo_root.name,
        "runs_per_commit": runs,
        "skipped": skipped,
        "summary": {
            "lexical_baseline_f1": _stats([c["lexical_baseline"]["f1"] for c in evaluated]),
            "lexical_baseline_precision": _stats(
                [c["lexical_baseline"]["precision"] for c in evaluated]
            ),
            "lexical_baseline_recall": _stats(
                [c["lexical_baseline"]["recall"] for c in evaluated]
            ),
            "lexical_baseline_test_recall": _stats(
                [c["lexical_baseline"]["test_recall"] for c in evaluated]
            ),
            "v1_f1": _stats([c["v1_graph"]["f1"] for c in evaluated]),
            "v1_precision": _stats([c["v1_graph"]["precision"] for c in evaluated]),
            "v1_recall": _stats([c["v1_graph"]["recall"] for c in evaluated]),
            "v1_test_recall": _stats([c["v1_graph"]["test_recall"] for c in evaluated]),
            "ast_routed_f1": _stats(
                [c["ast_routed"]["f1"] for c in evaluated if c.get("ast_routed")]
            ),
            "ast_routed_precision": _stats(
                [c["ast_routed"]["precision"] for c in evaluated if c.get("ast_routed")]
            ),
            "ast_routed_recall": _stats(
                [c["ast_routed"]["recall"] for c in evaluated if c.get("ast_routed")]
            ),
            "ast_routed_test_recall": _stats(
                [c["ast_routed"]["test_recall"] for c in evaluated if c.get("ast_routed")]
            ),
            "ast_routed_count": sum(1 for c in evaluated if c.get("ast_routed")),
        },
    }
