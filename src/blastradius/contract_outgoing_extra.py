"""Scoped Python call-target extraction and extended HTTP outgoing checks."""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from blastradius.service_ownership import (
    FrontendCall,
    OwnershipIndex,
    corroborated_service_for_request,
    match_http_service_ownership,
)

if TYPE_CHECKING:
    from blastradius.http_wrapper_trace import TracedHttpCall
    from blastradius.indexer import ContractEndpoint, FileFacts


def collect_client_endpoints(
    facts_map: Mapping[str, FileFacts],
    res: Any,
    traced_calls: list[TracedHttpCall],
) -> list[ContractEndpoint]:
    """Collect effective client endpoints after wrapper overrides and dynamic suppression."""
    client_override_keys = {
        (ep.file, ep.line, ep.symbol) for ep in res.extra_client_endpoints
    }
    suppressed_exact: set[tuple[str, int]] = set(getattr(res, "suppressed_client_sites", ()))
    resolved_paths_by_line: dict[tuple[str, int], set[str]] = {}
    resolved_fetch_by_path: dict[tuple[str, int, str], str] = {}
    resolved_fetch_by_line: dict[tuple[str, int], list[str]] = {}
    traced_fetch_counts: Counter[tuple[str, int, str]] = Counter()
    for tc in traced_calls:
        if tc.receiver == "fetch" and tc.status == "resolved":
            norm_tc = tc.path.split("?", 1)[0].rstrip("/") or "/"
            resolved_paths_by_line.setdefault((tc.file, tc.line), set()).add(norm_tc)
            traced_fetch_counts[(tc.file, tc.line, norm_tc)] += 1
            if tc.method:
                resolved_fetch_by_path[(tc.file, tc.line, norm_tc)] = tc.method
                resolved_fetch_by_line.setdefault((tc.file, tc.line), []).append(tc.method)
        elif tc.receiver == "fetch" and tc.status == "indeterminate":
            suppressed_exact.add((tc.file, tc.line))

    raw_out: list[ContractEndpoint] = list(res.extra_client_endpoints)
    if hasattr(facts_map, "files_with_contracts"):
        c_keys = sorted(facts_map.files_with_contracts())
        if hasattr(facts_map, "prefetch"):
            facts_map.prefetch(c_keys)
        facts_iter = [facts_map[p] for p in c_keys if p in facts_map]
    else:
        facts_iter = list(facts_map.values())
    for facts in facts_iter:
        for ep in facts.contract_endpoints:
            if ep.role != "client":
                continue
            if ep.protocol != "http":
                raw_out.append(ep)
                continue
            if (ep.file, ep.line, ep.symbol) in client_override_keys:
                continue
            norm_p = ep.path.split("?", 1)[0].rstrip("/") or "/"
            norm_param_p = re.sub(r"\$\{[^}]+\}", "{param}", norm_p)
            if traced_fetch_counts.get((ep.file, ep.line, norm_param_p), 0) > 0:
                traced_fetch_counts[(ep.file, ep.line, norm_param_p)] -= 1
                continue
            if (ep.file, ep.line) in suppressed_exact and norm_p not in resolved_paths_by_line.get(
                (ep.file, ep.line), ()
            ):
                continue
            if ep.method.upper() == "ANY":
                meth = resolved_fetch_by_path.get((ep.file, ep.line, norm_p))
                if meth is None and len(resolved_fetch_by_line.get((ep.file, ep.line), ())) == 1:
                    meth = resolved_fetch_by_line[(ep.file, ep.line)][0]
                if meth is not None:
                    raw_out.append(replace(ep, method=meth))
                    continue
            raw_out.append(ep)

    # Collapse duplicate (file, line, symbol, path) where rewrite trace emits both ANY and GET.
    specific_sites = {
        (ep.file, ep.line, ep.symbol, ep.path.split("?", 1)[0].rstrip("/") or "/")
        for ep in raw_out
        if ep.protocol == "http" and ep.method.upper() != "ANY"
    }
    return [
        ep
        for ep in raw_out
        if ep.protocol != "http"
        or ep.method.upper() != "ANY"
        or (ep.file, ep.line, ep.symbol, ep.path.split("?", 1)[0].rstrip("/") or "/")
        not in specific_sites
    ]


def dotted_attr_chain(node: ast.expr) -> list[str] | None:
    """Return ``['a', 'b', 'c']`` for ``a.b.c`` rooted at ``ast.Name``, else None."""
    parts: list[str] = []
    cur: ast.expr = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name) or not parts:
        return None
    parts.append(cur.id)
    parts.reverse()
    return parts


def _match_targets(pattern: ast.AST) -> set[str]:
    if isinstance(pattern, ast.MatchAs):
        out = _match_targets(pattern.pattern) if pattern.pattern else set()
        return out | ({pattern.name} if pattern.name else set())
    if isinstance(pattern, ast.MatchStar):
        return {pattern.name} if pattern.name else set()
    if isinstance(pattern, (ast.MatchSequence, ast.MatchOr)):
        return {n for p in pattern.patterns for n in _match_targets(p)}
    if isinstance(pattern, ast.MatchMapping):
        out = {pattern.rest} if pattern.rest else set()
        return out | {n for p in pattern.patterns for n in _match_targets(p)}
    if isinstance(pattern, ast.MatchClass):
        return {n for p in (*pattern.patterns, *pattern.kwd_patterns) for n in _match_targets(p)}
    return set()


def iter_python_calls_with_scope(
    node: ast.AST,
    local_scope: frozenset[str],
    enclosing: str,
    out: list[tuple[ast.Call, str, frozenset[str]]],
) -> None:
    """Collect ``ast.Call`` nodes with enclosing scope label and shadowed local names."""
    from blastradius.contract_checks import _target_names

    if isinstance(node, ast.Call):
        out.append((node, enclosing, local_scope))
        iter_python_calls_with_scope(node.func, local_scope, enclosing, out)
        for a in node.args:
            iter_python_calls_with_scope(a, local_scope, enclosing, out)
        for kw in node.keywords:
            iter_python_calls_with_scope(kw.value, local_scope, enclosing, out)
        return
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in node.decorator_list:
            iter_python_calls_with_scope(dec, local_scope, enclosing, out)
        for d_expr in (*node.args.defaults, *node.args.kw_defaults):
            if d_expr is not None:
                iter_python_calls_with_scope(d_expr, local_scope, enclosing, out)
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
        next_enc = f"{enclosing}.{node.name}" if enclosing else node.name
        for stmt in node.body:
            iter_python_calls_with_scope(stmt, frozen, next_enc, out)
        return
    if isinstance(node, ast.ClassDef):
        for dec in node.decorator_list:
            iter_python_calls_with_scope(dec, local_scope, enclosing, out)
        for base in node.bases:
            iter_python_calls_with_scope(base, local_scope, enclosing, out)
        for kw in node.keywords:
            iter_python_calls_with_scope(kw.value, local_scope, enclosing, out)
        next_enc = f"{enclosing}.{node.name}" if enclosing else node.name
        for stmt in node.body:
            iter_python_calls_with_scope(stmt, local_scope, next_enc, out)
        return
    if isinstance(node, ast.Lambda):
        for d_expr in (*node.args.defaults, *node.args.kw_defaults):
            if d_expr is not None:
                iter_python_calls_with_scope(d_expr, local_scope, enclosing, out)
        lam_scope = set(local_scope)
        for p_arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            lam_scope.add(p_arg.arg)
        if node.args.vararg:
            lam_scope.add(node.args.vararg.arg)
        if node.args.kwarg:
            lam_scope.add(node.args.kwarg.arg)
        iter_python_calls_with_scope(node.body, frozenset(lam_scope), enclosing, out)
        return
    if isinstance(node, (ast.For, ast.AsyncFor)):
        iter_python_calls_with_scope(node.iter, local_scope, enclosing, out)
        for_scope = local_scope | _target_names(node.target)
        for stmt in (*node.body, *node.orelse):
            iter_python_calls_with_scope(stmt, for_scope, enclosing, out)
        return
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
        comp_scope = set(local_scope)
        for gen in node.generators:
            iter_python_calls_with_scope(gen.iter, frozenset(comp_scope), enclosing, out)
            comp_scope.update(_target_names(gen.target))
            for if_n in gen.ifs:
                iter_python_calls_with_scope(if_n, frozenset(comp_scope), enclosing, out)
        for ch in ast.iter_child_nodes(node):
            if ch not in node.generators:
                iter_python_calls_with_scope(ch, frozenset(comp_scope), enclosing, out)
        return
    if isinstance(node, (ast.With, ast.AsyncWith)):
        w_scope = set(local_scope)
        for item in node.items:
            iter_python_calls_with_scope(item.context_expr, local_scope, enclosing, out)
            if item.optional_vars is not None:
                w_scope.update(_target_names(item.optional_vars))
        for stmt in node.body:
            iter_python_calls_with_scope(stmt, frozenset(w_scope), enclosing, out)
        return
    if isinstance(node, ast.ExceptHandler):
        ex_scope = local_scope | ({node.name} if node.name else set())
        for stmt in node.body:
            iter_python_calls_with_scope(stmt, ex_scope, enclosing, out)
        return
    if isinstance(node, ast.Match):
        iter_python_calls_with_scope(node.subject, local_scope, enclosing, out)
        for case in node.cases:
            c_scope = local_scope | _match_targets(case.pattern)
            if case.guard is not None:
                iter_python_calls_with_scope(case.guard, c_scope, enclosing, out)
            for stmt in case.body:
                iter_python_calls_with_scope(stmt, c_scope, enclosing, out)
        return
    for ch in ast.iter_child_nodes(node):
        iter_python_calls_with_scope(ch, local_scope, enclosing, out)


def module_unsafe_binding(tree: ast.Module, local_name: str) -> str | None:
    """Check module-level / import ambiguity without blaming unrelated fn parameters."""
    from blastradius.contract_removal_lattice import (
        index_module_unsafe_bindings,
        lookup_unsafe_binding,
    )

    return lookup_unsafe_binding(index_module_unsafe_bindings(tree), local_name)


def match_call_target(
    call_node: ast.Call,
    local_scope: frozenset[str],
    sym_matching: Mapping[str, str],
    mod_aliases: Mapping[str, str],
    producer_file: str,
) -> tuple[str, str] | None:
    """Return ``(unsafe_check_root, orig_symbol)`` if call targets ``producer_file``."""
    if isinstance(call_node.func, ast.Name):
        loc = call_node.func.id
        if loc not in local_scope and loc in sym_matching:
            return (loc, sym_matching[loc])
        return None
    if isinstance(call_node.func, ast.Attribute):
        chain = dotted_attr_chain(call_node.func)
        if chain is None or chain[0] in local_scope or len(chain) < 2:
            return None
        prefix = ".".join(chain[:-1])
        if mod_aliases.get(prefix) == producer_file:
            return (chain[0], chain[-1])
        if len(chain) == 2 and chain[0] in sym_matching:
            return (chain[0], f"{sym_matching[chain[0]]}.{chain[1]}")
        if len(chain) >= 3:
            mod_prefix = ".".join(chain[:-2])
            if mod_aliases.get(mod_prefix) == producer_file:
                return (chain[0], f"{chain[-2]}.{chain[-1]}")
    return None


def match_class_receiver_call(
    call_node: ast.Call,
    enclosing_scope: str,
    sym_matching: Mapping[str, str],
    mod_aliases: Mapping[str, str],
    producer_file: str,
    consumer_hierarchy: Mapping[str, tuple[tuple[str, ...], set[str]]],
) -> tuple[str, str] | None:
    """Resolve ``cls.m()``, ``self.m()``, ``super().m()``, or ``Sub.m()`` safely."""
    if not isinstance(call_node.func, ast.Attribute):
        return None
    meth = call_node.func.attr
    val = call_node.func.value
    # 1. Consumer subclass ``Sub.method(...)`` inheriting from imported producer class
    if isinstance(val, ast.Name) and val.id in consumer_hierarchy:
        cur = val.id
        seen: set[str] = set()
        while cur in consumer_hierarchy and cur not in seen:
            seen.add(cur)
            bases, methods = consumer_hierarchy[cur]
            if meth in methods:
                return None
            if len(bases) != 1:
                return None
            base_expr = bases[0]
            if "." not in base_expr and base_expr in sym_matching:
                return (base_expr, f"{sym_matching[base_expr]}.{meth}")
            if "." in base_expr:
                mp, _, cls_part = base_expr.rpartition(".")
                if mod_aliases.get(mp) == producer_file:
                    return (mp.split(".", 1)[0], f"{cls_part}.{meth}")
            cur = base_expr
        return None

    if not enclosing_scope or "." not in enclosing_scope:
        return None
    enc_cls = enclosing_scope.split(".", 1)[0]
    if enc_cls not in consumer_hierarchy:
        return None

    # 2. ``super().method(...)`` or ``super(Sub, cls).method(...)`` inside a subclass
    if (
        isinstance(val, ast.Call)
        and isinstance(val.func, ast.Name)
        and val.func.id == "super"
    ):
        bases, _ = consumer_hierarchy[enc_cls]
        if len(bases) != 1:
            return None
        base_expr = bases[0]
        if "." not in base_expr and base_expr in sym_matching:
            return (base_expr, f"{sym_matching[base_expr]}.{meth}")
        if "." in base_expr:
            mp, _, cls_part = base_expr.rpartition(".")
            if mod_aliases.get(mp) == producer_file:
                return (mp.split(".", 1)[0], f"{cls_part}.{meth}")
        return None

    # 3. ``cls.method(...)`` / ``self.method(...)`` in a non-overriding subclass
    if isinstance(val, ast.Name) and val.id in ("cls", "self"):
        cur = enc_cls
        seen_c: set[str] = set()
        while cur in consumer_hierarchy and cur not in seen_c:
            seen_c.add(cur)
            bases, methods = consumer_hierarchy[cur]
            if meth in methods:
                return None
            if len(bases) != 1:
                return None
            base_expr = bases[0]
            if "." not in base_expr and base_expr in sym_matching:
                return (base_expr, f"{sym_matching[base_expr]}.{meth}")
            if "." in base_expr:
                mp, _, cls_part = base_expr.rpartition(".")
                if mod_aliases.get(mp) == producer_file:
                    return (mp.split(".", 1)[0], f"{cls_part}.{meth}")
            cur = base_expr
    return None


def lookup_http_candidates(
    norm_path: str,
    method: str,
    by_key: Mapping[tuple[str, str], list[Any]],
    by_path: Mapping[str, list[Any]],
) -> list[Any]:
    """Look up matching server endpoints by exact path or parameterized ``{}`` segments."""
    exact = (
        by_path.get(norm_path, [])
        if method == "ANY"
        else by_key.get((method, norm_path), [])
    )
    if exact:
        return exact
    c_segs = [] if norm_path == "/" else norm_path.strip("/").split("/")
    matched: list[Any] = []
    for srv_path, eps in by_path.items():
        if "{}" not in srv_path:
            continue
        s_segs = [] if srv_path == "/" else srv_path.strip("/").split("/")
        if len(c_segs) != len(s_segs):
            continue
        if not all(
            cs == ss or ss == "{}" for cs, ss in zip(c_segs, s_segs, strict=False)
        ):
            continue
        if method == "ANY":
            matched.extend(eps)
        else:
            matched.extend(ep for ep in eps if ep.method.upper() == method)
    return matched


def detect_wrong_method_http_break(
    ep: Any,
    norm_path: str,
    method: str,
    *,
    changed_files: set[str] | None,
    baseline_client_endpoints: tuple[Any, ...] | None,
    curr_by_path: Mapping[str, list[Any]],
    ownership_index: OwnershipIndex,
    param_seg_re: Any,
) -> bool:
    """Return True if an edited file calls a mounted static path with wrong HTTP method."""
    if baseline_client_endpoints is None or ep.protocol != "http" or method == "ANY":
        return False
    if changed_files is None or ep.file not in changed_files:
        return False
    if not ep.path.startswith("/") or "*" in ep.path:
        return False
    path_cands = lookup_http_candidates(norm_path, "ANY", {}, curr_by_path)
    if not path_cands:
        return False
    froot = ownership_index.frontend_root_of_file.get(ep.file)
    evid = corroborated_service_for_request(froot, ep.path, ownership_index)
    dec = match_http_service_ownership(
        FrontendCall(ep.path, "ANY", froot, evid), tuple(path_cands), ownership_index
    )
    if dec.status != "owned":
        return False
    base_keys = {
        (b.method.upper(), param_seg_re.sub("{}", b.path.split("?", 1)[0].rstrip("/") or "/"))
        for b in baseline_client_endpoints
        if b.file == ep.file and b.protocol == "http"
    }
    return (method, norm_path) not in base_keys
