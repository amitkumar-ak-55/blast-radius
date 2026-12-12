"""TypeScript solution-config leaf membership and project scoping.

Purely static (no compiler execution required) traversal of ``tsconfig*.json`` /
``jsconfig.json`` solution configs.  Follows ``references`` (with cycle guard and
repo-root containment), resolves ``extends``, and determines which *leaf* config
actually owns each target file via ``files``/``include``/``exclude``.  A 0-file
solution config (``"files": []`` plus ``references``) is never treated as a leaf
that typechecks a file.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from blastradius.config_io import read_contained_config_bytes
from blastradius.resolver import (
    _TS_SKIP_DIRS,
    _norm_posix_rel,
    _strip_jsonc,
)

_TS_EXTENSIONS: tuple[str, ...] = (".ts", ".tsx", ".js", ".jsx")


@dataclass(frozen=True)
class ProjectScopeResult:
    matched_leaves: tuple[str, ...]  # repo-relative leaf config paths, deduplicated
    unverified_files: tuple[str, ...]  # target files owned by no leaf
    skipped_scope: tuple[dict[str, str], ...]  # {file, reason}
    warnings: tuple[str, ...]
    per_file: tuple[tuple[str, tuple[str, ...]], ...]  # target -> matched leaves


def _config_dir(config_rel: str) -> str:
    return str(PurePosixPath(config_rel).parent)


def _load_configs(repo_root: Path) -> dict[str, dict]:
    """Load every repo-contained tsconfig/jsconfig JSONC file.

    Uses :func:`read_contained_config_bytes` so symlinked / directory-junction
    config files that escape ``repo_root`` are skipped before reading, and
    oversized configs (>1 MiB) are rejected.  Malformed configs are treated as
    empty so they can still participate in ``extends`` / ``references`` chains
    without crashing.
    """
    configs: dict[str, dict] = {}
    root_resolved = repo_root.resolve()
    for cur_dir, dirs, files in os.walk(root_resolved, followlinks=False):
        dirs[:] = [d for d in sorted(dirs) if d not in _TS_SKIP_DIRS]
        for fname in sorted(files):
            is_ts_config = (
                fname == "tsconfig.json"
                or (fname.startswith("tsconfig.") and fname.endswith(".json"))
                or fname == "jsconfig.json"
                or (fname.startswith("jsconfig.") and fname.endswith(".json"))
            )
            if not is_ts_config:
                continue
            cfg_path = Path(cur_dir) / fname
            try:
                rel = cfg_path.relative_to(root_resolved).as_posix()
            except ValueError:
                continue
            data_bytes, reason = read_contained_config_bytes(root_resolved, cfg_path)
            if reason is not None or data_bytes is None:
                continue
            try:
                stripped = _strip_jsonc(data_bytes.decode("utf-8-sig")).strip()
                data = json.loads(stripped) if stripped else {}
            except (UnicodeDecodeError, ValueError):
                data = {"__malformed__": True}
            if isinstance(data, dict):
                configs[rel] = data
    return configs


def _resolve_ref_path(config_dir: str, ref: object, repo_root: Path) -> str | None:
    if not isinstance(ref, str):
        return None
    resolved = _norm_posix_rel(PurePosixPath(config_dir), ref)
    if resolved is None:
        return None
    try:
        if not (repo_root / resolved).resolve().is_relative_to(repo_root.resolve()):
            return None
    except OSError:
        return None
    return resolved


def _extend_chain(
    config_rel: str, configs: dict[str, dict], repo_root: Path
) -> tuple[list[str], bool]:
    """Walk ``extends`` from base to extending config; flag unresolved bases."""
    chain: list[str] = []
    cur: str | None = config_rel
    visited: set[str] = set()
    unresolved = False
    while cur is not None and cur not in visited:
        visited.add(cur)
        chain.append(cur)
        extends = configs.get(cur, {}).get("extends")
        if not extends:
            break
        if not isinstance(extends, str):
            unresolved = True
            break
        nxt = _resolve_ref_path(_config_dir(cur), extends, repo_root)
        if nxt is None or nxt not in configs:
            unresolved = True
            break
        cur = nxt
    return list(reversed(chain)), unresolved


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Convert a tsconfig glob pattern to a regex.

    TypeScript glob semantics: ``*`` matches within a single path segment
    (never crosses ``/``); ``**`` crosses directory boundaries; ``?`` matches a
    single character within a segment.
    """
    parts: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*" and i + 1 < n and pattern[i + 1] == "*":
            parts.append(".*")
            i += 2
        elif ch == "*":
            parts.append("[^/]*")
            i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch in ".+^${}()|[]\\":
            parts.append("\\" + ch)
            i += 1
        else:
            parts.append(ch)
            i += 1
    return re.compile("".join(parts) + r"\Z")


def _matches_pattern(
    pattern: str,
    target_file: str,
    config_dir: str,
) -> bool:
    """Match a tsconfig glob pattern against a target file.

    A single ``*`` matches only within one path segment (it never crosses
    ``/``); only ``**`` crosses directory boundaries.  This matches TypeScript's
    own glob semantics where ``src/*.ts`` matches ``src/kept.ts`` but never
    ``src/nested/deep.ts``.
    """
    resolved = _norm_posix_rel(PurePosixPath(config_dir), pattern)
    if resolved is None:
        return False
    if "*" not in resolved and "?" not in resolved and not resolved.endswith(_TS_EXTENSIONS):
        if resolved == ".":
            return target_file.endswith(_TS_EXTENSIONS)
        return target_file.startswith(resolved + "/") and target_file.endswith(_TS_EXTENSIONS)
    return _glob_to_regex(resolved).match(target_file) is not None


def _config_self_matches(
    config_rel: str,
    target_file: str,
    configs: dict[str, dict],
) -> bool:
    data = configs.get(config_rel, {})
    if data.get("__malformed__"):
        return False
    config_dir = _config_dir(config_rel)

    for pat in data.get("exclude", []) or []:
        if isinstance(pat, str) and _matches_pattern(pat, target_file, config_dir):
            return False

    for pat in data.get("files", []) or []:
        if isinstance(pat, str) and _matches_pattern(pat, target_file, config_dir):
            return True

    for pat in data.get("include", []) or []:
        if isinstance(pat, str) and _matches_pattern(pat, target_file, config_dir):
            return True

    # Default TS behaviour: a config with no files/include/references compiles
    # every TS file in its own directory tree.  A solution config that only
    # references other configs (or sets explicit "files": []) does not.
    if (
        "files" not in data
        and "include" not in data
        and "references" not in data
    ):
        if config_dir == ".":
            return True
        return target_file.startswith(config_dir + "/")

    return False


def _config_matches_file(
    config_rel: str,
    target_file: str,
    configs: dict[str, dict],
    repo_root: Path,
) -> bool:
    """True when ``config_rel`` (or an ``extends`` ancestor) owns ``target_file``."""
    chain, unresolved = _extend_chain(config_rel, configs, repo_root)
    if unresolved or any(configs.get(cfg, {}).get("__malformed__") for cfg in chain):
        return False
    visited: set[str] = set()
    for cfg in chain:
        if cfg in visited:
            continue
        visited.add(cfg)
        if _config_self_matches(cfg, target_file, configs):
            return True
    return False


def _detect_reference_cycles(configs: dict[str, dict], repo_root: Path) -> list[str]:
    """Detect directory-based ``references`` cycles and emit explicit warnings."""
    warnings: list[str] = []
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {name: WHITE for name in configs}

    def dfs(node: str, path: list[str]) -> None:
        color[node] = GRAY
        for ref in configs.get(node, {}).get("references", []) or []:
            if not isinstance(ref, dict):
                continue
            base = _resolve_ref_path(
                _config_dir(node), str(ref.get("path", "")), repo_root
            )
            if base is None:
                continue
            if base not in configs:
                base = "tsconfig.json" if base == "." else f"{base}/tsconfig.json"
            if base not in configs:
                continue
            if color[base] == GRAY:
                warnings.append(
                    "tsconfig reference cycle: "
                    + " -> ".join(path + [base])
                    + "; terminating"
                )
            elif color[base] == WHITE:
                dfs(base, path + [base])
        color[node] = BLACK

    for name in sorted(configs):
        if color[name] == WHITE:
            dfs(name, [name])
    return warnings


def resolve_ts_projects_for_files(
    repo_root: Path,
    target_files: list[str],
) -> dict[str, object]:
    """Return which leaf tsconfig/jsconfig projects own each target file.

    ``matched_leaves`` lists every leaf config that includes at least one target.
    ``per_file`` maps each target to *all* owning leaves (multi-leaf coverage:
    every applicable leaf is reported, up to the project cap, with any capped
    remainder listed in ``skipped_scope``).  Targets owned by no leaf
    (excluded, malformed config, only a 0-file solution config, unsupported
    ``extends``, or unresolved references) are reported in
    ``unverified_files`` / ``skipped_scope`` with reason ``scope_unverified``.
    """
    repo_root = repo_root.resolve()
    configs = _load_configs(repo_root)
    cycle_warnings = _detect_reference_cycles(configs, repo_root)

    matched_leaves: set[str] = set()
    per_file: dict[str, list[str]] = {}
    unverified: list[str] = []
    skipped: list[dict[str, str]] = []

    _MAX_LEAVES = 8
    capped_leaves: set[str] = set()

    for target in sorted(target_files):
        leaves = sorted(
            name
            for name in configs
            if _config_matches_file(name, target, configs, repo_root)
        )
        per_file[target] = leaves
        if leaves:
            matched_leaves.update(leaves[:_MAX_LEAVES])
            if len(leaves) > _MAX_LEAVES:
                capped_leaves.update(leaves[_MAX_LEAVES:])
        else:
            unverified.append(target)
            skipped.append({"file": target, "reason": "scope_unverified"})

    # List any capped leaves in skipped_scope so nothing is silently dropped.
    for leaf in sorted(capped_leaves):
        skipped.append(
            {
                "file": leaf,
                "reason": f"project_cap_reached ({_MAX_LEAVES} leaves)",
            }
        )

    return {
        "matched_leaves": tuple(sorted(matched_leaves)),
        "per_file": tuple(
            (target, tuple(leaves)) for target, leaves in sorted(per_file.items())
        ),
        "unverified_files": tuple(sorted(unverified)),
        "skipped_scope": tuple(skipped),
        "warnings": tuple(cycle_warnings),
    }
