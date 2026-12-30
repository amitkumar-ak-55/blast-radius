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
    findings: list[ContractFinding],
    unknown_scope_count: int = 0,
    *,
    assessed_scope_count: int = 0,
) -> dict[str, Any]:
    """Aggregate findings into a mixed-scope summary without collapsing unknowns."""
    sorted_f = sorted(findings, key=lambda f: (f.file, f.line, f.kind, f.status))
    has_break = any(f.status == "confirmed_break" for f in sorted_f)
    total_unknown = unknown_scope_count + sum(1 for f in sorted_f if f.status == "indeterminate")
    checked = sum(1 for f in sorted_f if f.status != "indeterminate") + max(
        0, assessed_scope_count
    )
    overall = "compatible" if checked else "not_applicable"
    if total_unknown:
        overall = "indeterminate"
    if has_break:
        overall = "confirmed_break"
    return {
        "applicable": bool(checked or total_unknown),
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


def _py_method_kind(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    """Return ``'instance'``, ``'classmethod'``, ``'staticmethod'``, or None if ineligible."""
    if not node.decorator_list:
        return "instance"
    if len(node.decorator_list) == 1 and isinstance(node.decorator_list[0], ast.Name):
        dec = node.decorator_list[0].id
        if dec in ("classmethod", "staticmethod"):
            return dec
    return None


def _build_py_sig(
    node: ast.FunctionDef | ast.AsyncFunctionDef, *, strip_first: bool = False
) -> tuple[_PySig | None, str | None]:
    args = node.args
    if args.vararg is not None or args.kwarg is not None:
        return None, "variadic_signature"
    posonly = tuple(a.arg for a in args.posonlyargs)
    pos_or_kw = tuple(a.arg for a in args.args)
    if strip_first:
        if posonly:
            posonly = posonly[1:]
        elif pos_or_kw:
            pos_or_kw = pos_or_kw[1:]
        else:
            return None, "missing_implicit_receiver"
    kwonly = tuple(a.arg for a in args.kwonlyargs)
    total_pos = len(posonly) + len(pos_or_kw)
    req_pos = max(0, total_pos - len(args.defaults))
    req_kw = frozenset(
        kw.arg for kw, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is None
    )
    return _PySig(posonly, pos_or_kw, kwonly, req_pos, req_kw), None


def _extract_py_sigs(source: str) -> tuple[dict[str, _PySig], dict[str, str]]:
    sigs: dict[str, _PySig] = {}
    inelig: dict[str, str] = {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return sigs, inelig
    seen_funcs: set[str] = set()
    seen_classes: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = node.name
            if name in seen_funcs:
                inelig[name] = "multiple_definitions"
                sigs.pop(name, None)
                continue
            seen_funcs.add(name)
            if node.decorator_list:
                inelig[name] = "decorated_function"
                continue
            sig, err = _build_py_sig(node, strip_first=False)
            if err is not None or sig is None:
                inelig[name] = err or "variadic_signature"
                continue
            sigs[name] = sig
        elif isinstance(node, ast.ClassDef):
            cls_name = node.name
            if cls_name in seen_classes:
                for k in [k for k in sigs if k.startswith(f"{cls_name}.")]:
                    inelig[k] = "multiple_definitions"
                    sigs.pop(k, None)
                continue
            seen_classes.add(cls_name)
            seen_methods: set[str] = set()
            for stmt in node.body:
                if not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                qname = f"{cls_name}.{stmt.name}"
                if stmt.name in seen_methods:
                    inelig[qname] = "multiple_definitions"
                    sigs.pop(qname, None)
                    continue
                seen_methods.add(stmt.name)
                mkind = _py_method_kind(stmt)
                if mkind is None:
                    inelig[qname] = "decorated_function"
                    continue
                sig, err = _build_py_sig(stmt, strip_first=(mkind != "staticmethod"))
                if err is not None or sig is None:
                    inelig[qname] = err or "variadic_signature"
                    continue
                sigs[qname] = sig
    return sigs, inelig


def _extract_py_class_hierarchy(
    source: str,
) -> dict[str, tuple[tuple[str, ...], set[str]]]:
    """Return ``{ClassName: (base_chains, defined_method_names)}`` for top-level classes."""
    from blastradius.contract_outgoing_extra import dotted_attr_chain

    out: dict[str, tuple[tuple[str, ...], set[str]]] = {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return out
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        bases: list[str] = []
        for b in node.bases:
            if isinstance(b, ast.Name):
                bases.append(b.id)
            elif isinstance(b, ast.Attribute):
                ch = dotted_attr_chain(b)
                if ch is not None:
                    bases.append(".".join(ch))
        methods = {
            st.name
            for st in node.body
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        out[node.name] = (tuple(bases), methods)
    return out


def _resolve_prod_inherited_method(
    cls_name: str,
    method_name: str,
    prod_hier: Mapping[str, tuple[tuple[str, ...], set[str]]],
    known_names: set[str],
) -> str | None:
    """Resolve ``cls_name.method_name`` inside ``producer_file``, respecting overrides."""
    direct = f"{cls_name}.{method_name}"
    if direct in known_names:
        return direct
    cur = cls_name
    seen: set[str] = set()
    while cur in prod_hier and cur not in seen:
        seen.add(cur)
        bases, methods = prod_hier[cur]
        if method_name in methods:
            cand = f"{cur}.{method_name}"
            return cand if cand in known_names else None
        if len(bases) != 1:
            return None
        cur = bases[0]
        if f"{cur}.{method_name}" in known_names:
            return f"{cur}.{method_name}"
    return None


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
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                return "star_import"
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
            local_name in _target_names(t) for t in node.targets
        ):
            return "rebound_name"
        elif (
            isinstance(node, ast.AugAssign)
            and local_name in _target_names(node.target)
        ):
            return "rebound_name"
        elif (
            isinstance(node, ast.AnnAssign)
            and local_name in _target_names(node.target)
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
    *,
    old_consumer_sources: Mapping[str, str] | None = None,
    old_imported_module_aliases: Mapping[str, dict[str, tuple[str, str]]] | None = None,
    module_aliases: Mapping[str, dict[str, str]] | None = None,
    old_module_aliases: Mapping[str, dict[str, str]] | None = None,
    producer_exists: bool | None = None,
) -> list[ContractFinding]:
    """Compare pre/post Python standalone signatures against stable-binding calls."""
    from collections import Counter

    from blastradius.contract_outgoing_extra import (
        iter_python_calls_with_scope,
        match_call_target,
        match_class_receiver_call,
        module_unsafe_binding,
    )
    from blastradius.contract_outgoing_flow import inspect_py_producer_surface

    old_sigs, old_inelig = _extract_py_sigs(old_src)
    new_sigs, new_inelig, new_non_sig, new_dyn = inspect_py_producer_surface(
        new_src, producer_file
    )
    old_hier = _extract_py_class_hierarchy(old_src)
    new_hier = _extract_py_class_hierarchy(new_src)
    known_old_names = set(old_sigs) | set(old_inelig)
    known_all_names = set(old_sigs) | set(new_sigs) | set(old_inelig) | set(new_inelig)
    findings: list[ContractFinding] = []
    for cfile, csrc in sorted(consumer_sources.items()):
        matching = {
            loc: orig
            for loc, (tgt, orig) in imported_module_aliases.get(cfile, {}).items()
            if tgt == producer_file
        }
        mod_map = (module_aliases or {}).get(cfile, {})
        has_mod = producer_file in mod_map.values()
        if not matching and not has_mod:
            continue
        try:
            tree = ast.parse(csrc)
        except SyntaxError:
            continue
        cons_hier = _extract_py_class_hierarchy(csrc)
        check_roots = set(matching) | {
            p.split(".", 1)[0] for p, tgt in mod_map.items() if tgt == producer_file
        }
        unsafe = {loc: module_unsafe_binding(tree, loc) for loc in check_roots}
        calls: list[tuple[ast.Call, str, frozenset[str]]] = []
        iter_python_calls_with_scope(tree, frozenset(), "", calls)

        old_broken: Counter[tuple[str, str, int, tuple[str, ...]]] = Counter()
        old_csrc = (old_consumer_sources or {}).get(cfile)
        if old_csrc is not None:
            try:
                old_tree = ast.parse(old_csrc)
            except SyntaxError:
                old_tree = None
            if old_tree is not None:
                o_cons_hier = _extract_py_class_hierarchy(old_csrc)
                o_matching = {
                    loc: orig
                    for loc, (tgt, orig) in (
                        old_imported_module_aliases or imported_module_aliases
                    )
                    .get(cfile, {})
                    .items()
                    if tgt == producer_file
                }
                o_mod_map = (old_module_aliases or module_aliases or {}).get(cfile, {})
                o_roots = set(o_matching) | {
                    p.split(".", 1)[0] for p, tgt in o_mod_map.items() if tgt == producer_file
                }
                o_unsafe = {loc: module_unsafe_binding(old_tree, loc) for loc in o_roots}
                o_calls: list[tuple[ast.Call, str, frozenset[str]]] = []
                iter_python_calls_with_scope(old_tree, frozenset(), "", o_calls)
                for onode, oscope, olocal in o_calls:
                    ohit = match_call_target(onode, olocal, o_matching, o_mod_map, producer_file)
                    if ohit is None:
                        ohit = match_class_receiver_call(
                            onode, oscope, o_matching, o_mod_map, producer_file, o_cons_hier
                        )
                    if ohit is None:
                        continue
                    oloc, oorig = ohit
                    if "." in oorig:
                        ocls, _, ometh = oorig.partition(".")
                        resolved_oorig = _resolve_prod_inherited_method(
                            ocls, ometh, old_hier, known_old_names
                        )
                        if resolved_oorig is None:
                            continue
                        oorig = resolved_oorig
                    has_ou = any(isinstance(a, ast.Starred) for a in onode.args) or any(
                        k.arg is None for k in onode.keywords
                    )
                    if (
                        (oloc == "" or o_unsafe.get(oloc) is None)
                        and not has_ou
                        and oorig in old_sigs
                    ):
                        okws = tuple(k.arg for k in onode.keywords if k.arg is not None)
                        ok_old, _ = _binds_cleanly(old_sigs[oorig], len(onode.args), okws)
                        if not ok_old:
                            old_broken[(oscope, oorig, len(onode.args), okws)] += 1

        for node, scope, local_sc in calls:
            hit = match_call_target(node, local_sc, matching, mod_map, producer_file)
            if hit is None:
                hit = match_class_receiver_call(
                    node, scope, matching, mod_map, producer_file, cons_hier
                )
            if hit is None:
                continue
            loc, orig = hit
            if "." in orig:
                cls_nm, _, meth_nm = orig.partition(".")
                resolved_orig = _resolve_prod_inherited_method(
                    cls_nm, meth_nm, new_hier if new_hier else old_hier, known_all_names
                )
                if resolved_orig is None:
                    resolved_orig = _resolve_prod_inherited_method(
                        cls_nm, meth_nm, old_hier, known_all_names
                    )
                if resolved_orig is None:
                    continue
                orig = resolved_orig
            ln = getattr(node, "lineno", 0)
            ev = {"function": orig, "producer_file": producer_file}
            has_unp = any(isinstance(a, ast.Starred) for a in node.args) or any(
                k.arg is None for k in node.keywords
            )
            if loc and unsafe.get(loc) is not None:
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
                if orig not in new_sigs:
                    exists = producer_exists if producer_exists is not None else bool(new_src)
                    if exists and not new_dyn and orig not in new_non_sig:
                        findings.append(
                            ContractFinding(
                                "python_signature",
                                "confirmed_break",
                                cfile,
                                ln,
                                f"missing symbol {orig!r} in {producer_file}",
                                ev,
                            )
                        )
                    continue
                if has_unp:
                    findings.append(
                        ContractFinding(
                            "python_signature", "indeterminate", cfile, ln, "call_unpacking", ev
                        )
                    )
                else:
                    kws = tuple(k.arg for k in node.keywords if k.arg is not None)
                    new_ok, new_err = _binds_cleanly(new_sigs[orig], len(node.args), kws)
                    st_new: ContractStatus = "compatible" if new_ok else "confirmed_break"
                    rsn_new = "signature_compatible" if new_ok else new_err
                    findings.append(
                        ContractFinding("python_signature", st_new, cfile, ln, rsn_new, ev)
                    )
            elif orig not in new_sigs:
                if new_dyn:
                    findings.append(
                        ContractFinding(
                            "python_signature",
                            "indeterminate",
                            cfile,
                            ln,
                            "dynamic_or_unparseable_producer",
                            ev,
                        )
                    )
                elif orig in new_inelig:
                    findings.append(
                        ContractFinding(
                            "python_signature", "indeterminate", cfile, ln, new_inelig[orig], ev
                        )
                    )
                elif has_unp:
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
            elif has_unp:
                findings.append(
                    ContractFinding(
                        "python_signature", "indeterminate", cfile, ln, "call_unpacking", ev
                    )
                )
            else:
                kws = tuple(k.arg for k in node.keywords if k.arg is not None)
                new_ok, new_err = _binds_cleanly(new_sigs[orig], len(node.args), kws)
                if new_ok:
                    st: ContractStatus = "compatible"
                    rsn = "signature_compatible"
                elif old_csrc is not None:
                    fp = (scope, orig, len(node.args), kws)
                    if old_broken[fp] > 0:
                        old_broken[fp] -= 1
                        st, rsn = "indeterminate", "pre_existing_mismatch"
                    else:
                        st, rsn = "confirmed_break", new_err
                else:
                    old_ok, _ = _binds_cleanly(old_sigs[orig], len(node.args), kws)
                    if old_ok:
                        st, rsn = "confirmed_break", new_err
                    else:
                        st, rsn = "indeterminate", "pre_existing_mismatch"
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
    *,
    baseline_client_endpoints: tuple[ContractEndpoint, ...] | None = None,
    changed_files: set[str] | None = None,
) -> list[ContractFinding]:
    """Compare pre/post HTTP server routes against all current client calls."""
    from blastradius.contract_outgoing import (
        changed_frontend_cfg_dirs,
        compute_disappeared_owned_by_symbol,
        is_client_file_in_scope,
    )
    from blastradius.contract_outgoing_extra import (
        detect_wrong_method_http_break,
        lookup_http_candidates,
    )

    base_own = baseline_ownership_index or ownership_index
    findings: list[ContractFinding] = []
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

    curr_by_key: dict[tuple[str, str], list[ContractEndpoint]] = {}
    curr_by_path: dict[str, list[ContractEndpoint]] = {}
    for ep in current_server_endpoints:
        np = _norm_http(ep.path)
        curr_by_key.setdefault((ep.method.upper(), np), []).append(ep)
        curr_by_path.setdefault(np, []).append(ep)
    if baseline_server_endpoints is current_server_endpoints:
        base_by_key = curr_by_key
        base_by_path = curr_by_path
    else:
        base_by_key = {}
        base_by_path = {}
        for ep in baseline_server_endpoints:
            np = _norm_http(ep.path)
            base_by_key.setdefault((ep.method.upper(), np), []).append(ep)
            base_by_path.setdefault(np, []).append(ep)
    same_http_baseline = (
        base_own is ownership_index
        and (
            baseline_server_endpoints is current_server_endpoints
            or (base_by_key == curr_by_key and base_by_path == curr_by_path)
        )
    )
    disappeared_owned, base_counts_by_fs, curr_counts_by_fs = compute_disappeared_owned_by_symbol(
        baseline_client_endpoints,
        current_client_endpoints,
        base_by_key,
        base_by_path,
        base_own,
        changed_files,
        _PARAM_SEG_RE,
    )

    suppressed_rewrite_originals: set[tuple[str, int, str, str]] = set()
    deferred_unowned: list[tuple[ContractEndpoint, tuple[str, int, str, str], dict[str, Any]]] = []
    for ep in sorted(
        current_client_endpoints, key=lambda e: (e.file, e.line, e.symbol, e.method, e.path)
    ):
        key = (ep.file, ep.line, ep.method.upper(), _norm_http(ep.path))
        froot = ownership_index.frontend_root_of_file.get(ep.file)
        evid = corroborated_service_for_request(froot, ep.path, ownership_index)
        fcall = FrontendCall(ep.path, key[2], froot, evid)
        ccands = lookup_http_candidates(key[3], key[2], curr_by_key, curr_by_path)
        curr_dec = match_http_service_ownership(fcall, tuple(ccands), ownership_index)
        if same_http_baseline:
            base_dec = curr_dec
        else:
            bcands = lookup_http_candidates(key[3], key[2], base_by_key, base_by_path)
            base_froot = base_own.frontend_root_of_file.get(ep.file)
            base_evid = corroborated_service_for_request(base_froot, ep.path, base_own)
            base_fcall = FrontendCall(ep.path, key[2], base_froot, base_evid)
            base_dec = match_http_service_ownership(base_fcall, tuple(bcands), base_own)
        ev: dict[str, Any] = {"method": key[2], "path": ep.path}
        rw_ev = (rewrite_evidence or {}).get((ep.file, ep.line, key[2], ep.path))
        if rw_ev is not None:
            ev["rewrite"] = dict(rw_ev)
        if curr_dec.status == "owned":
            if rw_ev is not None and isinstance(orig_p := rw_ev.get("original_path"), str):
                suppressed_rewrite_originals.add((ep.file, ep.line, key[2], orig_p))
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
            if rw_ev is not None and isinstance(orig_p := rw_ev.get("original_path"), str):
                suppressed_rewrite_originals.add((ep.file, ep.line, key[2], orig_p))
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
            else:
                deferred_unowned.append((ep, key, ev))
    cfg_dirs = changed_frontend_cfg_dirs(changed_files)
    for _d_ep, d_key, d_ev in deferred_unowned:
        if isinstance((d_rw := d_ev.get("rewrite")), dict) and isinstance(
            d_orig := d_rw.get("original_path"), str
        ):
            suppressed_rewrite_originals.add((_d_ep.file, _d_ep.line, d_key[2], d_orig))
    for ep, key, ev in deferred_unowned:
        if (ep.file, ep.line, key[2], ep.path) in suppressed_rewrite_originals:
            continue
        fs = (ep.file, ep.symbol)
        has_wrong_meth = detect_wrong_method_http_break(
            ep,
            key[3],
            key[2],
            changed_files=changed_files,
            baseline_client_endpoints=baseline_client_endpoints,
            curr_by_path=curr_by_path,
            ownership_index=ownership_index,
            param_seg_re=_PARAM_SEG_RE,
        ) and (
            (b_fs := base_counts_by_fs.get(fs)) is None
            or (c_fs := curr_counts_by_fs.get(fs)) is None
            or b_fs.get((key[2], key[3]), 0) < c_fs.get((key[2], key[3]), 0)
        )
        if has_wrong_meth:
            if disappeared_owned.get(fs, 0) > 0:
                disappeared_owned[fs] -= 1
            findings.append(
                ContractFinding(
                    "http_contract",
                    "confirmed_break",
                    ep.file,
                    ep.line,
                    f"wrong HTTP method {key[2]} for mounted route {ep.path}",
                    ev,
                )
            )
        elif (
            (
                is_client_file_in_scope(ep.file, changed_files, cfg_dirs)
                or (
                    isinstance((rw := ev.get("rewrite")), dict)
                    and changed_files is not None
                    and rw.get("config_file") in changed_files
                )
            )
            and ep.path.startswith("/")
            and "*" not in ep.path
            and disappeared_owned.get(fs, 0) > 0
        ):
            disappeared_owned[fs] -= 1
            findings.append(
                ContractFinding(
                    "http_contract",
                    "confirmed_break",
                    ep.file,
                    ep.line,
                    f"mutated HTTP call {key[2]} {ep.path} matches no backend route",
                    ev,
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
