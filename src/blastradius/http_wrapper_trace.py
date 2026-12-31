"""Bounded 3-hop AST trace for frontend ``adapter -> transport -> fetch`` HTTP wrappers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from blastradius.http_options import Property, lookup
from blastradius.indexer import FileFacts, module_path_for_file

if TYPE_CHECKING:
    import tree_sitter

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
class WrapperCandidate:
    """Independently identified HTTP wrapper candidate for Gate 8 inventory."""

    source_file: str
    location: int
    wrapper_identity: str
    http_method: str
    endpoint: str
    binding_provenance: str
    confidence: str
    declaration_only: bool
    resolved: bool = False
    resolution_reason: str = ""


@dataclass(frozen=True)
class _ParamSlot:
    name: str
    from_template: bool = False


@dataclass(frozen=True)
class _WildcardSlot:
    pass


_ExprPart = str | _ParamSlot | _WildcardSlot
_SAFE_SLOT_CALLEES: frozenset[str] = frozenset({"encodeURIComponent", "String", "Number"})
@dataclass(frozen=True)
class _TransportSpec:
    file: str
    name: str
    params: tuple[str, ...]
    url_parts: tuple[_ExprPart, ...] | None
    options: tree_sitter.Node | None
    dynamic_reason: str = ""
    invalid_params: frozenset[str] = frozenset()
    fetch_line: int = 0
@dataclass(frozen=True)
class _AdapterMethod:
    file: str
    method_name: str
    params: tuple[str, ...]
    target_file: str
    target_fn: str
    arg_bindings: tuple[tuple[_ExprPart, ...] | None, ...]
    line: int = 0
    object_args: tuple[Property, ...] = ()
    direct_transport: _TransportSpec | None = None


def _text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8")

def _strip_quotes(raw: str) -> str:
    return raw[1:-1] if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0] else raw

def _indet(
    file: str, line: int, method: str, reason: str, receiver: str, symbol: str
) -> TracedHttpCall:
    return TracedHttpCall(file, line, method, "", "indeterminate", reason, receiver, symbol)


def _read_ts_bytes(
    rel_file: str,
    repo_root: Path | None,
    overrides: dict[str, bytes] | None,
    repo_root_resolved: Path | None = None,
) -> bytes | None:
    if overrides is not None and rel_file in overrides:
        return overrides[rel_file]
    if repo_root is None:
        return None
    try:
        root_res = repo_root_resolved if repo_root_resolved is not None else repo_root.resolve()
        cand = (repo_root / rel_file).resolve()
        ok = cand.is_relative_to(root_res) and cand.is_file()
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
        elif ch.type != "comment":
            names.append("")
    return tuple(names)


def _is_safe_slot_expr(node: tree_sitter.Node, src: bytes) -> bool:
    """Allow single-segment identifier/member/subscript/scalar-encoder interpolations."""
    cur = node
    while cur.type in (
        "parenthesized_expression",
        "non_null_expression",
        "as_expression",
        "type_assertion",
    ):
        if not cur.named_children:
            return False
        cur = cur.named_children[0]
    if cur.type in ("identifier", "member_expression", "subscript_expression"):
        return True
    if cur.type == "call_expression":
        fn = cur.child_by_field_name("function")
        if fn is None:
            return False
        fn_txt = _text(fn, src)
        return fn_txt in _SAFE_SLOT_CALLEES or fn_txt.endswith(".toString")
    return False


def _eval_expr_parts(
    node: tree_sitter.Node,
    src: bytes,
    consts: dict[str, str],
    params: set[str],
    *,
    allow_template_slots: bool = False,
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
                frag = _text(ch, src)
                if allow_template_slots:
                    q_idx = min(
                        (i for i in (frag.find("?"), frag.find("#")) if i != -1),
                        default=-1,
                    )
                    if q_idx != -1:
                        if q_idx > 0:
                            parts.append(frag[:q_idx])
                        break
                parts.append(frag)
            elif ch.type == "template_substitution":
                inner = ch.named_children[0] if ch.named_children else None
                if inner is None:
                    return None, "dynamic_url"
                sp, sr = _eval_expr_parts(inner, src, consts, params)
                if sp is not None:
                    for p in sp:
                        parts.append(
                            _ParamSlot(p.name, from_template=True)
                            if isinstance(p, _ParamSlot)
                            else p
                        )
                elif allow_template_slots and _is_safe_slot_expr(inner, src):
                    parts.append(_WildcardSlot())
                else:
                    return None, sr or "dynamic_url"
        if (
            allow_template_slots
            and any(isinstance(p, _WildcardSlot) for p in parts)
            and not any(isinstance(p, _ParamSlot) for p in parts)
        ):
            lowered = _lower_template_parts(tuple(parts))
            if lowered is None:
                return None, "dynamic_url"
            return (lowered[0],), ""
        return tuple(parts), ""
    return None, "dynamic_url"


def _invalid_params(
    body: tree_sitter.Node, fetch: tree_sitter.Node, params: set[str], src: bytes,
) -> set[str]:
    """Only preserve arguments whose pre-fetch uses cannot rebind or expose them."""
    stack = [body]
    invalid: set[str] = set()
    while stack:
        node = stack.pop()
        if node.start_byte >= fetch.start_byte:
            continue
        name = _text(node, src) if node.type == "identifier" else ""
        if name in params:
            parent = node.parent
            # A named sibling property of a closed literal cannot rebind its method.
            if parent is not None and parent.type == "member_expression":
                field = parent.child_by_field_name("property")
                if field is not None and _text(field, src) in {"headers", "body"}:
                    continue
            invalid.add(name)
        stack.extend(node.named_children)
    return invalid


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
                url_parts, dyn = _eval_expr_parts(
                    nargs[0], src, consts, param_set, allow_template_slots=True
                )
                options = nargs[1] if len(nargs) > 1 else None
                invalid = _invalid_params(body, n, param_set, src)
                if url_parts and any(isinstance(p, _ParamSlot) and p.name in invalid
                                     for p in url_parts):
                    url_parts, dyn = None, "invalidated_path"
                return _TransportSpec(
                    rel, name, params, url_parts, options, dyn, frozenset(invalid),
                    n.start_point[0] + 1,
                )
        stack.extend(reversed(n.children))
    return None


def _lower_template_parts(parts: tuple[_ExprPart, ...]) -> tuple[str, bool] | None:
    """Validate and lower bounded path-segment slots to ``{param}``, stripping query strings."""
    if any(isinstance(p, _ParamSlot) for p in parts):
        return None
    collapsed: list[str | _WildcardSlot] = []
    for p in parts:
        if isinstance(p, _WildcardSlot):
            collapsed.append(p)
            continue
        if not isinstance(p, str):
            return None
        q_idx = min((i for i in (p.find("?"), p.find("#")) if i != -1), default=-1)
        if q_idx != -1:
            chunk = p[:q_idx]
            if chunk:
                if collapsed and isinstance(collapsed[-1], str):
                    collapsed[-1] += chunk
                else:
                    collapsed.append(chunk)
            break
        if p:
            if collapsed and isinstance(collapsed[-1], str):
                collapsed[-1] += p
            else:
                collapsed.append(p)
    if not collapsed or not isinstance(collapsed[0], str):
        return None
    collapsed[0] = collapsed[0].lstrip()
    if isinstance(collapsed[-1], str):
        collapsed[-1] = collapsed[-1].rstrip()
    if not collapsed[0].startswith("/"):
        return None
    has_wildcard = any(isinstance(p, _WildcardSlot) for p in collapsed)
    if has_wildcard:
        if not collapsed[0].strip("/"):
            return None
        for idx, p in enumerate(collapsed):
            if not isinstance(p, _WildcardSlot):
                continue
            prev = collapsed[idx - 1]
            if not isinstance(prev, str) or not prev.endswith("/"):
                return None
            if idx + 1 < len(collapsed):
                nxt = collapsed[idx + 1]
                if not isinstance(nxt, str) or not nxt.startswith("/"):
                    return None
    joined = "".join("{param}" if isinstance(p, _WildcardSlot) else p for p in collapsed)
    while "//" in joined and not joined.startswith(("http://", "https://")):
        joined = joined.replace("//", "/")
    if len(joined) > 1 and joined.endswith("/"):
        joined = joined[:-1]
    return (joined, has_wildcard) if joined.startswith("/") else None


def _join_url_parts(parts: tuple[_ExprPart, ...]) -> str | None:
    lowered = _lower_template_parts(parts)
    return lowered[0] if lowered is not None else None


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
    dict[str, str], dict[str, _TransportSpec], dict[str, dict[str, _AdapterMethod]], str | None,
    set[tuple[str, int]],
]:
    consts: dict[str, str] = {}
    transports: dict[str, _TransportSpec] = {}
    adapters: dict[str, dict[str, _AdapterMethod]] = {}
    bound_adapter_calls: set[tuple[str, int]] = set()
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
            if body is not None and (
                spec := _extract_fetch(body, src, consts, params, rel_file, mname)
            ):
                sb: tuple[tuple[_ExprPart, ...] | None, ...] = tuple(
                    (_ParamSlot(p),) for p in params
                )
                methods[mname] = _AdapterMethod(
                    rel_file, mname, params, rel_file, mname, sb,
                    v.start_point[0] + 1, (), spec,
                )
            elif body is not None and (cn := _find_first_call(body)) is not None:
                fe, an = cn.child_by_field_name("function"), cn.child_by_field_name("arguments")
                if fe is not None and fe.type == "identifier" and an is not None:
                    invalid = _invalid_params(body, cn, set(params), src)
                    abind = tuple(
                        _eval_expr_parts(
                            a, src, consts, set(params) - invalid, allow_template_slots=True
                        )[0]
                        for a in an.named_children
                    )
                    methods[mname] = _AdapterMethod(
                        rel_file, mname, params, rel_file, _text(fe, src), abind,
                        cn.start_point[0] + 1,
                        tuple(lookup(a, "method", {}, {}) for a in an.named_children),
                    )
                    bound_adapter_calls.add((rel_file, cn.start_point[0] + 1))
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
                    elif vn.type in ("template_string", "binary_expression", "identifier"):
                        ep, _ = _eval_expr_parts(vn, src, consts, set(), allow_template_slots=True)
                        lowered = _lower_template_parts(ep) if ep is not None else None
                        if lowered is not None:
                            consts[vname] = lowered[0]
                    elif vn.type in _FN_TYPES:
                        _rec_fn(vname, vn)
                    elif vn.type == "object":
                        _rec_obj(vname, vn)
    return consts, transports, adapters, default_exp, bound_adapter_calls


_SWR_NAMES: frozenset[str] = frozenset({"useSWR", "useSWRImmutable", "useSWRMutation", "preload"})


def _swr_hook_kind(
    fn_n: tree_sitter.Node,
    src: bytes,
    shadowed: frozenset[str],
    swr_imports: Mapping[str, str],
) -> str | None:
    """Return canonical SWR hook name if call invokes useSWR/useSWRImmutable/useSWRMutation."""
    if fn_n.type == "identifier":
        nm = _text(fn_n, src)
        if nm in shadowed:
            return None
        if nm in swr_imports:
            return swr_imports[nm]
        if nm in _SWR_NAMES:
            return nm
        return None
    if fn_n.type == "member_expression":
        obj = fn_n.child_by_field_name("object")
        prop = fn_n.child_by_field_name("property")
        if obj is not None and prop is not None and obj.type == "identifier":
            obj_nm, prop_nm = _text(obj, src), _text(prop, src)
            if obj_nm not in shadowed and obj_nm in swr_imports and prop_nm in _SWR_NAMES:
                return prop_nm
    return None


def _extract_swr_key_exprs(arg0: tree_sitter.Node, src: bytes) -> list[tree_sitter.Node]:
    """Extract URL candidate expression node(s) from useSWR first key argument."""
    if arg0.type == "array" and arg0.named_children:
        return _extract_swr_key_exprs(arg0.named_children[0], src)
    if arg0.type == "ternary_expression":
        out: list[tree_sitter.Node] = []
        for field in ("consequence", "alternative"):
            br = arg0.child_by_field_name(field)
            if br is None or br.type in ("null", "undefined", "false"):
                continue
            if br.type == "identifier" and _text(br, src) in ("undefined", "null"):
                continue
            out.extend(_extract_swr_key_exprs(br, src))
        return out
    if arg0.type == "arrow_function":
        params_n = arg0.child_by_field_name("parameters")
        has_params = params_n is not None and bool(params_n.named_children)
        if not has_params and arg0.child_by_field_name("parameter") is None:
            body = arg0.child_by_field_name("body")
            if body is not None:
                if body.type == "statement_block":
                    for st in body.named_children:
                        if st.type == "return_statement" and st.named_children:
                            return _extract_swr_key_exprs(st.named_children[0], src)
                else:
                    return _extract_swr_key_exprs(body, src)
        return []
    return [arg0]


def _trace_swr_call(
    swr_kind: str,
    nargs: list[tree_sitter.Node],
    src: bytes,
    consts: dict[str, str],
    rel_file: str,
    ln: int,
    sym_qn: str,
) -> list[TracedHttpCall]:
    """Trace ``useSWR*`` key argument(s) into resolved HTTP calls."""
    if not nargs:
        return []
    # Check explicit method if options object was passed as 2nd or 3rd arg.
    explicit_method: str | None = None
    for opt_arg in nargs[1:3]:
        if opt_arg.type == "object":
            prop = lookup(opt_arg, "method", {}, {})
            if prop.state == "literal":
                explicit_method = _HTTP_METHODS.get(prop.value.lower())
    if swr_kind == "useSWRMutation":
        if explicit_method is None:
            return []
        method = explicit_method
    else:
        method = explicit_method or "GET"

    calls: list[TracedHttpCall] = []
    for expr in _extract_swr_key_exprs(nargs[0], src):
        ep, _ = _eval_expr_parts(expr, src, consts, set(), allow_template_slots=True)
        lowered = _lower_template_parts(ep) if ep is not None else None
        if lowered is None:
            continue
        calls.append(
            TracedHttpCall(rel_file, ln, method, lowered[0], "resolved", "", swr_kind, sym_qn)
        )
    return calls


def _eval_block_local_consts(
    block_node: tree_sitter.Node,
    src: bytes,
    base_consts: Mapping[str, str],
) -> tuple[dict[str, str], set[str]]:
    """Evaluate bounded intra-block ``const`` string/template declarations in source order."""
    local_c = dict(base_consts)
    declared: set[str] = set()
    for ch in block_node.named_children:
        if ch.type not in ("lexical_declaration", "variable_declaration"):
            continue
        is_const = any(t.type == "const" for t in ch.children)
        for dec in ch.named_children:
            if dec.type != "variable_declarator":
                continue
            nn = dec.child_by_field_name("name")
            vn = dec.child_by_field_name("value")
            if nn is None or nn.type != "identifier":
                continue
            vname = _text(nn, src)
            declared.add(vname)
            if not is_const or vn is None:
                local_c.pop(vname, None)
                continue
            if vn.type == "string":
                local_c[vname] = _strip_quotes(_text(vn, src))
            elif vn.type in ("template_string", "binary_expression", "identifier"):
                ep, _ = _eval_expr_parts(vn, src, local_c, set(), allow_template_slots=True)
                lowered = _lower_template_parts(ep) if ep is not None else None
                if lowered is not None:
                    local_c[vname] = lowered[0]
                else:
                    local_c.pop(vname, None)
            else:
                local_c.pop(vname, None)
    return local_c, declared


def _symbol_for_line(
    rel_file: str, line: int, mod_prefix: str, file_facts: Mapping[str, FileFacts]
) -> str:
    """Return innermost enclosing Definition.qualified_name for ``line``, else module path."""
    facts = file_facts.get(rel_file)
    if facts is None:
        return mod_prefix
    best_qn = mod_prefix
    best_span: int | None = None
    for d in facts.definitions:
        if d.kind == "module":
            continue
        if d.line_start <= line <= d.line_end:
            span = d.line_end - d.line_start
            if best_span is None or span < best_span:
                best_span = span
                best_qn = d.qualified_name
    return best_qn


def _trace_direct_fetch(
    nargs: list[tree_sitter.Node],
    src: bytes,
    consts: dict[str, str],
    rel_file: str,
    ln: int,
    sym_qn: str,
) -> TracedHttpCall | None:
    """Evaluate a direct ``fetch(url, options?)`` call with bounded template slot lowering."""
    arg0 = nargs[0]
    options = nargs[1] if len(nargs) > 1 else None
    if arg0.type == "string":
        if options is not None:
            prop = lookup(options, "method", {}, {})
            if prop.state in ("unknown", "invalidated"):
                return _indet(rel_file, ln, "", "dynamic_method", "fetch", sym_qn)
        return None
    if arg0.type == "template_string":
        has_sub = any(ch.type == "template_substitution" for ch in arg0.children)
        ep, _ = _eval_expr_parts(arg0, src, consts, set(), allow_template_slots=True)
        lowered = _lower_template_parts(ep) if ep is not None else None
        if lowered is None:
            return _indet(rel_file, ln, "GET", "dynamic_url", "fetch", sym_qn)
        path_str, had_wildcard = lowered
        prop = lookup(options, "method", {}, {})
        method = "GET" if prop.state == "absent" else _HTTP_METHODS.get(prop.value.lower())
        if method is None:
            return _indet(rel_file, ln, "", "dynamic_method", "fetch", sym_qn)
        if had_wildcard or has_sub:
            return TracedHttpCall(rel_file, ln, method, path_str, "resolved", "", "fetch", sym_qn)
        return None
    ep, _ = _eval_expr_parts(arg0, src, consts, set(), allow_template_slots=False)
    lowered = _lower_template_parts(ep) if ep is not None else None
    if lowered is None:
        return _indet(rel_file, ln, "GET", "dynamic_url", "fetch", sym_qn)
    path_str, _ = lowered
    prop = lookup(options, "method", {}, {})
    method = "GET" if prop.state == "absent" else _HTTP_METHODS.get(prop.value.lower())
    if method is None:
        return _indet(rel_file, ln, "", "dynamic_method", "fetch", sym_qn)
    return TracedHttpCall(rel_file, ln, method, path_str, "resolved", "", "fetch", sym_qn)


def trace_http_wrapper_calls(
    file_facts: Mapping[str, FileFacts],
    resolve_ts_file: object,
    repo_root: Path | None = None,
    source_overrides: dict[str, bytes] | None = None,
    trace_files: set[str] | None = None,
) -> list[TracedHttpCall]:
    """Trace bounded 3-hop ``adapter -> transport -> fetch`` calls across TS/JS files."""
    from blastradius.ts_parser import parse_ts_tree

    trees: dict[str, tuple[tree_sitter.Tree, bytes]] = {}
    consts_by_file: dict[str, dict[str, str]] = {}
    transports_by_file: dict[str, dict[str, _TransportSpec]] = {}
    adapters_by_file: dict[str, dict[str, dict[str, _AdapterMethod]]] = {}
    default_exports: dict[str, str | None] = {}
    bound_adapter_calls: set[tuple[str, int]] = set()
    root_res = repo_root.resolve() if repo_root is not None else None

    candidate_parse: set[str] | None = None
    if trace_files is not None:
        candidate_parse = set(trace_files) & set(file_facts)
        frontier = list(candidate_parse)
        if callable(resolve_ts_file):
            for _ in range(6):
                nxt_frontier: list[str] = []
                for rf in frontier:
                    ff = file_facts.get(rf)
                    if ff is None:
                        continue
                    for imp_or_rx in (*ff.imports, *ff.reexports):
                        tgt = resolve_ts_file(rf, imp_or_rx.module)
                        if (
                            isinstance(tgt, str)
                            and tgt in file_facts
                            and tgt not in candidate_parse
                        ):
                            candidate_parse.add(tgt)
                            nxt_frontier.append(tgt)
                if not nxt_frontier:
                    break
                frontier = nxt_frontier

    iter_files = sorted(candidate_parse) if candidate_parse is not None else sorted(file_facts)
    for rel_file in iter_files:
        if (
            rel_file.endswith(_TS_EXTS)
            and not rel_file.endswith(".d.ts")
            and (raw := _read_ts_bytes(rel_file, repo_root, source_overrides, root_res))
            is not None
        ):
            try:
                raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
            tree = parse_ts_tree(rel_file, raw)
            trees[rel_file] = (tree, raw)
            c, t, a, de, bac = _collect_file_defs(rel_file, tree, raw)
            consts_by_file[rel_file], transports_by_file[rel_file] = c, t
            adapters_by_file[rel_file], default_exports[rel_file] = a, de
            bound_adapter_calls.update(bac)

    # Enrich module consts with 1-hop imported string/template constants (e.g. BASE_URL)
    # and re-evaluate top-level const templates that reference imported constants.
    if callable(resolve_ts_file):
        for _ in range(2):
            for rel_file, (tree, src) in sorted(trees.items()):
                ff = file_facts.get(rel_file)
                if ff is None:
                    continue
                cur_c = consts_by_file[rel_file]
                for imp in ff.imports:
                    tgt = resolve_ts_file(rel_file, imp.module)
                    if not isinstance(tgt, str) or tgt not in consts_by_file:
                        continue
                    tgt_c = consts_by_file[tgt]
                    for orig, alias in imp.names:
                        loc = alias or orig
                        if orig in tgt_c and loc not in cur_c:
                            cur_c[loc] = tgt_c[orig]
                upd_c, _ = _eval_block_local_consts(tree.root_node, src, cur_c)
                cur_c.update(upd_c)

    def _follow_barrel(
        tgt_file: str, sym: str, seen: set[tuple[str, str]] | None = None
    ) -> tuple[str, str]:
        cur_f, cur_s = tgt_file, sym
        visited = set(seen or ())
        visited.add((cur_f, cur_s))
        for _ in range(6):
            if cur_s == "default":
                if (de := default_exports.get(cur_f)) is not None:
                    cur_s = de
            if (
                cur_s in transports_by_file.get(cur_f, {})
                or cur_s in adapters_by_file.get(cur_f, {})
            ):
                return cur_f, cur_s
            tfacts = file_facts.get(cur_f)
            if tfacts is None or not callable(resolve_ts_file):
                return cur_f, cur_s
            moved = False
            for rx in tfacts.reexports:
                nxt = resolve_ts_file(cur_f, rx.module)
                if not isinstance(nxt, str):
                    continue
                for orig_n, al_n in rx.names:
                    if (
                        orig_n != "*"
                        and (al_n or orig_n) == cur_s
                        and (nxt, orig_n) not in visited
                    ):
                        visited.add((nxt, orig_n))
                        cur_f, cur_s = nxt, orig_n
                        moved = True
                        break
                if moved:
                    break
            if moved:
                continue
            for rx in tfacts.reexports:
                if not any(orig_n == "*" and al_n is None for orig_n, al_n in rx.names):
                    continue
                nxt = resolve_ts_file(cur_f, rx.module)
                if not isinstance(nxt, str) or (nxt, cur_s) in visited:
                    continue
                nfacts = file_facts.get(nxt)
                if (
                    cur_s in transports_by_file.get(nxt, {})
                    or cur_s in adapters_by_file.get(nxt, {})
                    or (nfacts is not None and nfacts.reexports)
                ):
                    visited.add((nxt, cur_s))
                    cur_f = nxt
                    moved = True
                    break
            if not moved:
                break
        return cur_f, cur_s

    def _resolve_import(src_file: str, symbol: str) -> tuple[str, str] | None:
        if (facts := file_facts.get(src_file)) is None or not callable(resolve_ts_file):
            return None
        for imp in facts.imports:
            if not isinstance(tgt := resolve_ts_file(src_file, imp.module), str):
                continue
            for orig, alias in imp.names:
                if (alias or orig) == symbol:
                    rsym = default_exports.get(tgt) if orig == "default" else orig
                    if rsym:
                        return _follow_barrel(tgt, rsym)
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

    bound_transport_fetches: set[tuple[str, int]] = set()
    from blastradius.extractors.nextjs_proxy import parse_app_router_catchall

    proxy_fetches: set[tuple[str, int]] = {
        (rel_f, rw.line)
        for rel_f, ff in file_facts.items()
        for rw in ff.next_rewrites
        if rw.file == rel_f and parse_app_router_catchall(rel_f) is not None
    }
    for file_adapters in adapters_by_file.values():
        for method_map in file_adapters.values():
            for am in method_map.values():
                tr = (
                    am.direct_transport
                    or transports_by_file.get(am.target_file, {}).get(am.target_fn)
                )
                if tr is None:
                    it = _resolve_import(am.target_file, am.target_fn)
                    if it is not None:
                        tr = transports_by_file.get(it[0], {}).get(it[1])
                if tr is not None and tr.url_parts is not None and tr.fetch_line > 0:
                    bound_transport_fetches.add((tr.file, tr.fetch_line))

    called_transport_fetches: set[tuple[str, int]] = set()
    results: list[TracedHttpCall] = []
    for rel_file, (tree, src) in sorted(trees.items()):
        if trace_files is not None and rel_file not in trace_files:
            continue
        consts, mod_prefix = consts_by_file[rel_file], module_path_for_file(rel_file)
        swr_imports: dict[str, str] = {}
        if (ff_cur := file_facts.get(rel_file)) is not None:
            for imp in ff_cur.imports:
                if imp.module in ("swr", "swr/immutable", "swr/mutation"):
                    for orig, alias in imp.names:
                        loc = alias or orig
                        if imp.module == "swr/immutable" and orig == "default":
                            swr_imports[loc] = "useSWRImmutable"
                        elif imp.module == "swr/mutation" and orig == "default":
                            swr_imports[loc] = "useSWRMutation"
                        elif orig == "default":
                            swr_imports[loc] = "useSWR"
                        elif orig in _SWR_NAMES:
                            swr_imports[loc] = orig
        stack: list[tuple[tree_sitter.Node, frozenset[str], dict[str, str]]] = [
            (tree.root_node, frozenset(), dict(consts))
        ]
        while stack:
            node, shadowed, cur_consts = stack.pop()
            if node.type in (*_FN_TYPES, "method_definition"):
                p_n = (
                    node.child_by_field_name("parameters")
                    or node.child_by_field_name("parameter")
                )
                p_names = _binding_names(p_n, src)
                fn_sh = shadowed | p_names
                fn_consts = {k: v for k, v in cur_consts.items() if k not in p_names}
                if (bd := node.child_by_field_name("body")) is not None:
                    stack.append((bd, fn_sh, fn_consts))
                continue
            if node.type == "statement_block":
                blk_consts, declared = _eval_block_local_consts(node, src, cur_consts)
                frozen_blk = shadowed | declared
                for ch in reversed(node.children):
                    stack.append((ch, frozen_blk, blk_consts))
                continue
            if node.type == "call_expression":
                fn_n = node.child_by_field_name("function")
                args_n = node.child_by_field_name("arguments")
                if fn_n is not None and args_n is not None:
                    ln, fn_txt = node.start_point[0] + 1, _text(fn_n, src)
                    nargs = args_n.named_children
                    if fn_txt == "fetch" and nargs:
                        if (
                            (rel_file, ln) in bound_transport_fetches
                            or (rel_file, ln) in proxy_fetches
                        ):
                            pass
                        else:
                            sym_qn = _symbol_for_line(rel_file, ln, mod_prefix, file_facts)
                            traced_fetch = _trace_direct_fetch(
                                nargs, src, cur_consts, rel_file, ln, sym_qn
                            )
                            if traced_fetch is not None:
                                results.append(traced_fetch)
                    elif (
                        swr_kind := _swr_hook_kind(fn_n, src, shadowed, swr_imports)
                    ) is not None and nargs:
                        sym_qn = _symbol_for_line(rel_file, ln, mod_prefix, file_facts)
                        results.extend(
                            _trace_swr_call(swr_kind, nargs, src, cur_consts, rel_file, ln, sym_qn)
                        )
                    elif (
                        fn_n.type == "identifier"
                        and fn_txt not in shadowed
                        and (rel_file, ln) not in bound_adapter_calls
                    ):
                        tr = transports_by_file[rel_file].get(fn_txt)
                        if tr is None:
                            it = _resolve_import(rel_file, fn_txt)
                            if it is not None:
                                tr = transports_by_file.get(it[0], {}).get(it[1])
                        if tr is not None:
                            sym_qn = _symbol_for_line(rel_file, ln, mod_prefix, file_facts)
                            sb = tuple((_ParamSlot(p),) for p in tr.params)
                            synth_am = _AdapterMethod(
                                rel_file, fn_txt, tr.params, tr.file, tr.name, sb,
                                0, (), tr,
                            )
                            traced = _resolve_call(
                                synth_am, args_n, src, cur_consts, rel_file, ln,
                                sym_qn, fn_txt, transports_by_file, _resolve_import,
                            )
                            if traced is not None:
                                results.append(traced)
                            if tr.url_parts is not None and tr.fetch_line > 0:
                                called_transport_fetches.add((tr.file, tr.fetch_line))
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
                                    sym_qn = _symbol_for_line(rel_file, ln, mod_prefix, file_facts)
                                    traced = _resolve_call(
                                        amap[mname], args_n, src, cur_consts, rel_file, ln,
                                        sym_qn, rvar, transports_by_file, _resolve_import,
                                    )
                                    if traced is not None:
                                        results.append(traced)
            for ch in reversed(node.children):
                stack.append((ch, shadowed, cur_consts))
    if called_transport_fetches:
        results = [
            r for r in results
            if not (r.receiver == "fetch" and (r.file, r.line) in called_transport_fetches)
        ]
    deduped: list[TracedHttpCall] = []
    seen_calls: set[tuple[str, int, str, str, str]] = set()
    for r in results:
        key = (r.file, r.line, r.method, r.path, r.status)
        if key not in seen_calls:
            seen_calls.add(key)
            deduped.append(r)
    return deduped


def build_wrapper_candidate_inventory(
    file_facts: Mapping[str, FileFacts],
    resolve_ts_file: object,
    repo_root: Path | None = None,
    source_overrides: dict[str, bytes] | None = None,
) -> list[WrapperCandidate]:
    """Independently derive HTTP wrapper candidates from adapter declarations and call sites.

    This is a separate derivation from ``trace_http_wrapper_calls``: it inspects
    adapter declarations that bind to transports and the call sites that invoke
    them, producing an inventory with binding provenance and confidence per
    candidate.  Used by Gate 8 to count wrapper candidates independently of the
    traced-call denominator.
    """
    from blastradius.ts_parser import parse_ts_tree

    trees: dict[str, tuple[tree_sitter.Tree, bytes]] = {}
    transports_by_file: dict[str, dict[str, _TransportSpec]] = {}
    adapters_by_file: dict[str, dict[str, dict[str, _AdapterMethod]]] = {}
    default_exports: dict[str, str | None] = {}
    root_res = repo_root.resolve() if repo_root is not None else None

    for rel_file in sorted(file_facts):
        if (
            rel_file.endswith(_TS_EXTS)
            and not rel_file.endswith(".d.ts")
            and (raw := _read_ts_bytes(rel_file, repo_root, source_overrides, root_res))
            is not None
        ):
            try:
                raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                continue
            tree = parse_ts_tree(rel_file, raw)
            trees[rel_file] = (tree, raw)
            _c, t, a, de, _bac = _collect_file_defs(rel_file, tree, raw)
            transports_by_file[rel_file] = t
            adapters_by_file[rel_file] = a
            default_exports[rel_file] = de

    def follow_barrel(
        target_file: str, symbol: str, seen: set[tuple[str, str]] | None = None
    ) -> tuple[str, str]:
        current_file, current_symbol = target_file, symbol
        visited = set(seen or ())
        visited.add((current_file, current_symbol))
        for _ in range(6):
            if current_symbol == "default" and default_exports.get(current_file):
                current_symbol = default_exports[current_file] or current_symbol
            if (
                current_symbol in transports_by_file.get(current_file, {})
                or current_symbol in adapters_by_file.get(current_file, {})
            ):
                return current_file, current_symbol
            facts = file_facts.get(current_file)
            if facts is None or not callable(resolve_ts_file):
                return current_file, current_symbol
            moved = False
            for reexport in facts.reexports:
                next_file = resolve_ts_file(current_file, reexport.module)
                if not isinstance(next_file, str):
                    continue
                for original, alias in reexport.names:
                    if original != "*" and (alias or original) == current_symbol:
                        candidate = (next_file, original)
                        if candidate not in visited:
                            visited.add(candidate)
                            current_file, current_symbol = candidate
                            moved = True
                            break
                if moved:
                    break
            if moved:
                continue
            for reexport in facts.reexports:
                if not any(
                    original == "*" and alias is None
                    for original, alias in reexport.names
                ):
                    continue
                next_file = resolve_ts_file(current_file, reexport.module)
                if not isinstance(next_file, str) or (next_file, current_symbol) in visited:
                    continue
                next_facts = file_facts.get(next_file)
                if (
                    current_symbol in transports_by_file.get(next_file, {})
                    or current_symbol in adapters_by_file.get(next_file, {})
                    or (next_facts is not None and next_facts.reexports)
                ):
                    visited.add((next_file, current_symbol))
                    current_file = next_file
                    moved = True
                    break
            if not moved:
                break
        return current_file, current_symbol

    def resolve_import(source_file: str, symbol: str) -> tuple[str, str] | None:
        facts = file_facts.get(source_file)
        if facts is None or not callable(resolve_ts_file):
            return None
        for imported in facts.imports:
            target_file = resolve_ts_file(source_file, imported.module)
            if not isinstance(target_file, str):
                continue
            for original, alias in imported.names:
                if (alias or original) != symbol:
                    continue
                target_symbol = (
                    default_exports.get(target_file) if original == "default" else original
                )
                if target_symbol:
                    return follow_barrel(target_file, target_symbol)
        return None

    # Collect every call site that invokes an adapter method (not a direct fetch).
    called_adapter_identities: set[tuple[str, str]] = set()
    for rel_file, (tree, src) in sorted(trees.items()):
        stack: list[tree_sitter.Node] = [tree.root_node]
        while stack:
            node = stack.pop()
            if node.type == "call_expression":
                fn_n = node.child_by_field_name("function")
                if fn_n is not None:
                    fn_txt = _text(fn_n, src)
                    if fn_n.type == "identifier":
                        identity = fn_txt
                        amap = adapters_by_file.get(rel_file, {})
                        if identity in amap:
                            called_adapter_identities.add((rel_file, identity))
                        else:
                            imported = resolve_import(rel_file, identity)
                            if imported and imported[1] in adapters_by_file.get(imported[0], {}):
                                called_adapter_identities.add((imported[0], imported[1]))
                    elif fn_n.type == "member_expression":
                        obj_n = fn_n.child_by_field_name("object")
                        prop_n = fn_n.child_by_field_name("property")
                        if obj_n is not None and prop_n is not None and obj_n.type == "identifier":
                            rvar = _text(obj_n, src)
                            mname = _text(prop_n, src)
                            file_adapters = adapters_by_file.get(rel_file)
                            method_map: dict[str, _AdapterMethod] | None = None
                            if file_adapters is not None:
                                method_map = file_adapters.get(rvar)
                            target = resolve_import(rel_file, rvar)
                            if method_map is None and target is not None:
                                target_map = adapters_by_file.get(target[0], {}).get(target[1])
                                if target_map is not None and mname in target_map:
                                    called_adapter_identities.add((
                                        target[0], f"{target[1]}.{mname}"
                                    ))
                            if method_map is not None and mname in method_map:
                                called_adapter_identities.add((rel_file, f"{rvar}.{mname}"))
            for ch in reversed(node.children):
                stack.append(ch)

    candidates: list[WrapperCandidate] = []
    for rel_file in sorted(adapters_by_file):
        for obj_name in sorted(adapters_by_file[rel_file]):
            method_map = adapters_by_file[rel_file][obj_name]
            for mname in sorted(method_map):
                am = method_map[mname]
                tr = (
                    am.direct_transport
                    or transports_by_file.get(am.target_file, {}).get(am.target_fn)
                )
                if tr is None:
                    imported = resolve_import(am.target_file, am.target_fn)
                    if imported is not None:
                        tr = transports_by_file.get(imported[0], {}).get(imported[1])
                if tr is None:
                    # An arbitrary object method is not an HTTP opportunity.
                    # Unresolved candidates still require transport evidence.
                    continue
                # The declaration and binding are the candidate evidence.  A
                # failed call resolution is represented by the callsite
                # candidate below, when a transport binding exists.
                method = "GET"
                endpoint = (
                    _join_url_parts(tr.url_parts) if tr and tr.url_parts else ""
                ) or ""
                wrapper_identity = (
                    f"{obj_name}.{mname}" if obj_name != mname else mname
                )
                is_called = (rel_file, wrapper_identity) in called_adapter_identities
                provenance = "direct" if am.target_file == rel_file else "via-import"
                confidence = "direct" if am.direct_transport is not None else "via-import"
                candidates.append(WrapperCandidate(
                    source_file=rel_file,
                    location=am.line,
                    wrapper_identity=wrapper_identity,
                    http_method=method,
                    endpoint=endpoint,
                    binding_provenance=provenance,
                    confidence=confidence,
                    declaration_only=not is_called,
                    resolved=False,
                    resolution_reason="not_invoked" if not is_called else "",
                ))
    # Add consumer bindings independently of successful tracing.  This is a
    # supplement to declaration evidence, never a replacement for it.  In
    # particular, unresolved calls remain in the denominator and a name such
    # as ``useOrders`` is not a hook merely because it starts with ``use``.
    callsite_candidates: dict[tuple[str, str], WrapperCandidate] = {}
    for call in trace_http_wrapper_calls(
        file_facts, resolve_ts_file, repo_root, source_overrides
    ):
        if call.receiver == "fetch":
            continue
        key = (call.file, call.receiver)
        callsite_candidates.setdefault(key, WrapperCandidate(
                source_file=call.file,
                location=call.line,
                wrapper_identity=call.receiver,
                http_method=call.method,
                endpoint=call.path,
                binding_provenance="via-import",
                confidence="direct",
                declaration_only=False,
                resolved=call.status == "resolved",
                resolution_reason=call.reason if call.status != "resolved" else "",
            ))
    existing = {(c.source_file, c.wrapper_identity) for c in candidates}
    for key, candidate in callsite_candidates.items():
        if key not in existing:
            candidates.append(candidate)
    candidates.sort(key=lambda c: (c.source_file, c.wrapper_identity, c.location))
    return candidates


def _resolve_call(
    am: _AdapterMethod, args_node: tree_sitter.Node, src: bytes, consts: dict[str, str],
    call_file: str, line: int, symbol: str, recv_var: str,
    transports_by_file: dict[str, dict[str, _TransportSpec]], resolve_import: object,
) -> TracedHttpCall | None:
    recv = (
        recv_var
        if (am.direct_transport is not None and recv_var == am.method_name)
        else f"{recv_var}.{am.method_name}"
    )
    if any(a.type == "spread_element" for a in args_node.named_children):
        return _indet(call_file, line, "", "spread_args", recv, symbol)
    call_env: dict[str, tuple[_ExprPart, ...]] = {}
    for idx, pname in enumerate(am.params):
        if idx < len(args_node.named_children):
            ep, _ = _eval_expr_parts(
                args_node.named_children[idx], src, consts, set(), allow_template_slots=True
            )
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
        return _indet(call_file, line, "", rsn, recv, symbol)

    t_env: dict[str, tuple[_ExprPart, ...]] = dict(call_env) if am.direct_transport else {}
    if am.direct_transport is None:
        for idx, tpname in enumerate(tr.params):
            if idx < len(am.arg_bindings) and (b := am.arg_bindings[idx]) is not None:
                if all(
                    not isinstance(p, _ParamSlot) or p.name in call_env or p.from_template
                    for p in b
                ):
                    t_env[tpname] = tuple(
                        x for p in b
                        for x in (
                            call_env[p.name]
                            if isinstance(p, _ParamSlot) and p.name in call_env
                            else ((_WildcardSlot(),) if isinstance(p, _ParamSlot) else (p,))
                        )
                    )

    final_parts: list[_ExprPart] = []
    for part in tr.url_parts:
        if not isinstance(part, _ParamSlot):
            final_parts.append(part)
        elif part.name in t_env:
            final_parts.extend(t_env[part.name])
        elif part.from_template:
            final_parts.append(_WildcardSlot())
        else:
            return _indet(call_file, line, "", "dynamic_url", recv, symbol)
    if (final_path := _join_url_parts(tuple(final_parts))) is None:
        return _indet(call_file, line, "", "dynamic_url", recv, symbol)

    objects = dict(zip(tr.params, am.object_args, strict=False)) if tr.file == am.file else {}
    values = {k: v[0] for k, v in t_env.items() if len(v) == 1 and isinstance(v[0], str)}
    for name in tr.invalid_params:
        objects[name] = Property("invalidated")
        values.pop(name, None)
    prop = lookup(tr.options, "method", objects, values)
    method = "GET" if prop.state == "absent" else _HTTP_METHODS.get(prop.value.lower())
    if method is None:
        return _indet(call_file, line, "", "dynamic_method", recv, symbol)
    return TracedHttpCall(call_file, line, method, final_path, "resolved", "", recv, symbol)
