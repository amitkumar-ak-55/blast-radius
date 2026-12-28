"""Historical Onyx gate adapters using disposable, restorable mutations."""

from __future__ import annotations

import json
import hashlib
import subprocess
import sys
import time
import shutil
import tempfile
from pathlib import Path
from typing import Any

from blastradius.compact_format import project_blast_radius_compact
from blastradius.server import run_get_blast_radius
from blastradius.python_root_evidence import _discover_dockerfile_roots
from blastradius.snapshot_service import cached_graph_state

from . import release_controls as controls
from .measurements import run_json_process


_MUTATION_JOURNALS: dict[Path, dict[Path, bytes | None]] = {}


def _collect_relationships(repo: Path, graph: Any | None = None) -> list[str]:
    """Collect graph, ownership, rewrite, and Docker root relationships in-process."""
    if graph is None:
        state = cached_graph_state(repo)
        if state is None:
            return []
        graph, _facts, _hashes, _configs = state
    relationships: set[str] = set()
    for source, target, attrs in graph.iter_edges():
        kind = str(attrs.get("kind", attrs.get("edge_type", "edge")))
        relationships.add(f"edge:{source}->{target}:{kind}")
    ownership = getattr(graph, "_ownership_index", None)
    for file, service in sorted(getattr(ownership, "file_service", {}).items()):
        relationships.add(f"ownership:{file}->{service}")
    for root, rewrites in sorted(getattr(ownership, "frontend_rewrites", {}).items()):
        for rewrite, service in rewrites:
            relationships.add(
                f"rewrite:{root}:{rewrite.file}:{rewrite.line}"
                f"->{rewrite.destination}:{service}"
            )
    _evidence, roots, _warnings = _discover_dockerfile_roots(repo)
    for evidence, root in zip(_evidence, roots, strict=False):
        relationships.add(
            f"docker-root:{evidence.source_file}:{evidence.line}->{root}"
        )
    return sorted(relationships)


def _docker_ownership(repo: Path, tokens: tuple[str, ...]) -> set[str]:
    """Verify the selected consumer actually inherits this Dockerfile search root."""
    from blastradius.indexer import parse_python_source
    from blastradius.python_roots import build_contexts

    records = set()
    for consumer in tokens:
        if not consumer.endswith(".py"):
            continue
        path = (repo / consumer).resolve()
        if not path.is_relative_to(repo.resolve()):
            raise ValueError("Docker consumer escapes fixture")
        source = path.read_text(encoding="utf-8-sig")
        facts = parse_python_source(consumer, source, source.splitlines())
        context = build_contexts(repo, {consumer: facts})[consumer]
        records.update(
            f"ownership:{consumer}->{item.root_rel}" for item in context.evidence
            if item.source_file in tokens and item.root_rel in context.search_roots
        )
    return records


def _check(
    repo: Path,
    persist: bool = True,
    timeout: float = 60.0,
    *,
    include_relationships: bool = False,
    relationship_tokens: tuple[str, ...] = (),
) -> dict[str, Any]:
    docker_only_relationships = (
        include_relationships
        and bool(relationship_tokens)
        and any(token.endswith("Dockerfile") for token in relationship_tokens)
    )
    capture_graph = include_relationships and not docker_only_relationships and not persist
    graph_setup = (
        "from blastradius.snapshot_service import ensure_graph_state; "
        f"g,_,_=ensure_graph_state(Path(r'{repo}'), persist_cache={persist}); "
        if include_relationships and not docker_only_relationships and persist else (
            "g=None; " if include_relationships else ""
        )
    )
    if capture_graph:
        # Non-persistent analysis always builds a fresh graph. Observe that exact
        # generation instead of indexing the entire cold fixture twice.
        graph_setup = "graphs=[]; "
    if docker_only_relationships:
        graph_setup += (
            f"import sys; sys.path.insert(0,{str(Path(__file__).resolve().parents[2])!r}); "
            "from benchmarks.onyx_gauntlet.gate_adapters import _docker_ownership; "
        )
    observer = ", on_graph=graphs.append" if capture_graph else ""
    graph_result = "(g,)=graphs; " if capture_graph else ""
    code = (
        "import json,os,time; from pathlib import Path; "
        "from blastradius.diagnostics import start_child_diagnostics; "
        "start_child_diagnostics(os.environ.get('BLASTRADIUS_DIAGNOSTIC_DIR','')); "
        "from blastradius.repo_contract_checks import run_repo_contract_checks; "
        f"{graph_setup}"
        f"t=time.perf_counter(); r=run_repo_contract_checks("
        f"Path(r'{repo}'), persist_cache={persist}{observer}); "
        f"{graph_result}"
        "print(json.dumps({'internal_s':time.perf_counter()-t,'result':r},sort_keys=True))"
    )
    if include_relationships:
        tokens_expr = repr(tuple(relationship_tokens))
        code = code.replace(
            "from blastradius.repo_contract_checks import run_repo_contract_checks; ",
            "from blastradius.repo_contract_checks import run_repo_contract_checks; "
            "from blastradius.python_root_evidence import _discover_dockerfile_roots; ",
        ).replace(
            "print(json.dumps({'internal_s':time.perf_counter()-t,'result':r},sort_keys=True))",
            "rel=set(); tokens=" + tokens_expr + "; "
            "keep=lambda value: not tokens or any(token in value for token in tokens); "
            "docker_mode=any(token.endswith('Dockerfile') for token in tokens); "
            "files=({'__docker_relationship_only__'} if docker_mode else "
            "set(token for token in tokens if not token.startswith('ownership:'))); "
            "docker_data=(_discover_dockerfile_roots(Path(r'" + str(repo) + "')) "
            "if (not tokens or any(token.startswith('docker-root:') or "
            "token.endswith('Dockerfile') for token in tokens)) else ((),(),())); "
            "docker_roots=tuple(docker_data[1]); "
            "rel.update(item for source,target,provenance in ("
            "() if docker_mode else g.iter_file_dependencies("
            "source_files=files or None,target_files=files or None)) "
            "for item in (f'edge:{source}->{target}:{provenance}',) "
            "if (not tokens or any(token in source or token in target for token in tokens)) "
            "and keep(item)); "
            f"rel.update(_docker_ownership(Path({str(repo)!r}),tokens) if docker_mode else ()); "
            "o=getattr(g, '_ownership_index', None) if g is not None else None; "
            "file_services = getattr(o, 'file_service', {}) if o is not None else {}; "
            "rel.update(item for item in (f'ownership:{a}->{b}' for a,b in sorted("
            "file_services.items())) if not docker_mode and keep(item)); "
            "rel.update(item for item in (f'rewrite:{root}:' "
            "f'{getattr(rw, \"file\", \"\")}:{getattr(rw, \"line\", 0)}' "
            "f'->{getattr(rw, \"destination\", \"\")}:{svc}' "
            "for root, rules in sorted((getattr(o, 'frontend_rewrites', {}) "
            "if o is not None else {}).items()) "
            "for rw,svc in rules) if not docker_mode and keep(item)); "
            "ev,roots,_=docker_data; "
            "rel.update(item for item in (f'docker-root:{e.source_file}:{e.line}->{root}' "
            "for e,root in zip(ev,roots) "
            "if any(e.source_file == token for token in tokens "
            "if token.endswith('Dockerfile'))) ); "
            "print(json.dumps({'internal_s':time.perf_counter()-t,'result':r,"
            "'relationships':sorted(rel)},sort_keys=True))",
        )
    return run_json_process([sys.executable, "-c", code], cwd=repo, timeout_s=timeout)


def _breaks(result: dict[str, Any]) -> list[dict[str, Any]]:
    payload = result.get("payload", {}).get("result", {})
    return [
        item for item in payload.get("findings", []) if item.get("status") == "confirmed_break"
    ]


def _semantic_payload(result: dict[str, Any]) -> Any:
    payload = result.get("payload", {})
    if not isinstance(payload, dict):
        return None
    return payload.get("result")


def _restore(repo: Path) -> None:
    from .mutation_log import restore

    if restore(repo.resolve()):
        _MUTATION_JOURNALS.pop(repo.resolve(), None)
        return
    journal = _MUTATION_JOURNALS.pop(repo.resolve(), {})
    for path, original in journal.items():
        if original is None:
            if path.exists():
                path.unlink()
            continue
        path.write_bytes(original)
        if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(original).digest():
            raise OSError(f"mutation restoration hash mismatch: {path}")


def _write_modified(repo: Path, path: Path, data: bytes) -> None:
    root = repo.resolve()
    target = path.resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"mutation outside owned repository: {path}")
    journal = _MUTATION_JOURNALS.setdefault(root, {})
    journal.setdefault(target, target.read_bytes() if target.exists() else None)
    from .mutation_log import record_edit

    record_edit(root, target, journal[target], data)
    target.write_bytes(data)


def _edit(path: Path, old: str, new: str, *, prepend: bool = False) -> None:
    raw = path.read_bytes()
    roots = [parent for parent in path.parents if (parent / ".git").exists()]
    if len(roots) != 1:
        raise ValueError(f"mutation path has no unambiguous repository root: {path}")
    repo = roots[0]
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    if old and old not in text:
        raise ValueError(f"mutation anchor missing: {path}")
    updated = (new + text) if prepend else text.replace(old, new, 1)
    newline = "\r\n" if "\r\n" in text else "\n"
    if newline == "\r\n":
        updated = updated.replace("\r\n", "\n").replace("\n", "\r\n")
    _write_modified(repo, path, (b"\xef\xbb\xbf" if bom else b"") + updated.encode("utf-8"))


def _result(gate: str, started: float, **values: Any) -> dict[str, Any]:
    values.update({"gate": gate, "wall_s": round(time.perf_counter() - started, 4)})
    return values


def gate_integrity(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    containment = False
    try:
        rejected = run_get_blast_radius(
            filepath="../../etc/passwd", modified_lines=[1], repo_path=str(repo)
        )
        containment = bool(rejected.get("error"))
    except (OSError, ValueError, RuntimeError):
        containment = True
    payload = {
        "target": {"file": "a.py", "symbol": "f", "line": 1},
        "total_affected": 41851,
        "truncated": True,
        "affected": [
            {"file": f"synthetic/module_{i:05d}.py", "line": i + 1, "confidence": "direct"}
            for i in range(41851)
        ],
    }
    views: dict[str, Any] = {}
    for view in ("summary", "evidence", "patch"):
        view_started = time.perf_counter()
        views[view] = {
            "payload": project_blast_radius_compact(
                payload, view=view, max_tokens=3500, repo_root=repo
            ),
            "wall_s": round(time.perf_counter() - view_started, 4),
        }
    probes = controls.integrity_probes()
    ok = controls.probes_valid(probes) and containment and all(
        value["payload"].get("truncated") is True and value["wall_s"] < 2.5
        for value in views.values()
    )
    return _result(
        "1",
        started,
        status="PASS" if ok else "FAIL",
        probes=probes,
        containment=containment,
        synthetic_entries=len(payload["affected"]),
        views=views,
    )


def gate_python_change(repo: Path, gate: str) -> dict[str, Any]:
    from .gate_slice import exact_sites

    started = time.perf_counter()
    path = repo / "backend/onyx/utils/datetime.py"
    anchor = "def datetime_to_utc(dt: datetime) -> datetime:"
    try:
        _edit(path, anchor, "def datetime_to_utc(dt: datetime, tz_name: str) -> datetime:")
        warm = _check(repo)
        with tempfile.TemporaryDirectory(prefix="br_gate4_cold_") as temporary:
            cold_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
            cold = _check(cold_repo, persist=False, timeout=300)
        warm_breaks = _breaks(warm)
        cold_breaks = _breaks(cold)
        files = len({str(item.get("file")) for item in warm_breaks})
        parity = [(x.get("file"), x.get("line")) for x in warm_breaks] == [
            (x.get("file"), x.get("line")) for x in cold_breaks
        ]
        semantic_parity = _semantic_payload(warm) == _semantic_payload(cold)
        status = (
            "PASS"
            if warm["status"] == "PASS"
            and cold["status"] == "PASS"
            and parity
            and semantic_parity
            and exact_sites(warm) and exact_sites(cold)
            else "FAIL"
        )
        return _result(
            gate,
            started,
            status=status,
            warm=warm,
            cold=cold,
            breaks=len(warm_breaks),
            files=files,
            parity=parity,
            semantic_parity=semantic_parity,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _result(gate, started, status="FAIL", error=str(exc))
    finally:
        _restore(repo)


def gate_jsx(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    path = repo / "web/src/components/PageSelector.tsx"
    anchor = "onPageChange: (newPage: number) => void;"
    try:
        _edit(path, anchor, anchor + "\n  extraRequired: string;")
        required = _check(repo)
        controls.repair(
            repo, controls.JSX, b"<PageSelector", b'<PageSelector extraRequired="fixed"'
        )
        repaired = _check(repo)
        _restore(repo)
        _edit(path, anchor, anchor + "\n  extraOptional?: string;")
        optional = _check(repo)
        req = len(_breaks(required))
        opt = len(_breaks(optional))
        status = "PASS" if (
            all(map(controls.measured, (required, repaired, optional)))
            and sorted(controls.sites(required)) == sorted(controls.JSX)
            and not _breaks(repaired) and opt == 0
        ) else "FAIL"
        return _result(
            "10",
            started,
            status=status,
            required=required, repaired=repaired,
            optional=optional,
            required_breaks=req,
            optional_breaks=opt,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _result("10", started, status="FAIL", error=str(exc))
    finally:
        _restore(repo)


def gate_http(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    path = repo / "backend/onyx/server/pat/api.py"
    try:
        _edit(path, 'APIRouter(prefix="/user/pats")', 'APIRouter(prefix="/user/pats-v2")')
        warm = _check(repo)
        with tempfile.TemporaryDirectory(prefix="br_gate11_cold_") as temporary:
            cold_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
            cold = _check(cold_repo, persist=False, timeout=300)
        wb = [(x.get("file"), x.get("line")) for x in _breaks(warm)]
        cb = [(x.get("file"), x.get("line")) for x in _breaks(cold)]
        semantic_parity = _semantic_payload(warm) == _semantic_payload(cold)
        controls.repair(repo, controls.HTTP, b"/api/user/pats", b"/api/user/pats-v2")
        # Recheck coordinated frontend/backend edits from an independent empty cache.
        with tempfile.TemporaryDirectory(prefix="br_gate11_repaired_") as temporary:
            fixed_repo = Path(temporary) / "fixture"
            shutil.copytree(repo, fixed_repo, ignore=shutil.ignore_patterns(".blastradius"))
            repaired = _check(fixed_repo, persist=False, timeout=300)
        status = "PASS" if (
            all(map(controls.measured, (warm, cold, repaired))) and not _breaks(repaired)
            and set(controls.HTTP).issubset(wb) and wb == cb and semantic_parity
            and warm["wall_s"] < 30
        ) else "FAIL"
        return _result(
            "11", started, status=status, warm=warm, cold=cold, breaks=wb, repaired=repaired,
            parity=wb == cb, semantic_parity=semantic_parity,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _result("11", started, status="FAIL", error=str(exc))
    finally:
        _restore(repo)


def gate_traps(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    dt = repo / "backend/onyx/utils/datetime.py"
    b64 = repo / "backend/onyx/utils/b64.py"
    page_selector = repo / "web/src/components/PageSelector.tsx"
    pat_modal = repo / "web/src/views/settings/PATModal.tsx"
    traps: dict[str, Any] = {}
    mutations = [
        (
            "defaulted",
            dt,
            "def datetime_to_utc(dt: datetime) -> datetime:",
            'def datetime_to_utc(dt: datetime, tz_name: str = "UTC") -> datetime:',
        ),
        (
            "shadowing",
            b64,
            "",
            "\ndef _shadow_test():\n"
            "    datetime_to_utc = lambda x: x\n"
            "    for datetime_to_utc in [datetime_to_utc]:\n"
            "        return datetime_to_utc(1)\n",
        ),
        (
            "body_only",
            dt,
            "return dt.astimezone(timezone.utc)",
            "res = dt.astimezone(timezone.utc)\n    return res",
        ),
        (
            "typed_tsx_children",
            page_selector,
            "onPageChange: (newPage: number) => void;",
            "onPageChange: (newPage: number) => void;\n  children?: React.ReactNode;",
        ),
        (
            "dynamic_http_method",
            pat_modal,
            'method: "POST"',
            "method: chooseMethod()",
        ),
    ]
    try:
        for name, path, old, new in mutations:
            _edit(path, old, new, prepend=not bool(old))
            measured = _check(repo)
            with tempfile.TemporaryDirectory(prefix="br_gate17_cold_") as temporary:
                cold_repo = Path(temporary) / "fixture"
                shutil.copytree(repo, cold_repo, ignore=shutil.ignore_patterns(".blastradius"))
                cold = _check(cold_repo, persist=False, timeout=300)
            traps[name] = {
                "warm": measured, "cold": cold,
                "wall_s": measured.get("wall_s"),
                "breaks": len(_breaks(measured)),
                "status": measured["status"],
            }
            _restore(repo)
        _edit(
            dt,
            "return dt.astimezone(timezone.utc)",
            "get_window_start(dt)\n    return dt.astimezone(timezone.utc)",
        )
        positive = _check(repo)
        traps["positive_control"] = {
            "warm": positive,
            "wall_s": positive.get("wall_s"),
            "breaks": len(_breaks(positive)),
        }
        ok = controls.traps_valid(traps)
        return _result("17", started, status="PASS" if ok else "FAIL", traps=traps)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return _result("17", started, status="FAIL", error=str(exc), traps=traps)
    finally:
        _restore(repo)


def gate_compact(repo: Path) -> dict[str, Any]:
    started = time.perf_counter()
    code = (
        "import json; from blastradius.server import run_get_blast_radius; "
        f"args=dict(filepath='backend/onyx/utils/datetime.py', modified_lines=[17], "
        f"repo_path=r'{repo}', view='summary')\n"
        "pairs={}\n"
        "for budget in (3500,20000):\n"
        "  f=run_get_blast_radius(**args,max_tokens=budget,output_profile='full')\n"
        "  c=run_get_blast_radius(**args,max_tokens=budget,output_profile='compact')\n"
        "  pairs[str(budget)]={'full':f,'compact':c}\n"
        "print(json.dumps(pairs))"
    )
    measured = run_json_process([sys.executable, "-c", code], cwd=repo, timeout_s=300)
    payload = measured.get("payload", {})
    pairs = payload if isinstance(payload, dict) else {}
    comparison: dict[str, Any] = {}
    request_identity = {
        "filepath": "backend/onyx/utils/datetime.py",
        "modified_lines": [17],
        "change_type": "signature",
        "mutation_kind": "breaking_change",
        "view": "summary",
    }
    for budget in ("3500", "20000"):
        pair = pairs.get(budget, {})
        full = pair.get("full", {}) if isinstance(pair, dict) else {}
        compact = pair.get("compact", {}) if isinstance(pair, dict) else {}
        full_bytes = len(
            json.dumps(full, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8")
        )
        compact_bytes = len(
            json.dumps(compact, sort_keys=True, separators=(",", ":"),
                       ensure_ascii=False).encode("utf-8")
        )
        comparison[budget] = {
            "full_bytes": full_bytes,
            "compact_bytes": compact_bytes,
            "reduction": (full_bytes - compact_bytes) * 100 / full_bytes
            if full_bytes else 0.0,
            "same_totals": (
                full.get("total_affected") == compact.get("total_affected")
                and full.get("target", request_identity["filepath"])
                == compact.get("target", request_identity["filepath"])
            ),
            "same_request": request_identity == {
                key: full.get(key, request_identity[key]) for key in request_identity
            } == {
                key: compact.get(key, request_identity[key]) for key in request_identity
            },
            "full": full,
            "compact": compact,
        }
    pair_20000 = comparison.get("20000", {})
    pair_3500 = comparison.get("3500", {})
    compact_20000 = pair_20000.get("compact", {}) if isinstance(pair_20000, dict) else {}
    full_bytes = int(pair_20000.get("full_bytes", 0))
    compact_bytes = int(pair_20000.get("compact_bytes", 0))
    reduction = float(pair_20000.get("reduction", 0.0))
    same_totals_20000 = bool(pair_20000.get("same_totals", False))
    same_totals_3500 = bool(pair_3500.get("same_totals", False))

    def _semantically_valid(budget: str) -> tuple[bool, dict[str, bool]]:
        """Reject empty or minimum-envelope results that discard mandatory semantics.

        Requires equivalent request identity (target, modified_lines, budget),
        preserved total_affected, consistent truncation, and presence of the
        semantic observation fields that production exposes.
        """
        pair = comparison.get(budget, {})
        compact = pair.get("compact", {}) if isinstance(pair, dict) else {}
        full = pair.get("full", {}) if isinstance(pair, dict) else {}
        checks: dict[str, bool] = {}

        def require(name: str, condition: bool) -> bool:
            checks[name] = condition
            return condition

        if not require("no_errors", not compact.get("error") and not full.get("error")):
            return False, checks
        if not require("nonempty_payloads", bool(compact) and bool(full)):
            return False, checks
        if not require(
            "totals_present",
            compact.get("total_affected") is not None and full.get("total_affected") is not None,
        ):
            return False, checks
        if not require(
            "same_total_affected",
            compact.get("total_affected") == full.get("total_affected"),
        ):
            return False, checks
        if not require(
            "same_target",
            full.get("target", request_identity["filepath"])
            == compact.get("target", request_identity["filepath"])
            == request_identity["filepath"],
        ):
            return False, checks
        if not require("same_request", bool(pair.get("same_request"))):
            return False, checks
        for field in ("filepath", "modified_lines", "view", "max_tokens"):
            if field in full or field in compact:
                if not require(f"same_{field}", full.get(field) == compact.get(field)):
                    return False, checks
        if not require(
            "truncated_present",
            compact.get("truncated") is not None and full.get("truncated") is not None,
        ):
            return False, checks
        # Summary views intentionally carry grouped sites rather than the
        # evidence view's risk/confidence/evidence envelope.  Validate the
        # authoritative shape for the requested view instead of inventing
        # fields that summary does not promise.
        if not require("compact_sites_schema", isinstance(compact.get("sites_by_file"), dict)):
            return False, checks
        full_has_sites = isinstance(full.get("sites_by_file"), dict)
        full_has_affected = isinstance(full.get("affected"), list)
        full_recovery = (
            full.get("truncated") is True and isinstance(full.get("recovery_hint"), str)
            and bool(full.get("recovery_hint"))
        )
        if not require("full_schema", full_has_sites or full_has_affected or full_recovery):
            return False, checks
        if int(full.get("total_affected", 0)) > 0 and not compact["sites_by_file"]:
            # At 3,500 tokens the budget fitter may retain only the recovery
            # envelope.  It is useful when it explicitly signals truncation
            # and retained omission count; an empty unmarked payload is invalid.
            if not require(
                "compact_recovery_envelope",
                compact.get("truncated") is True
                and isinstance(compact.get("omitted_direct_sites"), int)
                and compact.get("omitted_direct_sites", -1) >= 0,
            ):
                return False, checks
        else:
            checks["compact_recovery_envelope"] = True
        if not require(
            "full_risk_evidence",
            full.get("risk_score") is not None
            and full.get("risk_level") is not None
            and full.get("risk_heuristic") is not None
            and isinstance(full.get("omitted_direct_sites"), int),
        ):
            return False, checks
        if not require(
            "compact_risk_or_recovery_evidence",
            compact.get("risk_heuristic") is not None
            or compact.get("risk_score") is not None
            or (
                compact.get("truncated") is True
                and isinstance(compact.get("omitted_direct_sites"), int)
            ),
        ):
            return False, checks
        return True, checks

    # The 15% reduction requirement applies only to the valid 20,000-token
    # historical comparison.  The 3,500-token comparison is measured and
    # semantically validated (same totals, no error, not an empty envelope) but
    # carries no mandatory reduction threshold: at a tight token budget the full
    # profile collapses to a minimum envelope while compact retains site detail,
    # so compact can legitimately be larger.
    valid_20000_semantic, predicates_20000 = _semantically_valid("20000")
    valid_3500_semantic, predicates_3500 = _semantically_valid("3500")
    valid_20000 = same_totals_20000 and reduction >= 15 and valid_20000_semantic
    valid_3500 = same_totals_3500 and valid_3500_semantic
    valid_pairs = valid_20000 and valid_3500
    from blastradius.compact_format import project_blast_radius_compact

    recall_affected = [
        {
            "file": f"synthetic/consumer_{index:03d}.py",
            "line": 2,
            "confidence": "direct",
            "kind": "call",
        }
        for index in range(301)
    ]
    recall_full = {
        "affected": recall_affected,
        "target": "synthetic/producer.py",
        "total_affected": 301,
        "truncated": False,
    }
    recall_compact = project_blast_radius_compact(
        recall_full, max_tokens=20_000, view="summary"
    )
    recall_files = {item["file"] for item in recall_affected}
    compact_recall_files = set(recall_compact.get("sites_by_file", {}))
    recall_301 = {
        "expected": len(recall_files),
        "observed": len(compact_recall_files),
        "complete": recall_files == compact_recall_files,
    }
    formatting_payload = {
        "affected": [
            {
                "file": f"synthetic/module_{index:05d}.py",
                "line": index + 1,
                "confidence": "direct",
                "kind": "call",
            }
            for index in range(41_851)
        ],
        "target": "synthetic/producer.py",
        "total_affected": 41_851,
        "truncated": False,
    }
    formatting_timings: dict[str, float] = {}
    for view in ("summary", "evidence", "patch"):
        view_started = time.perf_counter()
        project_blast_radius_compact(
            formatting_payload, max_tokens=20_000, view=view, repo_root=repo
        )
        formatting_timings[view] = round(time.perf_counter() - view_started, 4)
    formatting_valid = all(value < 2.5 for value in formatting_timings.values())
    return _result(
        "13",
        started,
        status="PASS"
        if measured["status"] == "PASS" and valid_pairs
        else "FAIL",
        full_bytes=full_bytes,
        compact_bytes=compact_bytes,
        reduction=reduction,
        budget_3500_full_bytes=int(pair_3500.get("full_bytes", 0)),
        budget_3500_compact_bytes=int(pair_3500.get("compact_bytes", 0)),
        budget_3500_reduction=float(pair_3500.get("reduction", 0.0)),
        truncated=compact_20000.get("truncated"),
        same_totals=same_totals_20000,
        valid_20000=valid_20000,
        valid_3500=valid_3500,
        validation_predicates={"3500": predicates_3500, "20000": predicates_20000},
        request_identity=request_identity,
        recall_301=recall_301,
        formatting_timings=formatting_timings,
        formatting_valid=formatting_valid,
        comparisons={
            budget: {key: value for key, value in item.items() if key not in {"full", "compact"}}
            for budget, item in comparison.items()
        },
    )
