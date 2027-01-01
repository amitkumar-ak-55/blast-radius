"""Compact projection serializers for get_blast_radius, get_symbol_context, and verify."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from blastradius.patch_windows import build_repo_adaptive_windows
from blastradius.compact_budget import fit_compact_budget
from blastradius.site_groups import SiteRecord, group_python_call_sites

_BLAST_SAFETY_KEYS: tuple[str, ...] = (
    "stale_files",
    "boundary_violations",
    "blind_spots",
    "warnings",
    "test_files",
    "layer_2_modules",
)


def _read_contained_bytes(repo_root: Path | None, rel_file: str) -> bytes | None:
    if repo_root is None:
        return None
    try:
        root_resolved = repo_root.resolve()
        cand = (repo_root / rel_file).resolve()
        if not cand.is_relative_to(root_resolved) or not cand.is_file():
            return None
        return cand.read_bytes()
    except OSError:
        return None


def _collect_sites_by_file(
    full_res: dict[str, Any],
    affected_objs: list[Any] | None,
    *,
    summary_only: bool = False,
) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Group occurrence sites directly under repo-relative file paths."""
    sites_by_file: dict[str, list[dict[str, Any]]] = {}
    seen: set[tuple[str, int, int | None, int | None, str, str]] = set()
    has_cols = False

    def _add(
        rel: str,
        line: int,
        conf: Any,
        kind: str,
        fn: str,
        s_col: int | None = None,
        e_col: int | None = None,
    ) -> None:
        nonlocal has_cols
        if summary_only:
            sum_key = (rel, line, None, None, "", str(conf))
            if sum_key in seen:
                return
            seen.add(sum_key)
            sites_by_file.setdefault(rel, []).append({"conf": conf, "line": line})
            return
        if s_col is not None:
            has_cols = True
        key = (rel, line, s_col, e_col, kind, fn)
        if key in seen:
            return
        seen.add(key)
        item: dict[str, Any] = {"conf": conf, "kind": kind, "line": line}
        if s_col is not None:
            item["start"] = s_col
        if e_col is not None:
            item["end"] = e_col
        if fn:
            item["symbol"] = fn
        sites_by_file.setdefault(rel, []).append(item)

    if affected_objs is not None:
        packed = {
            (e.get("file"), e.get("line"), e.get("function"))
            for e in full_res.get("affected", [])
            if isinstance(e, dict)
        }
        for obj in affected_objs:
            if (obj.file, obj.line, obj.function) not in packed:
                continue
            fn = obj.function or ""
            raw_sites = getattr(obj, "sites", None) or []
            if not raw_sites:
                _add(obj.file, obj.line, obj.confidence, obj.edge_type or "call", fn)
                continue
            for site in raw_sites:
                _add(
                    site.file,
                    site.line,
                    site.confidence,
                    site.edge_type,
                    fn,
                    getattr(site, "start_col", None),
                    getattr(site, "end_col", None),
                )
    else:
        for entry in full_res.get("affected", []):
            if not isinstance(entry, dict):
                continue
            base_file = str(entry.get("file", ""))
            fn = str(entry.get("function") or "")
            raw_sites = entry.get("sites")
            if isinstance(raw_sites, list) and raw_sites:
                for site in raw_sites:
                    if isinstance(site, dict):
                        _add(
                            str(site.get("file", base_file)),
                            int(site.get("line") or entry.get("line") or 0),
                            site.get("confidence", entry.get("confidence")),
                            str(site.get("edge_type", "call")),
                            fn,
                            site.get("start_col"),
                            site.get("end_col"),
                        )
            else:
                _add(base_file, int(entry.get("line", 0)), entry.get("confidence"), "call", fn)

    for rel in sites_by_file:
        sites_by_file[rel].sort(
            key=lambda s: (
                s["line"],
                s.get("start", -1),
                s.get("end", -1),
                s.get("kind", ""),
                s["conf"],
            )
        )
    return {f: sites_by_file[f] for f in sorted(sites_by_file)}, has_cols


def project_blast_radius_compact(
    full_res: dict[str, Any],
    *,
    affected_objs: list[Any] | None = None,
    repo_root: Path | None = None,
    view: Literal["summary", "evidence", "patch", "plan"] = "summary",
    include_windows: bool = True,
    grouping: Literal["ungrouped", "grouped"] = "grouped",
    max_tokens: int = 3500,
    patch_budget: int | None = None,
    profile: Literal["full", "core"] = "full",
) -> dict[str, Any]:
    """Project a full blast-radius response into a compact, weak-model-safe schema."""
    if full_res.get("ambiguous"):
        amb_out: dict[str, Any] = {
            "ambiguous": True,
            "candidates": full_res.get("candidates", []),
            "symbol": full_res.get("symbol", ""),
            "truncated": bool(full_res.get("truncated", False)),
        }
        if full_res.get("hint"):
            amb_out["hint"] = full_res["hint"]
        return amb_out
    if "error" in full_res and not full_res.get("affected"):
        err: dict[str, Any] = {
            "error": full_res["error"],
            "total_affected": int(full_res.get("total_affected", 0)),
            "truncated": bool(full_res.get("truncated", False)),
            "risk_status": full_res.get("risk_status", "unavailable"),
            "risk_level": full_res.get("risk_level"),
            "risk_score": full_res.get("risk_score"),
        }
        return err

    if view == "plan" and isinstance(full_res.get("plan"), dict):
        source_defs = full_res.get("source_definitions") or []
        scan_sum = full_res["plan"].get("scan_summary") or {}
        direct_complete = bool(
            full_res.get(
                "direct_callers_complete",
                scan_sum.get(
                    "direct_callers_complete",
                    not bool(full_res.get("truncated", False)),
                ),
            )
        )
        overflow_omitted = int(
            full_res.get("overflow_omitted_count", scan_sum.get("overflow_omitted_count", 0))
        )
        plan_out: dict[str, Any] = {
            "view": "plan",
            "plan": full_res["plan"],
            "total_affected": int(full_res.get("total_affected", 0)),
            "direct_callers_complete": direct_complete,
            "overflow_omitted_count": overflow_omitted,
            "truncated": bool(full_res.get("truncated", False)),
        }
        if isinstance(full_res.get("target"), dict):
            plan_out["target"] = full_res["target"]
        if source_defs:
            plan_out["source"] = [
                {"file": d.get("file"), "line": d.get("line_start"), "name": d.get("name")}
                for d in source_defs
                if isinstance(d, dict)
            ]
        for opt in (
            "omitted_direct_sites",
            "migration_advisory",
            "recovery_hint",
            "contracts",
            "blind_spots",
            "boundary_violations",
            "test_files",
            "warnings",
            "stale_files",
        ):
            val = full_res.get(opt)
            if opt == "contracts" and isinstance(val, list):
                capped_contracts: list[dict[str, Any]] = []
                for c in val:
                    if not isinstance(c, dict):
                        continue
                    sites_val = c.get("sites")
                    if isinstance(sites_val, list) and len(sites_val) > 5:
                        c_copy = dict(c)
                        c_copy["total_sites"] = len(sites_val)
                        c_copy["sites"] = sites_val[:5]
                        capped_contracts.append(c_copy)
                    else:
                        capped_contracts.append(c)
                if capped_contracts:
                    plan_out["contracts"] = capped_contracts
            elif opt == "test_files" and isinstance(val, list):
                plan_out["test_files"] = val[:8]
            elif val or opt in ("test_files", "blind_spots"):
                plan_out[opt] = val
        if full_res.get("risk_score") is not None:
            plan_out["risk_level"] = full_res.get("risk_level")
            plan_out["risk_score"] = full_res.get("risk_score")
        return plan_out

    sites_by_file, has_cols = _collect_sites_by_file(
        full_res, affected_objs, summary_only=(view == "summary")
    )
    source_defs = full_res.get("source_definitions") or []
    target_names = tuple(
        sorted({str(d["name"]) for d in source_defs if isinstance(d, dict) and d.get("name")})
    )

    out: dict[str, Any] = {
        "sites_by_file": sites_by_file,
        "total_affected": int(full_res.get("total_affected", 0)),
        "truncated": bool(full_res.get("truncated", False)),
    }
    if has_cols:
        out["col_encoding"] = "utf8_bytes"
    if view != "summary" and source_defs:
        out["source"] = [
            {"file": d.get("file"), "line": d.get("line_start"), "name": d.get("name")}
            for d in source_defs
            if isinstance(d, dict)
        ]
    if full_res.get("risk_score") is not None or full_res.get("risk_heuristic"):
        out["risk_heuristic"] = True
    if view == "evidence" and full_res.get("risk_score") is not None:
        out["risk"] = {
            "heuristic": True,
            "level": full_res.get("risk_level"),
            "score": full_res.get("risk_score"),
        }
    for opt in (
        "omitted_direct_sites",
        "migration_advisory",
        "recovery_hint",
        "contracts",
    ):
        if full_res.get(opt):
            out[opt] = int(full_res[opt]) if opt == "omitted_direct_sites" else full_res[opt]

    for skey in _BLAST_SAFETY_KEYS:
        val = full_res.get(skey)
        if not val:
            if skey in ("test_files", "blind_spots"):
                out[skey] = []
            continue
        if skey == "test_files":
            out["test_files"] = [
                {"conf": t.get("confidence"), "file": t.get("file")}
                for t in val
                if isinstance(t, dict)
            ]
        else:
            out[skey] = val

    if view == "evidence" and grouping == "grouped" and repo_root is not None:
        py_files = [f for f in sites_by_file if f.endswith(".py")]
        file_sources = {
            f: raw
            for f in py_files
            if (repo_root / f).is_file()
            and (raw := _read_contained_bytes(repo_root, f)) is not None
        }
        resolved_sites = [
            SiteRecord(
                file=rel,
                line=s["line"],
                start_col=s.get("start"),
                end_col=s.get("end"),
                confidence=s["conf"],
                edge_type=s["kind"],
                target_names=target_names,
            )
            for rel, slist in sites_by_file.items()
            if rel in file_sources
            for s in slist
            if s["conf"] != "name-match-only"
        ]
        grouped = group_python_call_sites(file_sources, resolved_sites, grouping=grouping)
        if grouped["groups"]:
            out["groups"] = grouped["groups"]
        if grouped["exceptions"]:
            out["exceptions"] = grouped["exceptions"]

    if view == "patch" and include_windows and repo_root is not None:
        confirmed_lines = {
            rel: [s["line"] for s in slist if s["conf"] != "name-match-only"]
            for rel, slist in sites_by_file.items()
        }
        confirmed_lines = {rel: lns for rel, lns in confirmed_lines.items() if lns}
        windows_by_file, site_meta, omitted = build_repo_adaptive_windows(
            repo_root, confirmed_lines
        )
        if windows_by_file:
            out["windows_by_file"] = windows_by_file
        out["windows_omitted"] = omitted
        for rel, slist in sites_by_file.items():
            for site in slist:
                meta = site_meta.get((rel, site["line"]))
                if meta and not meta.get("anchor_unique", True):
                    for mkey in ("anchor_unique", "anchor_omitted_reason"):
                        if mkey in meta:
                            site[mkey] = meta[mkey]

    if view == "patch" and patch_budget is not None:
        patch_fields: dict[str, Any] = {
            key: out[key] for key in ("windows_by_file", "windows_omitted") if key in out
        }
        bounded_patch = fit_compact_budget(
            {"sites_by_file": {}, **patch_fields}, patch_budget, profile, ()
        )
        bounded_patch.pop("sites_by_file", None)
        for key in ("windows_by_file", "windows_omitted"):
            out.pop(key, None)
        out.update(bounded_patch)
    return fit_compact_budget(out, max_tokens, profile, _BLAST_SAFETY_KEYS)


def project_symbol_context_compact(full_res: dict[str, Any]) -> dict[str, Any]:
    """Project get_symbol_context into compact file-grouped form without caller duplication."""
    if "error" in full_res and not full_res.get("definitions"):
        return {"error": full_res["error"], "symbol": full_res.get("symbol", ""),
                "truncated": bool(full_res.get("truncated", False))}

    defs_out = [
        {k: v for k, v in d.items() if v not in ("", [], {}, None, False) and k != "docstring"}
        for d in full_res.get("definitions", [])
        if isinstance(d, dict)
    ]

    callers_by_file: dict[str, list[dict[str, Any]]] = {}
    for c in full_res.get("callers", []):
        if not isinstance(c, dict):
            continue
        f = str(c.get("file", ""))
        entry: dict[str, Any] = {"conf": c.get("confidence"), "line": c.get("line")}
        if c.get("edge_type"):
            entry["kind"] = c["edge_type"]
        if c.get("enclosing_function") or c.get("function"):
            entry["symbol"] = c.get("enclosing_function") or c.get("function")
        callers_by_file.setdefault(f, []).append(entry)
    for f in callers_by_file:
        callers_by_file[f].sort(key=lambda x: (x["line"], x.get("kind", "")))

    out: dict[str, Any] = {
        "callers_by_file": {f: callers_by_file[f] for f in sorted(callers_by_file)},
        "definitions": defs_out,
        "symbol": full_res.get("symbol", ""),
        "total_callers": int(full_res.get("total_callers", 0)),
        "truncated": bool(full_res.get("truncated", False)),
    }
    for opt in ("ambiguous", "truncated", "warnings"):
        if full_res.get(opt):
            out[opt] = full_res[opt] if opt == "warnings" else True
    return out


def project_verify_compact(full_res: dict[str, Any]) -> dict[str, Any]:
    """Project verify_edit_impact into compact form grouping repeated skip reasons."""
    out: dict[str, Any] = {
        "baseline_status": full_res.get("baseline_status", "unavailable"),
        "typecheck_status": full_res.get("typecheck_status", "skipped"),
        "truncated": bool(full_res.get("truncated", False)),
    }
    skipped_by_reason: dict[str, list[str]] = {}
    for item in full_res.get("typecheck_skipped_scope", []):
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason", "skipped"))
        paths = [str(p) for p in item.get("paths", [])]
        skipped_by_reason.setdefault(reason, []).extend(paths)
    if skipped_by_reason:
        out["skipped_by_reason"] = {
            r: sorted(set(ps)) for r, ps in sorted(skipped_by_reason.items())
        }

    for key in (
        "checks_summary",
        "applicable",
        "checked_scope_count",
        "unknown_scope_count",
        "actual_changed_files",
        "contract_checks",
        "file_recall",
        "file_precision",
        "test_recall",
        "hit_files",
        "missed_files",
        "missed_test_files",
        "typecheck_diagnostics",
        "typecheck_outside_prediction_errors",
        "stale_files",
        "warnings",
        "error",
    ):
        val = full_res.get(key)
        if val not in (None, [], {}, ""):
            out[key] = val
    if full_res.get("truncated"):
        out["truncated"] = True
    return out
