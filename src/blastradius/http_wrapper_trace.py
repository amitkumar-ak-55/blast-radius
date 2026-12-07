"""Bounded 3-hop AST trace for frontend ``adapter -> transport -> fetch`` HTTP wrappers."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import tree_sitter

from blastradius.indexer import FileFacts, module_path_for_file
from blastradius.ts_parser import parse_ts_tree

_HTTP_METHODS: dict[str, str] = {
    "get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH",
    "delete": "DELETE", "del": "DELETE", "head": "HEAD", "options": "OPTIONS",
}
_TS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_FN_TYPES = ("function_declaration", "function_expression", "arrow_function")


@dataclass(frozen=True)
class TracedHttpCall:
    """Result of tracing a frontend HTTP wrapper or dynamic fetch call."""

    file: str
    line: int
    method: str
    path: str
    status: Literal["resolved", "indeterminate"]
    reason: str = ""
    receiver: str = ""
    symbol: str = ""


@dataclass(frozen=True)
class _ParamSlot:
    name: str
_ExprPart = str | _ParamSlot
@dataclass(frozen=True)
class _TransportSpec:
    file: str
    name: str
    params: tuple[str, ...]
    url_parts: tuple[_ExprPart, ...] | None
    method_expr: _ExprPart | None
    dynamic_reason: str = ""
@dataclass(frozen=True)
class _AdapterMethod:
    file: str
    method_name: str
    params: tuple[str, ...]
    target_file: str
    target_fn: str
    arg_bindings: tuple[tuple[_ExprPart, ...] | None, ...]
    fixed_method: str | None = None
    direct_transport: _TransportSpec | None = None


def _text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

def _strip_quotes(raw: str) -> str:
    return raw[1:-1] if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0] else raw

def _indet(
    file: str, line: int, method: str, reason: str, receiver: str, symbol: str
) -> TracedHttpCall:
    return TracedHttpCall(file, line, method, "", "indeterminate", reason, receiver, symbol)


def _read_ts_bytes(
    rel_file: str, repo_root: Path | None, overrides: dict[str, bytes] | None
) -> bytes | None:
    if overrides is not None and rel_file in overrides:
        return overrides[rel_file]
    if repo_root is None:
        return None
    try:
        cand = (repo_root / rel_file).resolve()
        ok = cand.is_relative_to(repo_root.resolve()) and cand.is_file()
        return cand.read_bytes() if ok else None
    except OSError:
        return None


def _extract_params(fn_node: tree_sitter.Node, src: bytes) -> tuple[str, ...]:
    if (params_node := fn_node.child_by_field_name("parameters")) is None:
        p = fn_node.child_by_field_name("parameter")
        return (_text(p, src),) if p is not None and p.type == "identifier" else ()
    names: list[str] = []
    for ch in params_node.named_children:
        is_param = ch.type in ("required_parameter", "optional_parameter")
        pat = ch.child_by_field_name("pattern") if is_param else ch
        if pat is not None and pat.type == "identifier":
            names.append(_text(pat, src))
    return tuple(names)


def _eval_expr_parts(
    node: tree_sitter.Node, src: bytes, consts: dict[str, str], params: set[str]
) -> tuple[tuple[_ExprPart, ...] | None, str]:
    ntype = node.type
    if ntype == "string":
        return (_strip_quotes(_text(node, src)),), ""
    if ntype == "identifier":
        ident = _text(node, src)
        if ident in params:
            return (_ParamSlot(ident),), ""
        return ((consts[ident],), "") if ident in consts else (None, "dynamic_origin")
    if ntype == "binary_expression":
        op = node.child_by_field_name("operator")
        lf, rt = node.child_by_field_name("left"), node.child_by_field_name("right")
        if op is not None and _text(op, src) == "+" and lf is not None and rt is not None:
            lp, lr = _eval_expr_parts(lf, src, consts, params)
            rp, rr = _eval_expr_parts(rt, src, consts, params)
            return (lp + rp, "") if lp and rp else (None, lr or rr or "dynamic_url")
    if ntype == "template_string":
        parts: list[_ExprPart] = []
        for ch in node.children:
            if ch.type == "string_fragment":
                parts.append(_text(ch, src))
            elif ch.type == "template_substitution":
                inner = ch.named_children[0] if ch.named_children else None
                if inner is None:
                    return None, "dynamic_url"
                sp, sr = _eval_expr_parts(inner, src, consts, params)
                if sp is None:
                    return None, sr or "dynamic_url"
                parts.extend(sp)
        return tuple(parts), ""
    return None, "dynamic_url"


def _extract_fetch(
    body: tree_sitter.Node, src: bytes, consts: dict[str, str],
    params: tuple[str, ...], rel: str, name: str,
) -> _TransportSpec | None:
    param_set, stack = set(params), [body]
    while stack:
        n = stack.pop()
        if n.type == "call_expression":
            fn, args = n.child_by_field_name("function"), n.child_by_field_name("arguments")
            if fn is not None and _text(fn, src) == "fetch" and args and args.named_children:
                nargs = args.named_children
                url_parts, dyn = _eval_expr_parts(nargs[0], src, consts, param_set)
                m_expr: _ExprPart | None = "GET"
                if len(nargs) >= 2 and nargs[1].type == "object":
                    has_trailing_sp = False
                    for prop in nargs[1].named_children:
                        if prop.type == "spread_element":
                            has_trailing_sp = True
                        elif (
                            prop.type == "shorthand_property_identifier"
                            and _text(prop, src) == "method"
                            and "method" in param_set
                        ):
                            m_expr = _ParamSlot("method")
                            has_trailing_sp = False
                        elif prop.type == "pair":
                            k = prop.child_by_field_name("key")
                            v = prop.child_by_field_name("value")
                            if k is not None and v is not None and _text(k, src) == "method":
                                mp, _ = _eval_expr_parts(v, src, consts, param_set)
                                m_expr = mp[0] if mp is not None and len(mp) == 1 else None
                                has_trailing_sp = False
                    if has_trailing_sp:
                        m_expr, dyn = None, dyn or "spread_options"
                elif len(nargs) >= 2:
                    m_expr, dyn = None, dyn or "dynamic_options"
                return _TransportSpec(rel, name, params, url_parts, m_expr, dyn)
        stack.extend(reversed(n.children))
    return None


def _join_url_parts(parts: tuple[_ExprPart, ...]) -> str | None:
    if not all(isinstance(p, str) for p in parts):
        return None
    joined = "".join(p for p in parts if isinstance(p, str)).strip().split("?", 1)[0]
    while "//" in joined and not joined.startswith(("http://", "https://")):
        joined = joined.replace("//", "/")
    return joined if joined.startswith("/") else None


def _find_first_call(node: tree_sitter.Node) -> tree_sitter.Node | None:
    stack = [node]
    while stack:
        if (cur := stack.pop()).type == "call_expression":
            return cur
        stack.extend(reversed(cur.children))
    return None


def _collect_file_defs(
    rel_file: str, tree: tree_sitter.Tree, src: bytes
) -> tuple[
    dict[str, str], dict[str, _TransportSpec], dict[str, dict[str, _AdapterMethod]], str | None
]:
    consts: dict[str, str] = {}
    transports: dict[str, _TransportSpec] = {}
    adapters: dict[str, dict[str, _AdapterMethod]] = {}
    default_exp: str | None = None

    def _rec_fn(name: str, fn_node: tree_sitter.Node) -> None:
        if (body := fn_node.child_by_field_name("body")) is None:
            return
        ps = _extract_params(fn_node, src)
        if (spec := _extract_fetch(body, src, consts, ps, rel_file, name)) is not None:
            transports[name] = spec

    def _rec_obj(obj_name: str, obj_node: tree_sitter.Node) -> None:
        methods: dict[str, _AdapterMethod] = {}
        for prop in obj_node.named_children:
            k, v = prop.child_by_field_name("key"), prop.child_by_field_name("value")
            if prop.type != "pair" or k is None or v is None or v.type not in _FN_TYPES:
                continue
            mname, params = _strip_quotes(_text(k, src)), _extract_params(v, src)
            body = v.child_by_field_name("body")
            fixed = _HTTP_METHODS.get(mname.lower())
            if body is not None and (
                spec := _extract_fetch(body, src, consts, params, rel_file, mname)
            ):
                sb: tuple[tuple[_ExprPart, ...] | None, ...] = tuple(
                    (_ParamSlot(p),) for p in params
                )
                methods[mname] = _AdapterMethod(
                    rel_file, mname, params, rel_file, mname, sb, fixed, spec
                )
            elif body is not None and (cn := _find_first_call(body)) is not None:
                fe, an = cn.child_by_field_name("function"), cn.child_by_field_name("arguments")
                if fe is not None and fe.type == "identifier" and an is not None:
                    abind = tuple(
                        _eval_expr_parts(a, src, consts, set(params))[0] for a in an.named_children
                    )
                    methods[mname] = _AdapterMethod(
                        rel_file, mname, params, rel_file, _text(fe, src), abind, fixed
                    )
        if methods:
            adapters[obj_name] = methods

    for child in tree.root_node.children:
        node = child
        if child.type == "export_statement":
            val = child.child_by_field_name("value")
            if val is not None and val.type == "identifier":
                default_exp = _text(val, src)
            if (decl := child.child_by_field_name("declaration")) is None:
                continue
            node = decl
        if node.type == "function_declaration" and (nn := node.child_by_field_name("name")):
            _rec_fn(_text(nn, src), node)
        elif node.type in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                nn, vn = d.child_by_field_name("name"), d.child_by_field_name("value")
                if d.type == "variable_declarator" and nn is not None and vn is not None:
                    vname = _text(nn, src)
                    if vn.type == "string":
                        consts[vname] = _strip_quotes(_text(vn, src))
                    elif vn.type in _FN_TYPES:
                        _rec_fn(vname, vn)
                    elif vn.type == "object":
                        _rec_obj(vname, vn)
    return consts, transports, adapters, default_exp


def trace_http_wrapper_calls(
    file_facts: dict[str, FileFacts],
    resolve_ts_file: object,
    repo_root: Path | None = None,
    source_overrides: dict[str, bytes] | None = None,
) -> list[TracedHttpCall]:
    """Trace bounded 3-hop ``adapter -> transport -> fetch`` calls across TS/JS files."""
    trees: dict[str, tuple[tree_sitter.Tree, bytes]] = {}
    consts_by_file: dict[str, dict[str, str]] = {}
    transports_by_file: dict[str, dict[str, _TransportSpec]] = {}
    adapters_by_file: dict[str, dict[str, dict[str, _AdapterMethod]]] = {}
    default_exports: dict[str, str | None] = {}

    for rel_file in sorted(file_facts):
        if rel_file.endswith(_TS_EXTS) and (
            raw := _read_ts_bytes(rel_file, repo_root, source_overrides)
        ) is not None:
            tree = parse_ts_tree(rel_file, raw)
            trees[rel_file] = (tree, raw)
            c, t, a, de = _collect_file_defs(rel_file, tree, raw)
            consts_by_file[rel_file], transports_by_file[rel_file] = c, t
            adapters_by_file[rel_file], default_exports[rel_file] = a, de

    def _resolve_import(src_file: str, symbol: str) -> tuple[str, str] | None:
        if (facts := file_facts.get(src_file)) is None or not callable(resolve_ts_file):
            return None
        for imp in facts.imports:
            if not isinstance(tgt := resolve_ts_file(src_file, imp.module), str):
                continue
            for orig, alias in imp.names:
                if (alias or orig) == symbol and (
                    rsym := default_exports.get(tgt) if orig == "default" else orig
                ):
                    return tgt, rsym
        return None

    def _binding_names(node: tree_sitter.Node | None, src: bytes) -> set[str]:
        if node is None:
            return set()
        if node.type in ("identifier", "shorthand_property_identifier_pattern"):
            return {_text(node, src)}
        out: set[str] = set()
        for ch in node.named_children:
            if ch.type in ("required_parameter", "optional_parameter", "assignment_pattern"):
                pat = ch.child_by_field_name("pattern") or ch.child_by_field_name("left")
                out.update(_binding_names(pat, src))
            elif ch.type == "pair_pattern":
                out.update(_binding_names(ch.child_by_field_name("value"), src))
            elif ch.type in (
                "identifier",
                "shorthand_property_identifier_pattern",
                "object_pattern",
                "array_pattern",
                "rest_pattern",
            ):
                out.update(_binding_names(ch, src))
        return out

    results: list[TracedHttpCall] = []
    for rel_file, (tree, src) in sorted(trees.items()):
        consts, mod_prefix = consts_by_file[rel_file], module_path_for_file(rel_file)
        stack: list[tuple[tree_sitter.Node, frozenset[str]]] = [(tree.root_node, frozenset())]
        while stack:
            node, shadowed = stack.pop()
            if node.type in (*_FN_TYPES, "method_definition"):
                p_n = (
                    node.child_by_field_name("parameters")
                    or node.child_by_field_name("parameter")
                )
                fn_sh = shadowed | _binding_names(p_n, src)
                if (bd := node.child_by_field_name("body")) is not None:
                    stack.append((bd, fn_sh))
                continue
            if node.type == "statement_block":
                blk_sh = set(shadowed)
                for ch in reversed(node.children):
                    if ch.type in ("lexical_declaration", "variable_declaration"):
                        for d in ch.named_children:
                            if d.type == "variable_declarator":
                                blk_sh.update(_binding_names(d.child_by_field_name("name"), src))
                frozen_blk = frozenset(blk_sh)
                for ch in reversed(node.children):
                    stack.append((ch, frozen_blk))
                continue
            if node.type == "call_expression":
                fn_n = node.child_by_field_name("function")
                args_n = node.child_by_field_name("arguments")
                if fn_n is not None and args_n is not None:
                    ln, fn_txt = node.start_point[0] + 1, _text(fn_n, src)
                    nargs = args_n.named_children
                    if fn_txt == "fetch" and nargs and nargs[0].type != "string":
                        ep, _ = _eval_expr_parts(nargs[0], src, consts, set())
                        if ep is None or _join_url_parts(ep) is None:
                            results.append(
                                _indet(rel_file, ln, "GET", "dynamic_url", "fetch", mod_prefix)
                            )
                    elif fn_n.type == "member_expression":
                        obj_n = fn_n.child_by_field_name("object")
                        prop_n = fn_n.child_by_field_name("property")
                        if obj_n is not None and prop_n is not None and obj_n.type == "identifier":
                            rvar, mname = _text(obj_n, src), _text(prop_n, src)
                            if rvar not in shadowed:
                                amap = adapters_by_file[rel_file].get(rvar)
                                if amap is None:
                                    it = _resolve_import(rel_file, rvar)
                                    if it is not None:
                                        amap = adapters_by_file.get(it[0], {}).get(it[1])
                                if amap is not None and mname in amap:
                                    traced = _resolve_call(
                                        amap[mname], args_n, src, consts, rel_file, ln,
                                        mod_prefix, rvar, transports_by_file, _resolve_import,
                                    )
                                    if traced is not None:
                                        results.append(traced)
            for ch in reversed(node.children):
                stack.append((ch, shadowed))
    return results


def _resolve_call(
    am: _AdapterMethod, args_node: tree_sitter.Node, src: bytes, consts: dict[str, str],
    call_file: str, line: int, symbol: str, recv_var: str,
    transports_by_file: dict[str, dict[str, _TransportSpec]], resolve_import: object,
) -> TracedHttpCall | None:
    recv = f"{recv_var}.{am.method_name}"
    if any(a.type == "spread_element" for a in args_node.named_children):
        return _indet(call_file, line, am.fixed_method or "GET", "spread_args", recv, symbol)
    call_env: dict[str, tuple[_ExprPart, ...]] = {}
    for idx, pname in enumerate(am.params):
        if idx < len(args_node.named_children):
            ep, _ = _eval_expr_parts(args_node.named_children[idx], src, consts, set())
            if ep is not None:
                call_env[pname] = ep
    tr = am.direct_transport or transports_by_file.get(am.target_file, {}).get(am.target_fn)
    if tr is None and callable(resolve_import):
        if isinstance(it := resolve_import(am.target_file, am.target_fn), tuple):
            tr = transports_by_file.get(it[0], {}).get(it[1])
    if tr is None:
        return None
    if tr.url_parts is None:
        rsn = tr.dynamic_reason or "dynamic_origin"
        return _indet(call_file, line, am.fixed_method or "GET", rsn, recv, symbol)

    t_env: dict[str, tuple[_ExprPart, ...]] = dict(call_env) if am.direct_transport else {}
    if am.direct_transport is None:
        for idx, tpname in enumerate(tr.params):
            if idx < len(am.arg_bindings) and (b := am.arg_bindings[idx]) is not None:
                if all(not isinstance(p, _ParamSlot) or p.name in call_env for p in b):
                    t_env[tpname] = tuple(
                        x for p in b
                        for x in (call_env[p.name] if isinstance(p, _ParamSlot) else (p,))
                    )

    final_parts: list[_ExprPart] = []
    for part in tr.url_parts:
        if not isinstance(part, _ParamSlot):
            final_parts.append(part)
        elif part.name not in t_env:
            return _indet(call_file, line, am.fixed_method or "GET", "dynamic_url", recv, symbol)
        else:
            final_parts.extend(t_env[part.name])
    if (final_path := _join_url_parts(tuple(final_parts))) is None:
        return _indet(call_file, line, am.fixed_method or "GET", "dynamic_url", recv, symbol)

    method: str | None = None
    if tr.dynamic_reason in ("spread_options", "dynamic_options") and tr.method_expr is None:
        return _indet(call_file, line, "", tr.dynamic_reason, recv, symbol)
    if isinstance(tr.method_expr, _ParamSlot):
        mp = t_env.get(tr.method_expr.name)
        if mp and len(mp) == 1 and isinstance(mp[0], str):
            method = _HTTP_METHODS.get(mp[0].strip().lower())
    elif isinstance(tr.method_expr, str):
        method = _HTTP_METHODS.get(tr.method_expr.strip().lower())
    if (method := method or am.fixed_method) is None:
        return _indet(call_file, line, "", tr.dynamic_reason or "dynamic_method", recv, symbol)
    return TracedHttpCall(call_file, line, method, final_path, "resolved", "", recv, symbol)
