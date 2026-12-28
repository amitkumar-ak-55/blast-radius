"""Specialized historical Onyx gate adapters."""

from __future__ import annotations

import json
import ast
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import queue
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Any
from dataclasses import dataclass

from .gate_adapters import (
    _breaks, _check, _edit, _restore, _result,
    _semantic_payload, _write_modified,
)
from blastradius.extractors.nextjs_proxy import (
    extract_app_router_proxy_rewrites,
    parse_app_router_catchall,
)
from blastradius.indexer import parse_file
from blastradius.fingerprints import digest_pairs
from blastradius.snapshot_service import ensure_graph_state
from blastradius.python_root_evidence import _discover_dockerfile_roots
from blastradius.ts_parser import parse_ts_tree


@dataclass(frozen=True)
class Gate15FixtureDescriptor:
    """Static, preflight-selected mutation and relationship evidence."""

    scenario: str
    mutation_file: str
    original_sha256: str
    original_relationship: str
    alternative_relationship: str
    affected_consumer: str
    relationship_tokens: tuple[str, ...]
    supporting_evidence: tuple[str, ...]
    mutation_anchor: str
    original_bytes: bytes
    mutation: dict[str, str]

    def record(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "mutation_file": self.mutation_file,
            "original_sha256": self.original_sha256,
            "original_relationship": self.original_relationship,
            "alternative_relationship": self.alternative_relationship,
            "affected_consumer": self.affected_consumer,
            "relationship_tokens": list(self.relationship_tokens),
            "supporting_evidence": list(self.supporting_evidence),
            "mutation_anchor": self.mutation_anchor,
            "mutation": dict(self.mutation),
        }


def _persist_gate15_measurement(
    evidence_dir: Path | None,
    scenario: str,
    phase: str,
    measurement: dict[str, Any],
) -> None:
    """Persist one Gate 15 subprocess result without losing failure details."""
    if evidence_dir is None:
        return
    evidence_dir.mkdir(parents=True, exist_ok=True)
    target = evidence_dir / f"{scenario}_{phase}.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(measurement, sort_keys=True, default=str), encoding="utf-8"
    )
    os.replace(temporary, target)


def summarize_gate15_evidence(evidence_dir: Path) -> dict[str, Any]:
    """Summarize persisted phases without replacing their subprocess evidence."""
    phases = ("before", "changed", "cold", "restored")
    scenarios: dict[str, dict[str, Any]] = {}
    for path in sorted(evidence_dir.glob("*_*.json")):
        if path.name == "gate15_summary.json":
            continue
        scenario, separator, phase_ext = path.stem.rpartition("_")
        if not separator or phase_ext not in phases:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            scenarios.setdefault(scenario, {})[phase_ext] = {
                "status": "FAIL", "error": str(exc)
            }
            continue
        scenarios.setdefault(scenario, {})[phase_ext] = record

    for scenario in scenarios.values():
        for phase in phases:
            scenario.setdefault(phase, {"status": "UNMEASURED"})
        statuses = [str(scenario[phase].get("status", "UNMEASURED")) for phase in phases]
        scenario["status"] = "PASS" if all(status == "PASS" for status in statuses) else (
            "TIMEOUT" if "TIMEOUT" in statuses else (
                "FAIL" if "FAIL" in statuses else "INCOMPLETE"
            )
        )
    summary = {
        "baselines": {
            name: value["before"] for name, value in sorted(scenarios.items())
        },
        "lifecycle": {name: value for name, value in sorted(scenarios.items())},
        "completed": bool(scenarios) and all(
            value.get("status") == "PASS" for value in scenarios.values()
        ),
    }
    temporary = evidence_dir / ".gate15_summary.json.tmp"
    target = evidence_dir / "gate15_summary.json"
    try:
        temporary.write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
        os.replace(temporary, target)
    except OSError:
        temporary.unlink(missing_ok=True)
    return summary


def _apply_overlay(cold_repo: Path, overlay: dict[Path, bytes]) -> None:
    if (cold_repo / ".blastradius").exists():
        raise ValueError("Cold replay inherited a cache")
    for relative, data in overlay.items():
        target = cold_repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if target.read_bytes() != data:
            raise OSError(f"Cold replay mismatch: {relative}")


def _freeze_changes(repo: Path) -> dict[Path, bytes]:
    """Keep changed inputs for independent cold parity after the warm revert."""
    from .gate_adapters import _MUTATION_JOURNALS

    root = repo.resolve()
    files = _MUTATION_JOURNALS.get(root)
    if not files:
        raise ValueError("Missing configuration mutation journal")
    return {path.relative_to(root): path.read_bytes() for path in files}


def _checked(
    repo: Path,
    *,
    persist: bool = True,
    timeout: float = 60.0,
    relationship_tokens: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Return the subprocess measurement and its same-process relationships."""
    result = _check(
        repo,
        persist=persist,
        timeout=timeout,
        include_relationships=True,
        relationship_tokens=relationship_tokens,
    )
    payload = result.get("payload")
    relationships = payload.get("relationships") if isinstance(payload, dict) else None
    if not isinstance(relationships, list) or not all(
        isinstance(item, str) and item for item in relationships
    ):
        result["relationship_error"] = "production analysis returned no relationships"
        if result.get("status") == "PASS":
            result["status"] = "FAIL"
            result["error"] = result["relationship_error"]
        return result
    result["relationships"] = relationships
    return result


def _relationship_transition(*states: dict[str, Any]) -> dict[str, Any]:
    if len(states) != 4:
        raise ValueError("relationship transition requires before, changed, cold, and restored")
    missing = [
        index for index, state in enumerate(states)
        if not isinstance(state.get("relationships"), list)
    ]
    if missing:
        raise ValueError(
            "production analysis returned no relationships for transition "
            f"(states={missing})"
        )
    before, changed, cold, restored = (set(state["relationships"]) for state in states)
    return {
        "removed": sorted(before - changed),
        "added": sorted(changed - before),
        "cold_matches_changed": sorted(cold) == sorted(changed),
        "restored_matches_before": sorted(restored) == sorted(before),
    }


def _restoration_accepted(result: dict[str, Any]) -> bool:
    """Require semantic success and the frozen external wall-time limit."""
    return result.get("status") == "PASS" and float(result.get("wall_s", 10**9)) < 5.0


def _has_required_transition(transition: dict[str, Any]) -> bool:
    prefixes = transition.get("required_prefixes")
    removed = transition.get("removed")
    added = transition.get("added")
    return bool(
        isinstance(prefixes, list) and prefixes
        and isinstance(removed, list) and isinstance(added, list)
        and all(
            isinstance(prefix, str)
            and any(item.startswith(prefix) for item in removed)
            and any(item.startswith(prefix) for item in added)
            for prefix in prefixes
        )
    )


def _production_dockerfile(repo: Path) -> Path | None:
    production_candidates: list[tuple[int, Path]] = []
    candidates = sorted(
        path for path in repo.rglob("Dockerfile*")
        if path.is_file()
        and ".devcontainer" not in path.parts
        and ".github" not in path.parts
        and ".git" not in path.parts
        and path.parent != repo
    )
    for path in candidates:
        parent = path.parent.relative_to(repo).as_posix()
        evidence, roots, _warnings = _discover_dockerfile_roots(repo, files=[path])
        if not roots or any(item.test_only for item in evidence):
            continue
        is_test_path = any(part in {"tests", "test"} for part in Path(parent).parts)
        # Dockerfile root evidence is sufficient for fixture discovery.  The
        # expensive graph ownership analysis belongs to acceptance execution,
        # never to candidate selection.
        root_owned = any(root == parent or root.startswith(parent + "/") for root in roots)
        if root_owned and not is_test_path:
            production_candidates.append((len(path.parent.parts), path))
    if not production_candidates:
        return None
    return min(production_candidates, key=lambda item: (item[0], item[1].as_posix()))[1]


def _resolve_alias_target(root: Path, suffix: str) -> Path | None:
    candidate = root / suffix
    options = (candidate, *(candidate.with_suffix(ext) for ext in (".ts", ".tsx", ".js", ".jsx")))
    options += tuple(candidate / f"index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx"))
    return next((path for path in options if path.is_file()), None)


def _discover_alias_fixture(repo: Path, tsconfig: Path) -> dict[str, Path | str] | None:
    try:
        config = json.loads(tsconfig.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    paths = config.get("compilerOptions", {}).get("paths", {})
    if not isinstance(paths, dict):
        return None
    candidates: list[dict[str, Path | str]] = []
    for alias, targets in sorted(paths.items()):
        if not isinstance(alias, str) or not alias.endswith("/*"):
            continue
        if not isinstance(targets, list) or len(targets) != 1 or not isinstance(targets[0], str):
            continue
        target = targets[0]
        if not target.endswith("/*"):
            continue
        root = (tsconfig.parent / target[:-1]).resolve()
        if not root.is_relative_to(repo.resolve()) or not root.is_dir():
            continue
        prefix = alias[:-1]
        consumers = sorted(tsconfig.parent.rglob("*.ts"))
        consumers += sorted(tsconfig.parent.rglob("*.tsx"))
        for consumer in consumers:
            if any(part in {"node_modules", ".git", ".next"} for part in consumer.parts):
                continue
            try:
                source = consumer.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError):
                continue
            match = re.search(r"[\"']" + re.escape(prefix) + r"([^\"']+)[\"']", source)
            if match is None:
                continue
            target_file = _resolve_alias_target(root, match.group(1))
            if target_file is None:
                continue
            root_rel = root.relative_to(tsconfig.parent.resolve())
            alternative_root = (tsconfig.parent / "src" / root_rel).resolve()
            alternative_file = alternative_root / target_file.relative_to(root)
            candidates.append({
                "alias": alias,
                "original_target": target,
                "changed_target": (
                    "./" + alternative_root.relative_to(tsconfig.parent).as_posix() + "/*"
                ),
                "consumer": consumer,
                "source": target_file,
                "alternative": alternative_file,
            })
            break
    candidates.sort(key=lambda item: (0 if item["alias"] == "@tests/*" else 1, str(item["alias"])))
    return candidates[0] if candidates else None


def _cleanup_empty_dirs(paths: list[Path]) -> None:
    for path in sorted(paths, key=lambda item: len(item.parts), reverse=True):
        try:
            path.rmdir()
        except OSError:
            continue


def _relationship_has_files(state: dict[str, Any], *paths: Path, repo: Path) -> bool:
    relationships = state.get("relationships")
    if not isinstance(relationships, list):
        return False
    needles = [path.relative_to(repo).as_posix() for path in paths]
    return any(all(needle in item for needle in needles) for item in relationships
               if isinstance(item, str))


def _expected_relationship_present(
    state: dict[str, Any], descriptor: Gate15FixtureDescriptor, expected: str,
) -> bool:
    relationships = state.get("relationships")
    if not isinstance(relationships, list) or not relationships:
        return False
    if descriptor.scenario == "dockerfile":
        root = descriptor.mutation.get("original_root")
        if expected == descriptor.alternative_relationship:
            root = descriptor.affected_consumer
        consumers = [t for t in descriptor.relationship_tokens if t.endswith(".py")]
        if len(consumers) != 1 or f"ownership:{consumers[0]}->{root}" not in relationships:
            return False
        return any(
            isinstance(item, str)
            and item.startswith(f"docker-root:{descriptor.mutation_file}:")
            and item.endswith(f"->{root}")
            for item in relationships
        )
    if descriptor.scenario == "nextjs_proxy":
        prefix, destination = expected.split("->", 1)
        return any(
            isinstance(item, str)
            and item.startswith(prefix + ":")
            and f"->{destination}" in item
            for item in relationships
        )
    return any(isinstance(item, str) and item.startswith(expected) for item in relationships)


def _require_descriptor_relationship(
    state: dict[str, Any], descriptor: Gate15FixtureDescriptor, expected: str,
) -> None:
    if not _expected_relationship_present(state, descriptor, expected):
        raise ValueError(
            f"missing required {descriptor.scenario} relationship: {expected}"
        )


def _discover_proxy_route(repo: Path) -> Path | None:
    for app_router in (repo / "web" / "app", repo / "web" / "src" / "app"):
        for path in sorted(app_router.rglob("route.*")) if app_router.is_dir() else ():
            if parse_app_router_catchall(path.relative_to(repo).as_posix()) is not None:
                return path
    return None


def _discover_proxy_fixture(repo: Path, route: Path) -> dict[str, Path | str] | None:
    """Find a real proxy rewrite or a disposable replacement dependency."""
    try:
        text = route.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None
    if '"/api/' in text or "'/api/" in text:
        return {"route": route, "mode": "literal", "replacement": "/api-v2/"}

    import_match = re.search(
        r"from\s+[\"'](?P<module>@/lib/constants)[\"']", text
    )
    if import_match is None:
        return None
    source = repo / "web" / "src" / "lib" / "constants.ts"
    if not source.is_file():
        return None
    alternative = source.with_name("constants_gate15.ts")
    return {
        "route": route,
        "mode": "dependency",
        "module": import_match.group("module"),
        "replacement_module": "@/lib/constants_gate15",
        "source": source,
        "alternative": alternative,
    }


def _proxy_rewrite_signatures(
    repo: Path, route: Path, source: bytes
) -> list[tuple[str, str, int]]:
    relative = route.relative_to(repo).as_posix()
    tree = parse_ts_tree(relative, source)
    return sorted(
        (item.source, item.destination, item.line)
        for item in extract_app_router_proxy_rewrites(tree.root_node, relative, source)
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _descriptor_is_fresh(repo: Path, descriptor: Gate15FixtureDescriptor) -> bool:
    return _sha256(repo / descriptor.mutation_file) == descriptor.original_sha256


def _select_gate15_descriptors(
    repo: Path,
) -> dict[str, Gate15FixtureDescriptor | None]:
    """Select one statically evidenced descriptor for each scenario."""
    tsconfig = repo / "web/tsconfig.json"
    alias = _discover_alias_fixture(repo, tsconfig) if tsconfig.is_file() else None
    descriptors: dict[str, Gate15FixtureDescriptor | None] = {
        "typescript_alias": None,
        "nextjs_proxy": None,
        "dockerfile": None,
    }
    if alias is not None:
        source = alias["source"]
        alternative = alias["alternative"]
        consumer = alias["consumer"]
        if all(isinstance(item, Path) for item in (source, alternative, consumer)):
            descriptors["typescript_alias"] = Gate15FixtureDescriptor(
                scenario="typescript_alias",
                mutation_file=tsconfig.relative_to(repo).as_posix(),
                original_sha256=_sha256(tsconfig),
                original_relationship=(
                    f"edge:{Path(consumer).relative_to(repo).as_posix()}->"
                    f"{Path(source).relative_to(repo).as_posix()}"
                ),
                alternative_relationship=(
                    f"edge:{Path(consumer).relative_to(repo).as_posix()}->"
                    f"{Path(alternative).relative_to(repo).as_posix()}"
                ),
                affected_consumer=Path(consumer).relative_to(repo).as_posix(),
                relationship_tokens=(
                    Path(consumer).relative_to(repo).as_posix(),
                    Path(source).relative_to(repo).as_posix(),
                    Path(alternative).relative_to(repo).as_posix(),
                ),
                supporting_evidence=(
                    f"binding:{Path(consumer).relative_to(repo).as_posix()}",
                    f"target:{Path(source).relative_to(repo).as_posix()}",
                ),
                mutation_anchor=f'"{alias["alias"]}": "{alias["original_target"]}"',
                original_bytes=tsconfig.read_bytes(),
                mutation={
                    "alias": str(alias["alias"]),
                    "original_target": str(alias["original_target"]),
                    "changed_target": str(alias["changed_target"]),
                    "source": Path(source).relative_to(repo).as_posix(),
                    "alternative": Path(alternative).relative_to(repo).as_posix(),
                    "consumer": Path(consumer).relative_to(repo).as_posix(),
                },
            )

    route = _discover_proxy_route(repo)
    proxy = _discover_proxy_fixture(repo, route) if route is not None else None
    if route is not None and proxy is not None:
        route_bytes = route.read_bytes()
        if proxy.get("mode") == "literal":
            route_text = route_bytes.decode("utf-8-sig")
            old = '"/api/' if '"/api/' in route_text else "'/api/"
            new = '"/api-v2/' if old.startswith('"') else "'/api-v2/"
            parser_before: list[tuple[str, str, int]] = []
            parser_after: list[tuple[str, str, int]] = []
        else:
            old = '${INTERNAL_URL}/${path.join("/")}'
            new = '${INTERNAL_URL}/api-v2/${path.join("/")}'
            parser_before = _proxy_rewrite_signatures(repo, route, route_bytes)
            parser_after = _proxy_rewrite_signatures(
                repo, route, route_bytes.replace(old.encode(), new.encode(), 1)
            )
        if old.encode() in route_bytes:
            if proxy.get("mode") == "dependency" and (
                [(source, destination) for source, destination, _line in parser_before]
                != [('/api/:path*', '/:path*')]
                or [(source, destination) for source, destination, _line in parser_after]
                != [('/api/:path*', '/api-v2/:path*')]
            ):
                old = "\0"
            original_destination = parser_before[0][1] if parser_before else old[1:]
            descriptors["nextjs_proxy"] = Gate15FixtureDescriptor(
                scenario="nextjs_proxy",
                mutation_file=route.relative_to(repo).as_posix(),
                original_sha256=_sha256(route),
                original_relationship=(
                    f"rewrite:{route.relative_to(repo).parts[0]}:"
                    f"{route.relative_to(repo).as_posix()}->{original_destination}"
                ),
                alternative_relationship=(
                    f"rewrite:{route.relative_to(repo).parts[0]}:"
                    f"{route.relative_to(repo).as_posix()}->/api-v2/"
                ),
                affected_consumer=route.relative_to(repo).as_posix(),
                relationship_tokens=(route.relative_to(repo).as_posix(),),
                supporting_evidence=(
                    f"route:{route.relative_to(repo).as_posix()}",
                    "destination:/api-v2/",
                    *(f"parser:{item[0]}->{item[1]}:{item[2]}" for item in parser_before),
                ),
                mutation_anchor=old,
                original_bytes=route_bytes,
                mutation={
                    "old": old,
                    "new": new,
                    "mode": str(proxy.get("mode")),
                    "parser_before": json.dumps(parser_before),
                    "parser_after": json.dumps(parser_after),
                },
            )

    dockerfile = _production_dockerfile(repo)
    if dockerfile is not None:
        evidence, roots, _warnings = _discover_dockerfile_roots(repo, files=[dockerfile])
        original_root = roots[0] if roots else None
        children = sorted(
            path for path in dockerfile.parent.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        )
        alternatives = [
            path for path in children
            if path.relative_to(dockerfile.parent).as_posix() != original_root
            and any(path.rglob("*.py"))
        ]
        alternative = next(
            (path for path in alternatives if path.name == "alembic"),
            alternatives[0] if alternatives else None,
        )
        if original_root and alternative is not None and evidence:
            consumer = min(
                (p for p in alternative.rglob("*.py") if p.is_file() and not p.is_symlink()
                 and p.resolve().is_relative_to(repo.resolve())),
                key=lambda p: (p.name == "__init__.py", len(p.parts), p.as_posix()),
                default=None,
            )
            if consumer is None:
                return descriptors
            descriptors["dockerfile"] = Gate15FixtureDescriptor(
                scenario="dockerfile",
                mutation_file=dockerfile.relative_to(repo).as_posix(),
                original_sha256=_sha256(dockerfile),
                original_relationship=(
                    f"docker-root:{dockerfile.relative_to(repo).as_posix()}->{original_root}"
                ),
                alternative_relationship=(
                    f"docker-root:{dockerfile.relative_to(repo).as_posix()}->"
                    f"{alternative.relative_to(repo).as_posix()}"
                ),
                affected_consumer=alternative.relative_to(repo).as_posix(),
                relationship_tokens=(
                    dockerfile.relative_to(repo).as_posix(),
                    alternative.relative_to(repo).as_posix(),
                    consumer.relative_to(repo).as_posix(),
                ),
                supporting_evidence=(
                    f"workdir:{dockerfile.relative_to(repo).as_posix()}:{original_root}",
                    f"alternative-python:{alternative.relative_to(repo).as_posix()}",
                ),
                mutation_anchor=f"WORKDIR {original_root}",
                original_bytes=dockerfile.read_bytes(),
                mutation={
                    "original_root": original_root,
                    "alternative_root": alternative.relative_to(dockerfile.parent).as_posix(),
                },
            )
    return descriptors


def _descriptor_preflight(
    descriptors: dict[str, Gate15FixtureDescriptor | None], repo: Path
) -> dict[str, Any]:
    alias = descriptors["typescript_alias"]
    proxy = descriptors["nextjs_proxy"]
    docker = descriptors["dockerfile"]
    alias_selected = None
    if alias:
        alias_selected = {
            "config": alias.mutation_file,
            "alias": alias.mutation["alias"],
            "original_target": alias.mutation["original_target"],
            "alternative_target": alias.mutation["changed_target"],
            "consumer": alias.mutation["consumer"],
            "mode": "existing" if (repo / alias.mutation["alternative"]).is_file()
            else "construct_in_disposable",
        }
    proxy_selected = proxy.mutation_file if proxy else None
    docker_selected = docker.mutation_file if docker else None
    scenarios = {
        "typescript_alias": {
            "status": "PASS" if alias else "BLOCKED",
            "selected": alias_selected,
            "descriptor": alias.record() if alias else None,
        },
        "nextjs_proxy": {
            "status": "PASS" if proxy else "BLOCKED",
            "selected": proxy_selected,
            "descriptor": proxy.record() if proxy else None,
        },
        "dockerfile": {
            "status": "PASS" if docker else "BLOCKED",
            "selected": docker_selected,
            "alternative": (
                docker.mutation["alternative_root"] if docker else None
            ),
            "descriptor": docker.record() if docker else None,
        },
    }
    return {
        "status": (
            "PASS"
            if all(item["status"] == "PASS" for item in scenarios.values())
            else "BLOCKED"
        ),
        "scenarios": scenarios,
    }


def gate15_fixture_preflight(repo: Path) -> dict[str, Any]:
    """Read-only Gate 15 fixture discovery; mutation happens only in scenarios."""
    descriptors = _select_gate15_descriptors(repo)
    return _descriptor_preflight(descriptors, repo)


def _relative_path(repo: Path, value: object) -> str:
    if not isinstance(value, str) or not value:
        return ""
    candidate = Path(value)
    try:
        return candidate.resolve().relative_to(repo.resolve()).as_posix()
    except (OSError, ValueError):
        return candidate.as_posix().replace("\\", "/")


def _valid_residual_finding(
    item: dict[str, Any], producer: Path, consumer: Path, repo: Path
) -> bool:
    evidence = item.get("evidence")
    if not isinstance(evidence, dict):
        return False
    return (
        _relative_path(repo, item.get("file")) == consumer.relative_to(repo).as_posix()
        and item.get("line") == 121
        and item.get("status") == "confirmed_break"
        and item.get("kind") in {"python_signature", "python_call"}
        and "required argument" in str(item.get("reason", ""))
        and _relative_path(repo, evidence.get("producer_file"))
        == producer.relative_to(repo).as_posix()
        and evidence.get("function") == "restrict_in_playground"
    )


def _repair_call_sites(repo: Path, by_file: dict[Path, set[int]]) -> None:
    for path, lines_to_repair in by_file.items():
        original = path.read_bytes()
        bom = original.startswith(b"\xef\xbb\xbf")
        text = original.decode("utf-8-sig")
        tree = ast.parse(text, filename=str(path))
        line_offsets = [0]
        source_bytes = text.encode("utf-8")
        for line in source_bytes.splitlines(keepends=True):
            line_offsets.append(line_offsets[-1] + len(line))
        edits: list[tuple[int, bytes]] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or node.lineno not in lines_to_repair:
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else (
                node.func.attr if isinstance(node.func, ast.Attribute) else ""
            )
            if name == "restrict_in_playground":
                end = line_offsets[node.end_lineno - 1] + node.end_col_offset - 1
                edits.append((end, b', reason="disabled"'))
        for offset, replacement in sorted(edits, reverse=True):
            source_bytes = source_bytes[:offset] + replacement + source_bytes[offset:]
        ast.parse(source_bytes.decode("utf-8"), filename=str(path))
        _write_modified(repo, path, (b"\xef\xbb\xbf" if bom else b"") + source_bytes)


def _distribution(records: list[dict[str, Any]], key: str) -> dict[str, int]:
    return {
        str(value): count
        for value, count in sorted(Counter(str(item.get(key, "")) for item in records).items())
    }


def _wrapper_sources(repo: Path) -> dict[str, bytes]:
    """Use the tracer's source universe, including JS modules outside the graph cache."""
    from blastradius.http_wrapper_trace import _TS_EXTS

    paths = subprocess.check_output(["git", "-C", str(repo), "ls-files", "-z"], timeout=30)
    sources = {}
    root = repo.resolve()
    for name in sorted(paths.decode("utf-8").split("\0")):
        if not name.endswith(_TS_EXTS) or name.endswith(".d.ts"):
            continue
        path = repo / name
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"unsafe wrapper source: {name}")
        sources[name] = path.read_bytes()
    return sources


def gate_wrappers(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from blastradius.http_wrapper_trace import (
            build_wrapper_candidate_inventory, trace_http_wrapper_calls,
        )
        from blastradius.resolver import _load_ts_path_config, _resolve_ts_module_file

        sources = _wrapper_sources(repo)
        facts = {p: parse_file(repo / p, repo, raw) for p, raw in sources.items()}
        hashes = {p: hashlib.sha256(raw).hexdigest() for p, raw in sources.items()}
        ts_configs = _load_ts_path_config(repo)

        def resolver_fn(source_file: str, specifier: str) -> str | None:
            return _resolve_ts_module_file(source_file, specifier, facts, ts_configs)

        traced = trace_http_wrapper_calls(facts, resolver_fn, repo, sources)
        # Separate wrapper-mediated calls from direct fetch calls.  The original
        # Gate 8 denominator is the independent wrapper candidate inventory, not
        # every resolved traced call.  Counting all resolved traced calls (which
        # includes direct fetch calls) incorrectly inflates the denominator.
        wrapper_traced = [
            item for item in traced
            if getattr(item, "status", "") == "resolved"
            and getattr(item, "receiver", "") != "fetch"
        ]
        direct_traced = [
            item for item in traced
            if getattr(item, "status", "") == "resolved"
            and getattr(item, "receiver", "") == "fetch"
        ]
        inventory = build_wrapper_candidate_inventory(facts, resolver_fn, repo, sources)
        wrapper_total = len(inventory)
        candidate_records = []
        for candidate in inventory:
            # The inventory preserves the selected call's own resolution.
            resolved = candidate.resolved
            record = asdict(candidate)
            record.update({
                "source_sha256": hashes.get(candidate.source_file, ""),
                "resolved": resolved,
                "resolution_evidence": (
                    f"trace:{candidate.source_file}:{candidate.location}:{candidate.wrapper_identity}"
                    if resolved else (
                        f"declaration:{candidate.source_file}:{candidate.location}"
                        if candidate.declaration_only
                        else f"unresolved:{candidate.source_file}:{candidate.location}"
                    )
                ),
            })
            candidate_records.append(record)
        resolved_count = sum(item["resolved"] for item in candidate_records)
        from .gate_validation import (
            GATE8_INVENTORY_FINGERPRINT,
            GATE8_METHODOLOGY_VERSION,
            GATE8_SOURCE_HASH_FINGERPRINT,
            GATE8_SOURCE_DENOMINATOR,
            gate8_inventory_provenance,
            verify_gate8_source_records,
        )
        provenance = gate8_inventory_provenance(candidate_records)
        source_verification = verify_gate8_source_records(
            repo, candidate_records, hashes
        )
        source_contract_matches = wrapper_total == GATE8_SOURCE_DENOMINATOR
        source_inventory_fingerprint = digest_pairs(hashes.items())
        from .runner import _digest_records
        candidate_fingerprint = _digest_records(candidate_records)
        semantic_verification_complete = bool(
            source_contract_matches
            and source_verification["complete"]
            and provenance["duplicate_identities"] == 0
            and candidate_fingerprint == GATE8_INVENTORY_FINGERPRINT
            and source_inventory_fingerprint == GATE8_SOURCE_HASH_FINGERPRINT
        )
        # Use the runner's canonical record digest so candidate evidence has
        # the same identity rules as permanent harness fingerprints.
        return _result(
            "8",
            started,
            status=(
                "PASS" if resolved_count >= 110 and semantic_verification_complete
                else "BLOCKED" if not semantic_verification_complete else "FAIL"
            ),
            resolved=resolved_count,
            wrapper_total=wrapper_total,
            source_count=len(sources),
            source_hashes=hashes,
            candidate_inventory=candidate_records,
            wrapper_declaration_only=sum(1 for c in inventory if c.declaration_only),
            resolved_traced=len(wrapper_traced) + len(direct_traced),
            direct_fetch_resolved=len(direct_traced),
            traced_total=len(traced),
            candidate_fingerprint=candidate_fingerprint,
            source_inventory_fingerprint=source_inventory_fingerprint,
            candidate_inventory_count=len(candidate_records),
            candidate_distributions={
                "source_file": _distribution(candidate_records, "source_file"),
                "binding_provenance": _distribution(candidate_records, "binding_provenance"),
                "transport_method": _distribution(candidate_records, "http_method"),
                "resolution_status": _distribution(candidate_records, "resolved"),
                "declaration_only": _distribution(candidate_records, "declaration_only"),
                "wrapper_identity": _distribution(candidate_records, "wrapper_identity"),
            },
            inventory_provenance=provenance,
            inventory_methodology_version=GATE8_METHODOLOGY_VERSION,
            source_identity_verification=source_verification,
            semantic_verification_complete=semantic_verification_complete,
            acceptance_decision_required=not semantic_verification_complete,
            acceptance_blocker=(
                "complete source identity verification is required for the revised "
                f"{GATE8_SOURCE_DENOMINATOR}-candidate denominator"
                if not semantic_verification_complete else ""
            ),
            historical_selection_diagnostics={
                "complete_source_inventory": len(candidate_records),
                "non_hook_source_candidates": len(candidate_records) - int(
                    provenance["name_prefixed_hook_candidates"]
                ),
                "non_hook_endpoint_candidates": int(provenance["endpoint_bearing_non_hook"]),
                "non_hook_resolved_candidates": int(provenance["resolved_non_hook"]),
                "historical_235_requires_resolution_filter": (
                    int(provenance["resolved_non_hook"]) == 235
                ),
                "denominator_reproducible_without_resolution": source_contract_matches,
            },
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return _result("8", started, status="FAIL", error=str(exc))


def gate_n_minus_one(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    prepare_started = time.perf_counter()
    try:
        ensure_graph_state(repo, persist_cache=True)
    except (OSError, RuntimeError, ValueError) as exc:
        return _result(
            "14", started, status="FAIL", error=f"warm fixture preparation failed: {exc}"
        )
    fixture_prepare_s = round(time.perf_counter() - prepare_started, 4)
    from .gates import _release_parent_graph

    _release_parent_graph(repo)
    producer = repo / "backend/onyx/server/playground.py"
    hooks = repo / "backend/ee/onyx/server/features/hooks/api.py"
    sso = repo / "backend/onyx/server/manage/sso/api.py"
    anchor = "feature: PlaygroundRestrictedFeature, *, block_reads: bool = False"
    expected_consumer = sso
    expected_line = 121
    try:
        sites: list[tuple[Path, int]] = []
        for path in sorted(repo.rglob("*.py")):
            if path == producer:
                continue
            text = path.read_text(encoding="utf-8-sig")
            if "restrict_in_playground" not in text:
                continue
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and (
                    isinstance(node.func, ast.Name) and node.func.id == "restrict_in_playground"
                    or isinstance(node.func, ast.Attribute)
                    and node.func.attr == "restrict_in_playground"
                ):
                    sites.append((path, node.lineno))
        original_bytes = {
            path: path.read_bytes()
            for path in {producer, hooks, *[path for path, _line in sites]}
        }
        _edit(
            producer,
            anchor,
            "feature: PlaygroundRestrictedFeature, reason: str, *, block_reads: bool = False",
        )
        # Independently discover affected consumers (all call sites except the producer).
        by_file: dict[Path, set[int]] = {}
        for path, line in sites:
            if path != sso or line != expected_line:
                by_file.setdefault(path, set()).add(line)
        # Safe source-preserving repairs: insert reason="disabled" before closing paren.
        _repair_call_sites(repo, by_file)
        _edit(hooks, "", "# harmless\n", prepend=True)
        warm_result = _check(repo)
        warm_payload = _semantic_payload(warm_result)
        breaks = _breaks(warm_result)

        if (
            warm_result.get("status") != "PASS"
            or warm_result.get("wall_s", 10**9) >= 30
        ):
            _restore(repo)
            return _result(
                "14",
                started,
                status="FAIL",
                fixture_prepare_s=fixture_prepare_s,
                external_application_wall_s=warm_result.get("wall_s"),
                warm_result=warm_result,
                cold_comparison_skipped=True,
                result=warm_result,
                breaks=[(x.get("file"), x.get("line")) for x in breaks],
                restoration_ok=True,
                error="warm Gate 14 did not pass; independent cold parity skipped",
            )

        # Independent cache-free cold parity: compare warm findings against a cold build.
        with tempfile.TemporaryDirectory(prefix="br_gate14_cold_") as temporary:
            cold_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
            cold_result = _check(cold_repo, persist=False, timeout=300)
        cold_breaks = _breaks(cold_result)
        warm_break_set = {(x.get("file"), x.get("line")) for x in breaks}
        cold_break_set = {(x.get("file"), x.get("line")) for x in cold_breaks}
        semantic_parity = _semantic_payload(warm_result) == _semantic_payload(cold_result)
        cold_parity = warm_break_set == cold_break_set

        # Exact residual finding validation: only sso/api.py:121 must remain.
        exact_residual = [
            x for x in breaks
            if _relative_path(repo, x.get("file")) == sso.relative_to(repo).as_posix()
            and x.get("line") == expected_line
        ]
        other_breaks = [
            x for x in breaks
            if not (
                _relative_path(repo, x.get("file")) == sso.relative_to(repo).as_posix()
                and x.get("line") == expected_line
            )
        ]

        # Validate the exact residual finding: producer, consumer, line, kind, reason, confirmed.
        residual_detail = None
        if exact_residual:
            b = exact_residual[0]
            residual_detail = {
                "file": _relative_path(repo, b.get("file")),
                "line": b.get("line"),
                "producer": _relative_path(repo, b.get("evidence", {}).get("producer_file")),
                "symbol": b.get("evidence", {}).get("function"),
                "kind": b.get("kind"),
                "reason": b.get("reason"),
                "status": b.get("status"),
                "consumer": sso.relative_to(repo).as_posix(),
            }
        warm_payload = warm_payload if isinstance(warm_payload, dict) else {}
        structured_residual = bool(
            len(exact_residual) == 1
            and _valid_residual_finding(exact_residual[0], producer, expected_consumer, repo)
            and isinstance(warm_payload.get("findings"), list)
            and warm_payload.get("overall_status") == "confirmed_break"
            and warm_payload.get("checked_scope_count", 0) > 0
        )

        # Repair the target consumer, then require a clean production check.
        _repair_call_sites(repo, {sso: {expected_line}})
        final_result = _check(repo)
        final_payload = _semantic_payload(final_result)
        final_breaks = _breaks(final_result)
        final_confirmed = [
            item for item in final_breaks if item.get("status") == "confirmed_break"
        ]
        final_target_findings = [
            item for item in (
                final_payload.get("findings", []) if isinstance(final_payload, dict) else []
            )
            if isinstance(item, dict)
            and _relative_path(repo, item.get("file")) == sso.relative_to(repo).as_posix()
            and item.get("line") == expected_line
        ]
        final_scope_ok = bool(final_target_findings) and all(
            item.get("status") == "compatible" for item in final_target_findings
        )
        _restore(repo)
        restoration_ok = all(
            path.read_bytes() == data for path, data in original_bytes.items()
        )

        status = "PASS" if (
            len(breaks) == 1
            and len(exact_residual) == 1
            and len(other_breaks) == 0
            and structured_residual
            and cold_parity
            and semantic_parity
            and not final_confirmed
            and isinstance(final_payload, dict)
            and final_scope_ok
            and warm_result.get("wall_s", 10**9) < 30
            and restoration_ok
        ) else "FAIL"

        return _result(
            "14",
            started,
            status=status,
            fixture_prepare_s=fixture_prepare_s,
            external_application_wall_s=warm_result.get("wall_s"),
            warm_result=warm_result,
            cold_result=cold_result,
            final_repair_result=final_result,
            warm_semantic_payload=_semantic_payload(warm_result),
            cold_semantic_payload=_semantic_payload(cold_result),
            final_repair_payload=final_payload,
            final_scope_ok=final_scope_ok,
            semantic_comparison={
                "equal": _semantic_payload(warm_result) == _semantic_payload(cold_result),
                "warm_complete": isinstance(_semantic_payload(warm_result), dict),
                "cold_complete": isinstance(_semantic_payload(cold_result), dict),
            },
            cold_parity=cold_parity,
            semantic_parity=semantic_parity,
            result=warm_result,
            breaks=[(x.get("file"), x.get("line")) for x in breaks],
            exact_residual=residual_detail,
            other_breaks=[(x.get("file"), x.get("line")) for x in other_breaks],
            zero_residual_confirmed=not final_confirmed,
            repair_evidence={
                "status": final_result.get("status"),
                "remaining_residual": len(exact_residual),
                "final_confirmed_breaks": len(final_confirmed),
                "restoration_ok": restoration_ok,
            },
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _result("14", started, status="FAIL", error=str(exc))
    finally:
        _restore(repo)


def _mcp_session(
    repo: Path, views: list[str], module: str = "blastradius", *, on_active: Any = None,
    probe: str = "",
) -> dict[str, Any]:
    from .worker_monitor import WorkerMonitor

    session_started = time.perf_counter()
    init_started = time.perf_counter()
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            module,
            "serve",
            "--profile",
            "core",
            "--output-profile",
            "compact",
        ],
        cwd=repo,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=os.name != "nt",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    watcher = WorkerMonitor(proc.pid, repo)
    responses: queue.Queue[tuple[str, str]] = queue.Queue()
    pending: dict[int, dict[str, Any]] = {}
    assert proc.stdout is not None

    def pump() -> None:
        for line in proc.stdout:
            responses.put(("stdout", line))

    def pump_stderr() -> None:
        if proc.stderr is not None:
            for line in proc.stderr:
                responses.put(("stderr", line))

    threading.Thread(target=pump, daemon=True).start()
    threading.Thread(target=pump_stderr, daemon=True).start()
    request_id = 0
    calls: list[dict[str, Any]] = []
    stderr_lines: list[str] = []

    dispatched: dict[int, float] = {}
    completed: dict[int, float] = {}

    def dispatch(method: str, params: dict[str, Any] | None = None) -> int:
        nonlocal request_id
        request_id += 1
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        assert proc.stdin is not None
        dispatched[request_id] = time.perf_counter()
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        return request_id

    def receive(wanted: int) -> dict[str, Any]:
        deadline = dispatched[wanted] + 60.0
        if wanted in pending:
            return pending.pop(wanted)
        while time.perf_counter() < deadline:
            try:
                stream, line = responses.get(timeout=max(0.001, deadline - time.perf_counter()))
            except queue.Empty as exc:
                raise TimeoutError(
                    f"MCP response timeout request_id={request_id} "
                    f"process_returncode={proc.poll()} queued={responses.qsize()} "
                    f"pending={sorted(pending)}"
                ) from exc
            if stream == "stderr":
                stderr_lines.append(line.rstrip())
                continue
            response = json.loads(line)
            response_id = response.get("id")
            if (type(response_id) is not int or response_id not in dispatched
                    or response.get("jsonrpc") != "2.0" or "error" in response
                    or "result" not in response):
                raise ValueError("MCP response has invalid id or envelope")
            if response_id in completed:
                raise ValueError("duplicate MCP response id")
            completed[response_id] = time.perf_counter()
            if response_id == wanted:
                return response
            if response_id in pending:
                raise ValueError("duplicate MCP response id")
            pending[response_id] = response
        raise TimeoutError(
            f"MCP response timeout request_id={request_id} "
            f"process_returncode={proc.poll()} queued={responses.qsize()} "
            f"pending={sorted(pending)}"
        )

    def send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return receive(dispatch(method, params))

    shutdown_wall_s = None
    forced_cleanup = False
    session_result: dict[str, Any]
    try:
        init = send(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "gauntlet", "version": "1"},
            },
        )
        init_wall_s = round(time.perf_counter() - init_started, 4)
        assert proc.stdin is not None
        proc.stdin.write(
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        )
        proc.stdin.flush()
        list_started = time.perf_counter()
        listed = send("tools/list", {})
        list_wall_s = round(time.perf_counter() - list_started, 4)
        tools = listed.get("result", {}).get("tools", [])
        for view in views:
            args: dict[str, Any] = {
                "filepath": "backend/onyx/utils/datetime.py",
                "modified_lines": [17], "view": view, "max_tokens": 3500,
                "repo_path": str(repo),
            }
            if view == "patch":
                args["patch_budget"] = 300
            call_started = time.perf_counter()
            called = send("tools/call", {"name": "get_blast_radius", "arguments": args})
            calls.append({
                "view": view,
                "wall_s": round(time.perf_counter() - call_started, 4),
                "valid": _valid_mcp_call(called, view),
                "response": called,
            })
        from .mcp_probe import check_session

        observed = check_session(
            repo, tools, calls, probe, dispatch, receive, dispatched, completed, _valid_mcp_call
        )
        ok = (
            not init.get("error")
            and observed["valid"]
            and len(tools) == 2
            and init_wall_s < 2
            and list_wall_s < 0.1
            and all(item["wall_s"] < 30 for item in calls)
            and all(item["valid"] for item in calls)
        )
        if on_active is not None and proc.poll() is None:
            on_active()
        session_result = {
            "status": "PASS" if ok else "FAIL",
            "tools": [tool.get("name") for tool in tools],
            "observed": observed,
            "module": module,
            "calls": calls,
            "initialize_wall_s": init_wall_s,
            "tools_list_wall_s": list_wall_s,
            "stderr": stderr_lines[-50:],
            "stderr_drained": True,
        }
    except (OSError, RuntimeError, ValueError, TimeoutError, json.JSONDecodeError) as exc:
        session_result = {
            "status": "TIMEOUT" if isinstance(exc, TimeoutError) else "FAIL",
            "error": str(exc),
            "calls": calls,
            "stderr": stderr_lines[-50:],
            "stderr_drained": True,
        }
    finally:
        shutdown_started = time.perf_counter()
        if proc.stdin:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            forced_cleanup = True
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, check=False, timeout=5,
                )
            else:
                os.killpg(proc.pid, 15)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        shutdown_wall_s = round(time.perf_counter() - shutdown_started, 4)
        resources = watcher.finish()
    session_result["resources"] = resources
    session_result["shutdown_wall_s"] = shutdown_wall_s
    session_result["remaining_sessions"] = [
        p.name for p in (repo / ".blastradius/sessions").glob("session_*.json")
    ]
    if (forced_cleanup or proc.returncode or session_result["remaining_sessions"]
            or pending or dispatched.keys() != completed.keys()):
        session_result["status"] = "FAIL"
    session_result["forced_cleanup"] = forced_cleanup
    session_result["session_wall_s"] = round(time.perf_counter() - session_started, 4)
    return session_result


def _valid_mcp_call(response: dict[str, Any], view: str) -> bool:
    if response.get("jsonrpc") != "2.0" or not isinstance(response.get("id"), int):
        return False
    if "error" in response:
        return False
    result = response.get("result")
    if not isinstance(result, dict) or result.get("isError") is True:
        return False
    content = result.get("content")
    if not isinstance(content, list) or not content:
        return False
    text = content[0].get("text") if isinstance(content[0], dict) else None
    if not isinstance(text, str):
        return False
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return False
    if result.get("isError") is True:
        return False
    valid = (
        isinstance(payload, dict)
        and isinstance(payload.get("truncated"), bool)
        and isinstance(payload.get("total_affected"), int)
        and payload.get("total_affected", -1) >= 0
    )
    if view == "patch":
        valid = valid and any(
            key in payload for key in ("windows_by_file", "windows_omitted")
        )
    elif view == "evidence":
        valid = valid and "sites_by_file" in payload and "source" in payload
    return valid


def gate_mcp(repo: Path, gate: str) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        warm_started = time.perf_counter()
        ensure_graph_state(repo, persist_cache=True)
        warm_fixture_wall_s = round(time.perf_counter() - warm_started, 4)
        from .gates import _release_parent_graph

        _release_parent_graph(repo)
        rotations = (["summary", "evidence", "patch"], ["evidence", "patch", "summary"],
                     ["patch", "summary", "evidence"])
        sessions = [
            _mcp_session(repo, list(views), module, probe=gate if views[0] == "summary" else "")
            for views, module in zip(
                rotations,
                ("blastradius", "blastradius.cli", "blastradius"),
                strict=True,
            )
        ]
        calls = [call for session in sessions for call in session["calls"]]
        max_call_s = max((call["wall_s"] for call in calls), default=0.0)
        status = "PASS" if (
            all(session["status"] == "PASS" for session in sessions)
            and len(calls) == 9
            and max_call_s < 30
        ) else "FAIL"
        return _result(
            gate,
            started,
            status=status,
            sessions=sessions,
            warm_fixture_wall_s=warm_fixture_wall_s,
            warm_fixture_verified=all(session["status"] == "PASS" for session in sessions),
            harness_receive_timeout_s=60,
            max_call_s=max_call_s,
        )
    except TimeoutError as exc:
        return _result(gate, started, status="TIMEOUT", error=str(exc))
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        return _result(gate, started, status="FAIL", error=str(exc))


def gate_config(repo: Path) -> dict[str, Any]:
    """Gate 15: Genuine configuration invalidation across three semantic scenarios.

    Scenario A: TypeScript alias - change tsconfig paths alias target.
    Scenario B: Next.js proxy - change catch-all proxy rewrite destination.
    Scenario C: Dockerfile - change service ownership boundary.

    Each scenario records before/change/cold/revert relationships and verifies
    that the old dependency disappears, the new one appears, and reversion
    restores the original.  Independent cache-free cold parity is required.
    """
    started = time.perf_counter()
    scenarios: dict[str, Any] = {}
    overall_ok = True
    evidence_dir = Path(
        os.environ.get(
            "BLASTRADIUS_GATE15_EVIDENCE_DIR",
            Path(tempfile.gettempdir()) / "br_v13_gate14_15_remediation" / "gate15_measurements",
        )
    )
    descriptors = _select_gate15_descriptors(repo)
    preflight = _descriptor_preflight(descriptors, repo)
    prepare_started = time.perf_counter()
    try:
        ensure_graph_state(repo, persist_cache=True)
    except (OSError, RuntimeError, ValueError) as exc:
        return _result(
            "15", started, status="FAIL", fixture_preflight=preflight,
            error=f"warm fixture preparation failed: {exc}",
        )
    fixture_prepare_s = round(time.perf_counter() - prepare_started, 4)
    from .gates import _release_parent_graph

    _release_parent_graph(repo)

    # ---- Scenario A: TypeScript alias ----
    tsconfig = repo / "web/tsconfig.json"
    if tsconfig.is_file():
        try:
            descriptor = descriptors["typescript_alias"]
            scenarios["typescript_alias"] = (
                _run_scenario_a(repo, descriptor, started, evidence_dir)
                if descriptor is not None
                else {"status": "BLOCKED", "error": "alias descriptor unavailable"}
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            scenarios["typescript_alias"] = {"status": "FAIL", "error": str(exc)}
            overall_ok = False
    else:
        scenarios["typescript_alias"] = {
            "status": "BLOCKED",
            "error": "web/tsconfig.json not found",
        }

    # ---- Scenario B: Next.js proxy ----
    try:
        descriptor = descriptors["nextjs_proxy"]
        scenarios["nextjs_proxy"] = (
            _run_scenario_b(repo, descriptor, started, evidence_dir)
            if descriptor is not None
            else {"status": "BLOCKED", "error": "proxy descriptor unavailable"}
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        scenarios["nextjs_proxy"] = {"status": "FAIL", "error": str(exc)}
        overall_ok = False

    # ---- Scenario C: Dockerfile ----
    descriptor = descriptors["dockerfile"]
    if descriptor is not None:
        try:
            scenarios["dockerfile"] = _run_scenario_c(repo, descriptor, started, evidence_dir)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            scenarios["dockerfile"] = {"status": "FAIL", "error": str(exc)}
            overall_ok = False
    else:
        scenarios["dockerfile"] = {
            "status": "BLOCKED",
            "error": "No production-recognized nested Dockerfile boundary found",
        }

    required_names = {"typescript_alias", "nextjs_proxy", "dockerfile"}
    all_pass = set(scenarios) == required_names and all(
        s.get("status") == "PASS" for s in scenarios.values()
    )
    application_times = [
        float(s["changed"]["wall_s"])
        for s in scenarios.values()
        if isinstance(s.get("changed", {}).get("wall_s"), (int, float))
    ]
    clean_revert_s = max(
        (
            float(s["restored"]["wall_s"])
            for s in scenarios.values()
            if isinstance(s.get("restored", {}).get("wall_s"), (int, float))
        ),
        default=10**9,
    )
    evidence_summary = summarize_gate15_evidence(evidence_dir)
    return _result(
        "15",
        started,
        status="PASS" if overall_ok and all_pass else "FAIL",
        scenarios=scenarios,
        fixture_preflight=preflight,
        fixture_prepare_s=fixture_prepare_s,
        changed={
            name: scenario.get("changed")
            for name, scenario in scenarios.items()
            if isinstance(scenario, dict)
        },
        restored={
            name: scenario.get("restored")
            for name, scenario in scenarios.items()
            if isinstance(scenario, dict)
        },
        global_invalidation_s=max(application_times, default=10**9),
        total_invalidation_s=sum(application_times),
        clean_revert_s=clean_revert_s,
        evidence_dir=str(evidence_dir),
        evidence_summary=evidence_summary,
    )


def _run_scenario_a(
    repo: Path, descriptor: Gate15FixtureDescriptor, gate_started: float,
    evidence_dir: Path | None = None,
) -> dict[str, Any]:
    """Scenario A: TypeScript paths alias target change."""
    tsconfig = repo / descriptor.mutation_file
    original = descriptor.original_bytes
    created_dirs: list[Path] = []
    try:
        if not _descriptor_is_fresh(repo, descriptor):
            return {"status": "BLOCKED", "error": "Alias descriptor is stale"}
        text = original.decode("utf-8")
        fixture = descriptor.mutation
        alias_old = fixture["alias"]
        original_target = fixture["original_target"]
        changed_target = fixture["changed_target"]
        source = repo / fixture["source"]
        alternative = repo / fixture["alternative"]
        if not isinstance(source, Path) or not isinstance(alternative, Path):
            return {"status": "BLOCKED", "error": "Alias fixture paths are invalid"}
        if not source.is_file():
            return {"status": "BLOCKED", "error": "Alias alternative target is not a file"}
        relationship_tokens = descriptor.relationship_tokens

        # Record before state.
        before = _checked(repo, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "typescript_alias", "before", before)
        _require_descriptor_relationship(before, descriptor, descriptor.original_relationship)
        consumer = repo / fixture["consumer"]
        if not isinstance(consumer, Path) or not _relationship_has_files(
            before, consumer, source, repo=repo
        ):
            return {
                "status": "BLOCKED",
                "error": "Alias consumer does not resolve to original target",
            }

        if alternative.resolve() != source.resolve() and not alternative.exists():
            missing = [parent for parent in alternative.parents if not parent.exists()]
            for directory in reversed(missing):
                directory.mkdir()
                created_dirs.append(directory)
            _write_modified(repo, alternative, source.read_bytes())
        if not alternative.is_file():
            return {"status": "BLOCKED", "error": "Alias alternative target is not a file"}

        alias_pattern = re.compile(
            rf'("{re.escape(alias_old)}"\s*:\s*\[\s*)'
            rf'"{re.escape(original_target)}"(\s*\])'
        )
        new_text, replacements = alias_pattern.subn(
            rf'\1"{changed_target}"\2', text, count=1
        )
        if replacements == 0:
            scalar_pattern = re.compile(
                rf'("{re.escape(alias_old)}"\s*:\s*")'
                rf'{re.escape(original_target)}(")'
            )
            new_text, replacements = scalar_pattern.subn(
                rf'\1{changed_target}\2', text, count=1
            )
        if new_text == text:
            return {"status": "BLOCKED", "error": "Alias mutation anchor not found"}
        _write_modified(repo, tsconfig, new_text.encode("utf-8"))

        changed = _checked(repo, timeout=120, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "typescript_alias", "changed", changed)
        _require_descriptor_relationship(changed, descriptor, descriptor.alternative_relationship)
        if not _relationship_has_files(changed, consumer, alternative, repo=repo):
            return {"status": "FAIL", "error": "Alias consumer did not resolve to changed target"}

        # Independent cache-free cold parity.
        overlay = _freeze_changes(repo)
        restore_started = time.perf_counter()
        _restore(repo)
        restore_mutation_s = round(time.perf_counter() - restore_started, 4)
        restored = _checked(repo, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "typescript_alias", "restored", restored)
        with tempfile.TemporaryDirectory(prefix="br_g15a_cold_") as temporary:
            cold_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
            _apply_overlay(cold_repo, overlay)
            cold = _checked(
                cold_repo, persist=False, timeout=300,
                relationship_tokens=relationship_tokens,
            )
        _persist_gate15_measurement(evidence_dir, "typescript_alias", "cold", cold)
        cold_error: str | None = None
        try:
            _require_descriptor_relationship(cold, descriptor, descriptor.alternative_relationship)
        except ValueError as exc:
            cold_error = str(exc)
        _require_descriptor_relationship(restored, descriptor, descriptor.original_relationship)
        if cold_error is not None or not isinstance(cold.get("relationships"), list):
            return {
                "status": "FAIL", "error": cold_error or "cold parity returned no relationships",
                "before": before, "changed": changed, "cold": cold, "restored": restored,
                "cold_parity_error": cold_error,
            }
        transition = _relationship_transition(before, changed, cold, restored)
        transition["required_prefixes"] = ["edge:"]

        return {
            "status": "PASS"
            if (
                cold_error is None and changed["status"] == "PASS"
                and _restoration_accepted(restored)
            )
            and transition["removed"] and transition["added"]
            and transition["cold_matches_changed"]
            and transition["restored_matches_before"]
            and _has_required_transition(transition)
            else "FAIL",
            "alias": alias_old,
            "original_target": original_target,
            "changed_target": changed_target,
            "consumer": str(consumer),
            "source": source.relative_to(repo).as_posix(),
            "alternative": alternative.relative_to(repo).as_posix(),
            "before": before,
            "changed": changed,
            "cold": cold,
            "restored": restored,
            "relationship_transition": transition,
            "cold_parity_error": cold_error,
            "analysis_invocations": 4,
            "invalidation_s": changed.get("wall_s"),
            "restore_mutation_s": restore_mutation_s,
        }
    finally:
        _restore(repo)
        _cleanup_empty_dirs(created_dirs)
        if tsconfig.read_bytes() != original:
            tsconfig.write_bytes(original)


def _run_scenario_b(
    repo: Path, descriptor: Gate15FixtureDescriptor, gate_started: float,
    evidence_dir: Path | None = None,
) -> dict[str, Any]:
    """Scenario B: Next.js catch-all proxy rewrite destination change."""
    catchall = repo / descriptor.mutation_file
    fixture = descriptor.mutation
    original = catchall.read_bytes()
    try:
        if not _descriptor_is_fresh(repo, descriptor):
            return {"status": "BLOCKED", "error": "Proxy descriptor is stale"}
        relationship_tokens = descriptor.relationship_tokens
        before = _checked(repo, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "nextjs_proxy", "before", before)
        _require_descriptor_relationship(before, descriptor, descriptor.original_relationship)
        old_bytes = fixture["old"].encode("utf-8")
        new_bytes = fixture["new"].encode("utf-8")
        changed_bytes = original.replace(old_bytes, new_bytes, 1)
        if changed_bytes == original:
            return {"status": "BLOCKED", "error": "Proxy mutation anchor not found"}
        parser_before = _proxy_rewrite_signatures(repo, catchall, original)
        parser_after = _proxy_rewrite_signatures(repo, catchall, changed_bytes)
        parser_valid = (
            [(source, destination) for source, destination, _line in parser_before]
            == [('/api/:path*', '/:path*')]
            and [(source, destination) for source, destination, _line in parser_after]
            == [('/api/:path*', '/api-v2/:path*')]
        )
        _write_modified(repo, catchall, changed_bytes)

        changed = _checked(repo, timeout=120, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "nextjs_proxy", "changed", changed)
        _require_descriptor_relationship(changed, descriptor, descriptor.alternative_relationship)

        overlay = _freeze_changes(repo)
        restore_started = time.perf_counter()
        _restore(repo)
        restore_mutation_s = round(time.perf_counter() - restore_started, 4)
        restored = _checked(repo, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "nextjs_proxy", "restored", restored)
        with tempfile.TemporaryDirectory(prefix="br_g15b_cold_") as temporary:
            cold_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
            _apply_overlay(cold_repo, overlay)
            cold = _checked(
                cold_repo, persist=False, timeout=300,
                relationship_tokens=relationship_tokens,
            )
        _persist_gate15_measurement(evidence_dir, "nextjs_proxy", "cold", cold)
        cold_error: str | None = None
        try:
            _require_descriptor_relationship(cold, descriptor, descriptor.alternative_relationship)
        except ValueError as exc:
            cold_error = str(exc)
        _require_descriptor_relationship(restored, descriptor, descriptor.original_relationship)
        if cold_error is not None or not isinstance(cold.get("relationships"), list):
            return {
                "status": "FAIL", "error": cold_error or "cold parity returned no relationships",
                "before": before, "changed": changed, "cold": cold, "restored": restored,
                "cold_parity_error": cold_error,
            }
        transition = _relationship_transition(before, changed, cold, restored)
        transition["required_prefixes"] = ["rewrite:"]

        return {
            "status": "PASS"
            if (
                cold_error is None and changed["status"] == "PASS"
                and _restoration_accepted(restored)
            )
            and parser_valid
            and transition["removed"] and transition["added"]
            and transition["cold_matches_changed"]
            and transition["restored_matches_before"]
            and _has_required_transition(transition)
            else "FAIL",
            "route": catchall.relative_to(repo).as_posix(),
            "mode": str(fixture.get("mode", "dependency")),
            "original_target": "/api/",
            "changed_target": "/api-v2/",
            "proxy_rewrite_validation": {
                "original": parser_before,
                "changed": parser_after,
                "valid": parser_valid,
            },
            "before": before,
            "changed": changed,
            "cold": cold,
            "restored": restored,
            "relationship_transition": transition,
            "cold_parity_error": cold_error,
            "analysis_invocations": 4,
            "invalidation_s": changed.get("wall_s"),
            "restore_mutation_s": restore_mutation_s,
        }
    finally:
        if catchall.read_bytes() != original:
            catchall.write_bytes(original)


def _run_scenario_c(
    repo: Path, descriptor: Gate15FixtureDescriptor, gate_started: float,
    evidence_dir: Path | None = None,
) -> dict[str, Any]:
    """Scenario C: Dockerfile service ownership boundary change."""
    dockerfile = repo / descriptor.mutation_file
    original = dockerfile.read_bytes()
    try:
        if not _descriptor_is_fresh(repo, descriptor):
            return {"status": "BLOCKED", "error": "Dockerfile descriptor is stale"}
        relationship_tokens = descriptor.relationship_tokens
        before = _checked(repo, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "dockerfile", "before", before)
        _require_descriptor_relationship(before, descriptor, descriptor.original_relationship)
        text = original.decode("utf-8-sig")
        # The alternative was selected statically during preflight.  Never
        # execute analysis merely to discover whether a sibling is useful.
        lines = text.splitlines(keepends=True)
        workdir_index = next(
            (
                index for index, line in enumerate(lines)
                if line.strip().upper().startswith("WORKDIR ")
            ),
            None,
        )
        alternative_target = descriptor.mutation.get("alternative_root")
        if workdir_index is None or not alternative_target:
            return {
                "status": "BLOCKED",
                "dockerfile": dockerfile.relative_to(repo).as_posix(),
                "error": "nested Dockerfile has no distinct production-recognized WORKDIR",
            }
        if before.get("status") != "PASS" or not isinstance(before.get("relationships"), list):
            return {
                "status": "FAIL",
                "dockerfile": dockerfile.relative_to(repo).as_posix(),
                "error": "production analysis returned no relationships before mutation",
                "before": before,
            }
        original_roots = {
            item.split("->", 1)[1]
            for item in before["relationships"]
            if item.startswith("docker-root:") and item.startswith(
                f"docker-root:{dockerfile.relative_to(repo).as_posix()}:"
            )
        }
        target = alternative_target
        trial_lines = list(lines)
        newline = "\r\n" if trial_lines[workdir_index].endswith("\r\n") else "\n"
        prefix = trial_lines[workdir_index][:len(trial_lines[workdir_index]) - len(
            trial_lines[workdir_index].lstrip()
        )]
        trial_lines[workdir_index] = f"{prefix}WORKDIR {target}{newline}"
        _write_modified(repo, dockerfile, "".join(trial_lines).encode("utf-8"))
        changed = _checked(repo, timeout=120, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "dockerfile", "changed", changed)
        _require_descriptor_relationship(changed, descriptor, descriptor.alternative_relationship)
        transition = _relationship_transition(before, changed, before, before)
        removed = transition["removed"]
        added = transition["added"]
        boundary_changed = (
            any(item.startswith("docker-root:") for item in removed)
            and any(item.startswith("docker-root:") for item in added)
        )
        if changed["status"] != "PASS" or not boundary_changed:
            return {
                "status": "FAIL",
                "dockerfile": dockerfile.relative_to(repo).as_posix(),
                "error": "Selected Dockerfile alternative produced no verified edge transition",
                "before": before,
                "changed": changed,
            }

        overlay = _freeze_changes(repo)
        restore_started = time.perf_counter()
        _restore(repo)
        restore_mutation_s = round(time.perf_counter() - restore_started, 4)
        restored = _checked(repo, relationship_tokens=relationship_tokens)
        _persist_gate15_measurement(evidence_dir, "dockerfile", "restored", restored)
        with tempfile.TemporaryDirectory(prefix="br_g15c_cold_") as temporary:
            cold_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
            _apply_overlay(cold_repo, overlay)
            cold = _checked(
                cold_repo, persist=False, timeout=300,
                relationship_tokens=relationship_tokens,
            )
        _persist_gate15_measurement(evidence_dir, "dockerfile", "cold", cold)
        cold_error: str | None = None
        try:
            _require_descriptor_relationship(cold, descriptor, descriptor.alternative_relationship)
        except ValueError as exc:
            cold_error = str(exc)
        if not isinstance(restored.get("relationships"), list):
            return {
                "status": "FAIL",
                "dockerfile": dockerfile.relative_to(repo).as_posix(),
                "error": "production analysis returned no relationships after restoration",
                "before": before,
                "changed": changed,
                "cold": cold,
                "restored": restored,
            }
        _require_descriptor_relationship(restored, descriptor, descriptor.original_relationship)
        if cold_error is not None or not isinstance(cold.get("relationships"), list):
            return {
                "status": "FAIL", "error": cold_error or "cold parity returned no relationships",
                "before": before, "changed": changed, "cold": cold, "restored": restored,
                "cold_parity_error": cold_error,
            }
        transition = _relationship_transition(before, changed, cold, restored)
        transition["required_prefixes"] = ["docker-root:"]

        return {
            "status": "PASS"
            if (
                cold_error is None and changed["status"] == "PASS"
                and _restoration_accepted(restored)
            )
            and transition["removed"] and transition["added"]
            and transition["cold_matches_changed"]
            and transition["restored_matches_before"]
            and _has_required_transition(transition)
            else "FAIL",
            "dockerfile": dockerfile.relative_to(repo).as_posix(),
            "original_target": sorted(original_roots),
            "changed_target": target,
            "before": before,
            "changed": changed,
            "cold": cold,
            "restored": restored,
            "relationship_transition": transition,
            "cold_parity_error": cold_error,
            "analysis_invocations": 4,
            "invalidation_s": changed.get("wall_s"),
            "restore_mutation_s": restore_mutation_s,
        }
    finally:
        if dockerfile.read_bytes() != original:
            dockerfile.write_bytes(original)
