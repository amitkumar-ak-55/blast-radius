"""Time-decayed code-only Git co-change coupling miner and cache."""

from __future__ import annotations

import json
import math
import posixpath
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from blastradius.cache import _atomic_write_text, _ensure_cache_dir

_COCHANGE_VERSION = 1
_COCHANGE_CACHE_FILE = "git_cochange.json"
_CODE_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx"})
_IGNORED_PREFIXES = (
    ".git/",
    ".hg/",
    ".svn/",
    ".venv/",
    "venv/",
    "env/",
    "node_modules/",
    "__pycache__/",
    ".mypy_cache/",
    ".pytest_cache/",
    ".ruff_cache/",
    ".blastradius/",
    "dist/",
    "build/",
)
_HALF_LIFE_DAYS = 90.0
_MAX_COMMITS = 300
_MAX_FILES_PER_COMMIT = 25
_MIN_CO_OCCURRENCES = 3
_MIN_CONFIDENCE = 0.55


@dataclass(frozen=True)
class CoChangeSuggestion:
    """Advisory historical co-change link between two repository code files."""

    file: str
    confidence: float
    co_occurrences: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize suggestion with deterministic key order."""
        return {
            "co_occurrences": self.co_occurrences,
            "confidence": self.confidence,
            "file": self.file,
            "reason": self.reason,
        }


def _is_code_file(posix_path: str) -> bool:
    """Return True if posix_path points to a non-ignored source code file."""
    if not posix_path or posix_path.startswith("../"):
        return False
    for prefix in _IGNORED_PREFIXES:
        if posix_path.startswith(prefix) or f"/{prefix}" in posix_path:
            return False
    return Path(posix_path).suffix.lower() in _CODE_EXTENSIONS


def _normalize_numstat_path(raw_path: str) -> str:
    """Normalize a git --numstat file path, collapsing {old => new} renames."""
    text = raw_path.strip().strip('"').replace("\\", "/")
    if " => " in text:
        if "{" in text and "}" in text:
            text = re.sub(r"\{[^{}]*? => ([^{}]*?)\}", r"\1", text)
        else:
            text = text.split(" => ", 1)[1]
    norm = posixpath.normpath(text)
    while norm.startswith("./"):
        norm = norm[2:]
    return norm if norm != "." else ""


def _run_git(repo_root: Path, args: list[str], *, timeout: float = 30.0) -> str | None:
    """Run a read-only git subcommand cleanly without shell or throwing on failure."""
    if shutil.which("git") is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=str(repo_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(
            f"[blastradius] warning: git {args[0] if args else ''} timed out after "
            f"{timeout:.0f}s; co-change hints omitted",
            file=sys.stderr,
        )
        return None
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _resolve_head_sha(repo_root: Path) -> str | None:
    """Return HEAD SHA if repo_root is inside a git repository with commits."""
    if not _inside_git_worktree(repo_root):
        return None
    out = _run_git(repo_root, ["rev-parse", "HEAD"], timeout=3.0)
    if out is None:
        return None
    sha = out.strip()
    return sha or None


def _inside_git_worktree(repo_root: Path) -> bool:
    """Return True when repo_root belongs to a valid git working tree."""
    if (repo_root / ".git").exists():
        return True
    out = _run_git(repo_root, ["rev-parse", "--is-inside-work-tree"], timeout=3.0)
    return out is not None and out.strip().lower() == "true"


def parse_git_numstat_log(log_text: str) -> list[tuple[int, set[str]]]:
    """Parse ``git log --numstat --format=COMMIT:%ct`` into filtered commit records.

    Drops bulk/reformat commits touching more than ``_MAX_FILES_PER_COMMIT`` total files
    and retains only source-code paths (``.py/.ts/.tsx/.js/.jsx``).
    """
    raw_commits: list[tuple[int, set[str], set[str]]] = []
    current_ts: int | None = None
    all_files: set[str] = set()
    code_files: set[str] = set()

    def _flush() -> None:
        if current_ts is None:
            return
        if len(all_files) <= _MAX_FILES_PER_COMMIT and len(code_files) >= 1:
            raw_commits.append((current_ts, set(all_files), set(code_files)))

    for line in log_text.splitlines():
        if line.startswith("COMMIT:"):
            _flush()
            ts_str = line[len("COMMIT:") :].strip()
            try:
                current_ts = int(ts_str)
            except ValueError:
                current_ts = None
            all_files = set()
            code_files = set()
            continue
        if current_ts is None or not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        norm_path = _normalize_numstat_path(parts[-1])
        if not norm_path or norm_path.startswith("../"):
            continue
        all_files.add(norm_path)
        if _is_code_file(norm_path):
            code_files.add(norm_path)

    _flush()
    return [(ts, cfiles) for ts, _, cfiles in raw_commits]


def build_cochange_index(commits: list[tuple[int, set[str]]]) -> dict[str, list[dict[str, Any]]]:
    """Compute time-decayed directional co-change pairs P(B|A) from commit records.

    Decay age is measured relative to the latest commit timestamp in ``commits`` rather
    than wall-clock time so results are deterministic for a fixed repository state.
    """
    if not commits:
        return {}
    ref_ts = max(ts for ts, _ in commits)
    file_weight: dict[str, float] = defaultdict(float)
    pair_weight: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    pair_count: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for commit_ts, code_files in commits:
        age_days = max(0.0, (ref_ts - commit_ts) / 86400.0)
        weight = math.exp(-age_days / _HALF_LIFE_DAYS)
        sorted_files = sorted(code_files)
        for src in sorted_files:
            file_weight[src] += weight
        if len(sorted_files) < 2:
            continue
        for src in sorted_files:
            for dst in sorted_files:
                if dst != src:
                    pair_weight[src][dst] += weight
                    pair_count[src][dst] += 1

    index: dict[str, list[dict[str, Any]]] = {}
    for src in sorted(pair_weight):
        total_w = file_weight.get(src, 0.0)
        if total_w <= 0.0:
            continue
        entries: list[dict[str, Any]] = []
        for dst, co_w in pair_weight[src].items():
            cnt = pair_count[src][dst]
            if cnt < _MIN_CO_OCCURRENCES:
                continue
            conf = co_w / total_w
            if conf < _MIN_CONFIDENCE:
                continue
            rounded_conf = round(min(1.0, conf), 4)
            pct = round(rounded_conf * 100)
            entries.append(
                CoChangeSuggestion(
                    file=dst,
                    confidence=rounded_conf,
                    co_occurrences=cnt,
                    reason=(
                        f"Historically co-changed with {src} in {cnt} commits "
                        f"({pct}% time-decayed confidence)"
                    ),
                ).to_dict()
            )
        if entries:
            entries.sort(key=lambda e: (-e["confidence"], -e["co_occurrences"], e["file"]))
            index[src] = entries
    return index


def _load_cached_cochange(
    cache_path: Path, head_sha: str
) -> dict[str, list[dict[str, Any]]] | None:
    """Return cached co-change index when HEAD SHA matches, else None."""
    if not cache_path.is_file():
        return None
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("_version") != _COCHANGE_VERSION or raw.get("head_sha") != head_sha:
        return None
    files = raw.get("files")
    if isinstance(files, dict):
        return {str(k): list(v) for k, v in files.items() if isinstance(v, list)}
    return None


def load_or_build_cochange_index(repo_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Load cached Git co-change coupling keyed by HEAD SHA or rebuild from git log."""
    head_sha = _resolve_head_sha(repo_root)
    if head_sha is None:
        return {}
    cache_path = repo_root / ".blastradius" / _COCHANGE_CACHE_FILE
    cached = _load_cached_cochange(cache_path, head_sha)
    if cached is not None:
        return cached

    log_text = _run_git(
        repo_root,
        [
            "log",
            f"-n{_MAX_COMMITS}",
            "--no-merges",
            "--relative",
            "--numstat",
            "--format=COMMIT:%ct",
        ],
        timeout=5.0,
    )
    if log_text is None:
        return {}
    commits = parse_git_numstat_log(log_text)
    index = build_cochange_index(commits)

    payload = {
        "_version": _COCHANGE_VERSION,
        "files": index,
        "head_sha": head_sha,
    }
    try:
        cache_dir = _ensure_cache_dir(repo_root)
        _atomic_write_text(
            cache_dir / _COCHANGE_CACHE_FILE,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
        )
    except OSError as exc:
        print(f"[blastradius] warning: cannot write git_cochange cache: {exc}", file=sys.stderr)
    return index


def get_cochange_suggestions(
    repo_root: Path,
    target_file: str,
    *,
    exclude_files: set[str] | None = None,
    cap: int = 10,
) -> list[dict[str, Any]]:
    """Return deterministic advisory co-change siblings for target_file."""
    index = load_or_build_cochange_index(repo_root)
    candidates = index.get(target_file, [])
    if not candidates:
        return []
    excluded = {target_file}
    if exclude_files:
        excluded.update(exclude_files)

    results: list[dict[str, Any]] = []
    for entry in candidates:
        cand_file = str(entry.get("file", ""))
        if not cand_file or cand_file in excluded:
            continue
        cand_path = (repo_root / cand_file).resolve()
        try:
            cand_path.relative_to(repo_root.resolve())
        except ValueError:
            continue
        if not cand_path.is_file():
            continue
        results.append(
            {
                "co_occurrences": int(entry.get("co_occurrences", 0)),
                "confidence": float(entry.get("confidence", 0.0)),
                "file": cand_file,
                "reason": str(entry.get("reason", "")),
            }
        )
        if len(results) >= max(0, cap):
            break
    return results
