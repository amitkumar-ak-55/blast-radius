"""Pure counterexample checkers for HTTP routes, Python signatures, and TSX/JSX props."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from blastradius.http_wrapper_trace import TracedHttpCall
from blastradius.indexer import ContractEndpoint
from blastradius.jsx_contract_checks import check_jsx_prop_contracts
from blastradius.service_ownership import (
    FrontendCall,
    OwnershipIndex,
    corroborated_service_for_request,
    match_http_service_ownership,
)

ContractStatus = Literal["compatible", "confirmed_break", "indeterminate"]
_PARAM_SEG_RE = re.compile(r"\$\{[^}]+\}|\{[^}]+\}|:[A-Za-z_][A-Za-z0-9_]*")

__all__ = [
    "ContractFinding",
    "ContractStatus",
    "check_http_contract_diffs",
    "check_jsx_prop_contracts",
    "check_python_signature_contracts",
    "summarize_contract_findings",
]


@dataclass(frozen=True)
class ContractFinding:
    """One verified, broken, or indeterminate cross-boundary contract check."""

    kind: str
    status: ContractStatus
    file: str
    line: int
    reason: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence": self.evidence,
            "file": self.file,
            "kind": self.kind,
            "line": self.line,
            "reason": self.reason,
            "status": self.status,
        }


def summarize_contract_findings(
    findings: list[ContractFinding], unknown_scope_count: int = 0
) -> dict[str, Any]:
    """Aggregate findings into a mixed-scope summary without collapsing unknowns."""
    sorted_f = sorted(findings, key=lambda f: (f.file, f.line, f.kind, f.status))
    has_break = any(f.status == "confirmed_break" for f in sorted_f)
    total_unknown = unknown_scope_count + sum(1 for f in sorted_f if f.status == "indeterminate")
    checked = sum(1 for f in sorted_f if f.status != "indeterminate")
    overall = "compatible" if checked else "not_applicable"
    if total_unknown:
        overall = "indeterminate"
    if has_break:
        overall = "confirmed_break"
    return {
        "applicable": bool(checked or sorted_f),
        "checks_summary": {
            "contract_checks": {"compatible": "passed", "confirmed_break": "failed"}.get(
                overall, overall
            ),
            "diff_containment": "skipped",
            "typecheck": "skipped",
            "tests": "skipped",
            "change_classification": "skipped",
        },
        "checked_scope_count": checked,
        "findings": [f.to_dict() for f in sorted_f],
        "overall_status": overall,
        "unknown_scope_count": total_unknown,
    }


@dataclass(frozen=True)
class _PySig:
    posonly: tuple[str, ...]
    pos_or_kw: tuple[str, ...]
    kwonly: tuple[str, ...]
    required_pos: int
    required_kwonly: frozenset[str]


def _extract_py_sigs(source: str) -> tuple[dict[str, _PySig], dict[str, str]]:
    sigs: dict[str, _PySig] = {}
    inelig: dict[str, str] = {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return sigs, inelig
    seen: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        name = node.name
        if name in seen:
            inelig[name] = "multiple_definitions"
            sigs.pop(name, None)
            continue
        seen.add(name)
        if node.decorator_list:
            inelig[name] = "decorated_function"
            continue
        args = node.args
        if args.vararg is not None or args.kwarg is not None:
            inelig[name] = "variadic_signature"
            continue
        posonly = tuple(a.arg for a in args.posonlyargs)
        pos_or_kw = tuple(a.arg for a in args.args)
        kwonly = tuple(a.arg for a in args.kwonlyargs)
        req_pos = len(posonly) + len(pos_or_kw) - len(args.defaults)
        req_kw = frozenset(
            kw.arg for kw, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None
        )
        sigs[name] = _PySig(posonly, pos_or_kw, kwonly, req_pos, req_kw)
    return sigs, inelig


def _binds_cleanly(sig: _PySig, pos_count: int, kw_names: tuple[str, ...]) -> tuple[bool, str]:
    total_pos = len(sig.posonly) + len(sig.pos_or_kw)
    if pos_count > total_pos:
        return False, f"too many positional args ({pos_count} > {total_pos})"
    all_pos = sig.posonly + sig.pos_or_kw
    bound: set[str] = {all_pos[i] for i in range(pos_count)}
    allowed_kw = set(sig.pos_or_kw) | set(sig.kwonly)
    for kw in kw_names:
        if kw not in allowed_kw:
            return False, f"unexpected keyword argument {kw!r}"
        if kw in bound:
            return False, f"duplicate argument {kw!r}"
        bound.add(kw)
    for idx in range(sig.required_pos):
        if all_pos[idx] not in bound:
            return False, f"missing required argument {all_pos[idx]!r}"
    for kw in sorted(sig.required_kwonly):
        if kw not in bound:
            return False, f"missing required keyword-only argument {kw!r}"
    return True, ""


def _has_unsafe_binding(tree: ast.Module, local_name: str) -> str | None:
    imp_count = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imp_count += sum(
                1 for a in node.names if (a.asname or a.name.split(".")[0]) == local_name
            )
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == local_name:
                return "shadowed_by_definition"
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                a.arg == local_name
                for a in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
            ):
                return "shadowed_by_parameter"
        elif isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == local_name for t in node.targets
        ):
            return "rebound_name"
        elif (
            isinstance(node, ast.AugAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == local_name
        ):
            return "rebound_name"
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == local_name
            and node.value is not None
        ):
            return "rebound_name"
    if imp_count > 1:
        return "multiple_imports"
    for stmt in tree.body:
        if isinstance(stmt, (ast.If, ast.Try, ast.With)):
            for sub in ast.walk(stmt):
                if isinstance(sub, (ast.Import, ast.ImportFrom)) and any(
                    (a.asname or a.name.split(".")[0]) == local_name for a in sub.names
                ):
                    return "conditional_import"
    return None


def _target_names(node: ast.AST) -> set[str]:
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, (ast.Tuple, ast.List)):
        out: set[str] = set()
        for elt in node.elts:
            out.update(_target_names(elt))
        return out
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    return set()


def _iter_scoped_calls(
    node: ast.AST, local_scope: frozenset[str], out: list[ast.Call]
) -> None:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id not in local_scope:
            out.append(node)
        else:
            _iter_scoped_calls(node.func, local_scope, out)
        for a in node.args:
            _iter_scoped_calls(a, local_scope, out)
        for kw in node.keywords:
            _iter_scoped_calls(kw.value, local_scope, out)
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        fn_scope = set(local_scope)
        for p_arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            fn_scope.add(p_arg.arg)
        if node.args.vararg:
            fn_scope.add(node.args.vararg.arg)
        if node.args.kwarg:
            fn_scope.add(node.args.kwarg.arg)
        for stmt in node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                fn_scope.add(stmt.name)
            elif isinstance(stmt, ast.NamedExpr):
                fn_scope.add(stmt.target.id)
        frozen = frozenset(fn_scope)
        for stmt in node.body:
            _iter_scoped_calls(stmt, frozen, out)
        return
    if isinstance(node, ast.Lambda):
        lam_scope = set(local_scope)
        for p_arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            lam_scope.add(p_arg.arg)
        if node.args.vararg:
            lam_scope.add(node.args.vararg.arg)
        if node.args.kwarg:
            lam_scope.add(node.args.kwarg.arg)
        _iter_scoped_calls(node.body, frozenset(lam_scope), out)
        return
    if isinstance(node, (ast.For, ast.AsyncFor)):
        _iter_scoped_calls(node.iter, local_scope, out)
        for_scope = local_scope | _target_names(node.target)
        for stmt in (*node.body, *node.orelse):
            _iter_scoped_calls(stmt, for_scope, out)
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        comp_scope = set(local_scope)
        for gen in node.generators:
            _iter_scoped_calls(gen.iter, frozenset(comp_scope), out)
            comp_scope.update(_target_names(gen.target))
            for if_n in gen.ifs:
                _iter_scoped_calls(if_n, frozenset(comp_scope), out)
        for ch in ast.iter_child_nodes(node):
            if ch not in node.generators:
                _iter_scoped_calls(ch, frozenset(comp_scope), out)
        return
    if isinstance(node, (ast.With, ast.AsyncWith)):
        w_scope = set(local_scope)
        for item in node.items:
            _iter_scoped_calls(item.context_expr, local_scope, out)
            if item.optional_vars is not None:
                w_scope.update(_target_names(item.optional_vars))
        for stmt in node.body:
            _iter_scoped_calls(stmt, frozenset(w_scope), out)
        return
    if isinstance(node, ast.ExceptHandler):
        ex_scope = local_scope | ({node.name} if node.name else set())
        for stmt in node.body:
            _iter_scoped_calls(stmt, ex_scope, out)
        return
    for ch in ast.iter_child_nodes(node):
        _iter_scoped_calls(ch, local_scope, out)


def check_python_signature_contracts(
    producer_file: str,
    old_src: str,
    new_src: str,
    consumer_sources: dict[str, str],
    imported_module_aliases: dict[str, dict[str, tuple[str, str]]],
) -> list[ContractFinding]:
    """Compare pre/post Python standalone signatures against stable-binding calls."""
    old_sigs, old_inelig = _extract_py_sigs(old_src)
    new_sigs, new_inelig = _extract_py_sigs(new_src)
    findings: list[ContractFinding] = []
    for cfile, csrc in sorted(consumer_sources.items()):
        matching = {
            loc: orig
            for loc, (tgt, orig) in imported_module_aliases.get(cfile, {}).items()
            if tgt == producer_file
        }
        if not matching:
            continue
        try:
            tree = ast.parse(csrc)
        except SyntaxError:
            continue
        unsafe = {loc: _has_unsafe_binding(tree, loc) for loc in matching}
        calls: list[ast.Call] = []
        _iter_scoped_calls(tree, frozenset(), calls)
        for node in calls:
            if not isinstance(node.func, ast.Name):
                continue
            if (loc := node.func.id) not in matching:
                continue
            orig, ln = matching[loc], getattr(node, "lineno", 0)
            ev = {"function": orig, "producer_file": producer_file}
            if unsafe[loc] is not None:
                rsn = unsafe[loc] or "unsafe_binding"
                findings.append(
                    ContractFinding("python_signature", "indeterminate", cfile, ln, rsn, ev)
                )
            elif orig in old_inelig or orig in new_inelig:
                rsn = new_inelig.get(orig) or old_inelig.get(orig) or "ineligible_producer"
                findings.append(
                    ContractFinding("python_signature", "indeterminate", cfile, ln, rsn, ev)
                )
            elif orig not in old_sigs:
                continue
            elif orig not in new_sigs:
                if orig in new_inelig:
                    findings.append(
                        ContractFinding(
                            "python_signature", "indeterminate", cfile, ln, new_inelig[orig], ev
                        )
                    )
                elif any(isinstance(a, ast.Starred) for a in node.args) or any(
                    k.arg is None for k in node.keywords
                ):
                    findings.append(
                        ContractFinding(
                            "python_signature", "indeterminate", cfile, ln, "call_unpacking", ev
                        )
                    )
                else:
                    findings.append(
                        ContractFinding(
                            "python_signature",
                            "confirmed_break",
                            cfile,
                            ln,
                            f"deleted declaration {orig!r} in {producer_file}",
                            ev,
                        )
                    )
            elif any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            ):
                findings.append(
                    ContractFinding(
                        "python_signature", "indeterminate", cfile, ln, "call_unpacking", ev
                    )
                )
            else:
                kws = tuple(k.arg for k in node.keywords if k.arg is not None)
                old_ok, _ = _binds_cleanly(old_sigs[orig], len(node.args), kws)
                new_ok, new_err = _binds_cleanly(new_sigs[orig], len(node.args), kws)
                st: ContractStatus = (
                    "confirmed_break"
                    if (old_ok and not new_ok)
                    else ("compatible" if new_ok else "indeterminate")
                )
                if st == "confirmed_break":
                    rsn = new_err
                elif st == "compatible":
                    rsn = "signature_compatible"
                else:
                    rsn = "pre_existing_mismatch"
                findings.append(ContractFinding("python_signature", st, cfile, ln, rsn, ev))
    return findings


def _norm_http(path: str) -> str:
    return _PARAM_SEG_RE.sub("{}", path.split("?", 1)[0].rstrip("/") or "/")


def check_http_contract_diffs(
    baseline_server_endpoints: tuple[ContractEndpoint, ...] | None,
    current_server_endpoints: tuple[ContractEndpoint, ...],
    current_client_endpoints: tuple[ContractEndpoint, ...],
    ownership_index: OwnershipIndex,
    traced_calls: list[TracedHttpCall] | None = None,
    baseline_ownership_index: OwnershipIndex | None = None,
    rewrite_evidence: Mapping[tuple[str, int, str, str], Mapping[str, Any]] | None = None,
) -> list[ContractFinding]:
    """Compare pre/post HTTP server routes against all current client calls."""
    base_own = baseline_ownership_index or ownership_index
    findings: list[ContractFinding] = []
    seen_calls: set[tuple[str, int, str, str]] = set()
    if baseline_server_endpoints is None:
        if current_client_endpoints:
            ep0 = current_client_endpoints[0]
            ev0 = {"client_count": len(current_client_endpoints)}
            findings.append(
                ContractFinding(
                    "http_contract", "indeterminate", ep0.file, ep0.line,
                    "no_baseline_available", ev0,
                )
            )
        for tc in traced_calls or ():
            if tc.status == "indeterminate":
                findings.append(
                    ContractFinding(
                        "http_contract", "indeterminate", tc.file, tc.line,
                        tc.reason or "dynamic_http_call", {"receiver": tc.receiver},
                    )
                )
        return findings

    base_by_key: dict[tuple[str, str], list[ContractEndpoint]] = {}
    base_by_path: dict[str, list[ContractEndpoint]] = {}
    for ep in baseline_server_endpoints:
        np = _norm_http(ep.path)
        base_by_key.setdefault((ep.method.upper(), np), []).append(ep)
        base_by_path.setdefault(np, []).append(ep)
    curr_by_key: dict[tuple[str, str], list[ContractEndpoint]] = {}
    curr_by_path: dict[str, list[ContractEndpoint]] = {}
    for ep in current_server_endpoints:
        np = _norm_http(ep.path)
        curr_by_key.setdefault((ep.method.upper(), np), []).append(ep)
        curr_by_path.setdefault(np, []).append(ep)

    for ep in sorted(current_client_endpoints, key=lambda e: (e.file, e.line, e.method, e.path)):
        key = (ep.file, ep.line, ep.method.upper(), _norm_http(ep.path))
        if key in seen_calls:
            continue
        seen_calls.add(key)
        froot = ownership_index.frontend_root_of_file.get(ep.file)
        evid = corroborated_service_for_request(froot, ep.path, ownership_index)
        if evid is None and froot is not None:
            evid = ownership_index.frontend_service_hint.get(froot)
        fcall = FrontendCall(ep.path, key[2], froot, evid)
        ccands = (
            curr_by_path.get(key[3], [])
            if key[2] == "ANY"
            else curr_by_key.get((key[2], key[3]), [])
        )
        curr_dec = match_http_service_ownership(fcall, tuple(ccands), ownership_index)
        bcands = (
            base_by_path.get(key[3], [])
            if key[2] == "ANY"
            else base_by_key.get((key[2], key[3]), [])
        )
        base_froot = base_own.frontend_root_of_file.get(ep.file)
        base_evid = corroborated_service_for_request(base_froot, ep.path, base_own)
        if base_evid is None and base_froot is not None:
            base_evid = base_own.frontend_service_hint.get(base_froot)
        base_fcall = FrontendCall(ep.path, key[2], base_froot, base_evid)
        base_dec = match_http_service_ownership(base_fcall, tuple(bcands), base_own)
        ev: dict[str, Any] = {"method": key[2], "path": ep.path}
        rw_ev = (rewrite_evidence or {}).get((ep.file, ep.line, key[2], ep.path))
        if rw_ev is not None:
            ev["rewrite"] = dict(rw_ev)
        if curr_dec.status == "owned":
            if base_dec.status == "ambiguous" and evid is None:
                findings.append(
                    ContractFinding(
                        "http_contract", "indeterminate", ep.file, ep.line,
                        "previously_ambiguous_route_drop", ev,
                    )
                )
            else:
                findings.append(
                    ContractFinding(
                        "http_contract", "compatible", ep.file, ep.line, curr_dec.reason, ev
                    )
                )
        elif curr_dec.status == "ambiguous":
            findings.append(
                ContractFinding(
                    "http_contract", "indeterminate", ep.file, ep.line,
                    curr_dec.warning or "ambiguous_service_ownership", ev,
                )
            )
        else:
            if base_dec.status == "owned":
                svc = base_own.file_service.get(base_dec.matched_endpoints[0].file, ".")
                findings.append(
                    ContractFinding(
                        "http_contract", "confirmed_break", ep.file, ep.line,
                        f"route {key[2]} {ep.path} removed in {svc}", {**ev, "service": svc},
                    )
                )
            elif base_dec.status == "ambiguous":
                findings.append(
                    ContractFinding(
                        "http_contract", "indeterminate", ep.file, ep.line,
                        "ambiguous_service_ownership", ev,
                    )
                )
    for tc in traced_calls or ():
        if tc.status == "indeterminate":
            findings.append(
                ContractFinding(
                    "http_contract", "indeterminate", tc.file, tc.line,
                    tc.reason or "dynamic_http_call", {"receiver": tc.receiver},
                )
            )
    return findings
