"""TypeScript and JavaScript function signature contract verification."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

import tree_sitter

from blastradius.ts_parser import parse_ts_tree

if TYPE_CHECKING:
    from blastradius.contract_checks import ContractFinding, ContractStatus


@dataclass(frozen=True)
class _TsParam:
    name: str
    optional: bool
    rest: bool
    required_obj_keys: frozenset[str] | None = None


@dataclass(frozen=True)
class _TsFnSig:
    params: tuple[_TsParam, ...]
    min_pos: int
    max_pos: int | None


def _ntext(node: tree_sitter.Node, raw: bytes) -> str:
    return raw[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_inline_required_obj_keys(
    param_node: tree_sitter.Node, raw: bytes
) -> frozenset[str] | None:
    """Extract required keys for inline `{ a, b }: { a: T; b?: U }` or `{ a, b = 1 }`."""
    pat = param_node.child_by_field_name("pattern")
    if pat is None or pat.type != "object_pattern":
        return None
    pat_keys: set[str] = set()
    defaulted_keys: set[str] = set()
    for ch in pat.named_children:
        if ch.type == "rest_pattern":
            return None
        if ch.type == "shorthand_property_identifier_pattern":
            pat_keys.add(_ntext(ch, raw))
        elif ch.type == "object_assignment_pattern":
            left = ch.child_by_field_name("left")
            if left is not None and left.type == "shorthand_property_identifier_pattern":
                k = _ntext(left, raw)
                pat_keys.add(k)
                defaulted_keys.add(k)
        elif ch.type == "pair_pattern":
            key_n = ch.child_by_field_name("key")
            val_n = ch.child_by_field_name("value")
            if key_n is None:
                return None
            k = _ntext(key_n, raw).strip("'\"")
            pat_keys.add(k)
            if val_n is not None and val_n.type == "assignment_pattern":
                defaulted_keys.add(k)
        else:
            return None
    if not pat_keys:
        return None
    type_ann = param_node.child_by_field_name("type")
    if type_ann is not None:
        inner = next((c for c in type_ann.named_children if c.type == "object_type"), None)
        if inner is not None:
            req_from_type: set[str] = set()
            for mem in inner.named_children:
                if mem.type != "property_signature":
                    continue
                nm_n = mem.child_by_field_name("name")
                if nm_n is None:
                    continue
                mname = _ntext(nm_n, raw).strip("'\"")
                has_q = any(c.type == "?" for c in mem.children)
                if not has_q and mname not in defaulted_keys:
                    req_from_type.add(mname)
            return frozenset(req_from_type)
        # External type reference (interface/alias) -> avoid guessing uninspected optionality.
        return None
    return frozenset(k for k in pat_keys if k not in defaulted_keys)


def _parse_ts_formal_params(
    params_node: tree_sitter.Node | None, raw: bytes
) -> tuple[_TsFnSig | None, str | None]:
    if params_node is None:
        return None, "missing_parameters"
    params: list[_TsParam] = []
    seen_optional = False
    for ch in params_node.named_children:
        if ch.type == "rest_parameter" or any(
            gc.type == "rest_pattern" for gc in ch.named_children
        ):
            params.append(_TsParam("...rest", optional=True, rest=True))
            continue
        if ch.type not in ("required_parameter", "optional_parameter"):
            continue
        pat = ch.child_by_field_name("pattern")
        pname = _ntext(pat, raw) if pat is not None else ""
        if not params and pname == "this":
            continue
        has_default = ch.child_by_field_name("value") is not None or any(
            tok.type == "=" for tok in ch.children
        )
        is_opt = ch.type == "optional_parameter" or has_default
        if is_opt:
            seen_optional = True
        req_obj = _extract_inline_required_obj_keys(ch, raw)
        params.append(
            _TsParam(
                name=pname or f"arg{len(params)}",
                optional=is_opt,
                rest=False,
                required_obj_keys=req_obj,
            )
        )
    # Trailing required param after optional param can occur in invalid TS; keep min conservative.
    min_pos = 0
    for i, p in enumerate(params):
        if not p.optional and not p.rest:
            min_pos = i + 1
    if seen_optional and any(not p.optional and not p.rest for p in params[min_pos:]):
        min_pos = sum(1 for p in params if not p.optional and not p.rest)
    has_rest = any(p.rest for p in params)
    max_pos = None if has_rest else len(params)
    return _TsFnSig(tuple(params), min_pos, max_pos), None


def _parse_ts_callable_node(
    fn_node: tree_sitter.Node, raw: bytes
) -> tuple[_TsFnSig | None, str | None]:
    if fn_node.type in ("function_declaration", "function_signature", "function_expression"):
        return _parse_ts_formal_params(fn_node.child_by_field_name("parameters"), raw)
    if fn_node.type == "arrow_function":
        params_n = fn_node.child_by_field_name("parameters")
        if params_n is not None:
            return _parse_ts_formal_params(params_n, raw)
        single_p = fn_node.child_by_field_name("parameter")
        if single_p is not None:
            return _TsFnSig((_TsParam(_ntext(single_p, raw), False, False),), 1, 1), None
    return None, "unsupported_callable"


def extract_ts_fn_sigs(
    filepath: str, source: str
) -> tuple[dict[str, tuple[_TsFnSig, ...]], dict[str, str]]:
    """Extract exported TS/JS function & arrow signatures, handling overloads cleanly."""
    sigs: dict[str, tuple[_TsFnSig, ...]] = {}
    inelig: dict[str, str] = {}
    if not source or filepath.endswith(".d.ts"):
        return sigs, inelig
    raw = source.encode("utf-8")
    tree = parse_ts_tree(filepath, raw)

    local_defs: dict[str, _TsFnSig] = {}
    overloads: dict[str, list[_TsFnSig]] = {}
    impl_counts: dict[str, int] = {}
    exported: dict[str, str] = {}

    def _reg_decl(
        name: str, sig: _TsFnSig | None, err: str | None, *, is_ov: bool, exp: bool
    ) -> None:
        if err is not None or sig is None:
            inelig[name] = err or "unsupported_callable"
            return
        if is_ov:
            overloads.setdefault(name, []).append(sig)
        else:
            impl_counts[name] = impl_counts.get(name, 0) + 1
            if impl_counts[name] > 1:
                inelig[name] = "multiple_definitions"
                local_defs.pop(name, None)
                return
            local_defs[name] = sig
        if exp:
            exported[name] = name

    for stmt in tree.root_node.children:
        if stmt.type == "function_declaration":
            nm_n = stmt.child_by_field_name("name")
            if nm_n is not None:
                sig, err = _parse_ts_callable_node(stmt, raw)
                _reg_decl(_ntext(nm_n, raw), sig, err, is_ov=False, exp=False)
        elif stmt.type == "function_signature":
            nm_n = stmt.child_by_field_name("name")
            if nm_n is not None:
                sig, err = _parse_ts_callable_node(stmt, raw)
                _reg_decl(_ntext(nm_n, raw), sig, err, is_ov=True, exp=False)
        elif stmt.type in ("lexical_declaration", "variable_declaration"):
            for dec in stmt.named_children:
                if dec.type != "variable_declarator":
                    continue
                nm_n = dec.child_by_field_name("name")
                val_n = dec.child_by_field_name("value")
                if nm_n is not None and val_n is not None and val_n.type in (
                    "arrow_function", "function_expression"
                ):
                    sig, err = _parse_ts_callable_node(val_n, raw)
                    _reg_decl(_ntext(nm_n, raw), sig, err, is_ov=False, exp=False)
        elif stmt.type == "export_statement":
            if stmt.child_by_field_name("source") is not None:
                continue
            is_default = any(c.type == "default" for c in stmt.children)
            for ch in stmt.named_children:
                if ch.type == "function_declaration":
                    nm_n = ch.child_by_field_name("name")
                    fn_nm = _ntext(nm_n, raw) if nm_n is not None else "default"
                    sig, err = _parse_ts_callable_node(ch, raw)
                    _reg_decl(fn_nm, sig, err, is_ov=False, exp=True)
                    if is_default and fn_nm != "default":
                        exported["default"] = fn_nm
                elif ch.type == "function_signature":
                    nm_n = ch.child_by_field_name("name")
                    if nm_n is not None:
                        sig, err = _parse_ts_callable_node(ch, raw)
                        _reg_decl(_ntext(nm_n, raw), sig, err, is_ov=True, exp=True)
                elif ch.type in ("lexical_declaration", "variable_declaration"):
                    for dec in ch.named_children:
                        if dec.type != "variable_declarator":
                            continue
                        nm_n = dec.child_by_field_name("name")
                        val_n = dec.child_by_field_name("value")
                        if nm_n is not None and val_n is not None and val_n.type in (
                            "arrow_function", "function_expression"
                        ):
                            sig, err = _parse_ts_callable_node(val_n, raw)
                            _reg_decl(_ntext(nm_n, raw), sig, err, is_ov=False, exp=True)
                elif ch.type == "export_clause":
                    for sp in ch.named_children:
                        if sp.type == "export_specifier" and (
                            nm_n := sp.child_by_field_name("name")
                        ):
                            orig = _ntext(nm_n, raw)
                            al_n = sp.child_by_field_name("alias")
                            alias = _ntext(al_n, raw) if al_n is not None else orig
                            exported[alias] = orig
                elif is_default and ch.type == "identifier":
                    exported["default"] = _ntext(ch, raw)
                elif is_default and ch.type in ("arrow_function", "function_expression"):
                    sig, err = _parse_ts_callable_node(ch, raw)
                    _reg_decl("default", sig, err, is_ov=False, exp=True)

    for exp_name, local_name in sorted(exported.items()):
        if local_name in inelig:
            inelig[exp_name] = inelig[local_name]
            continue
        if local_name in overloads:
            sigs[exp_name] = tuple(overloads[local_name])
        elif local_name in local_defs:
            sigs[exp_name] = (local_defs[local_name],)
    return sigs, inelig


def _binds_ts_sig(
    sig: _TsFnSig, arg_count: int, obj_lit_keys_by_idx: Mapping[int, frozenset[str]]
) -> tuple[bool, str]:
    if arg_count < sig.min_pos:
        missing = sig.params[arg_count].name if arg_count < len(sig.params) else "arg"
        return False, f"missing required argument {missing!r} ({arg_count} < {sig.min_pos})"
    if sig.max_pos is not None and arg_count > sig.max_pos:
        return False, f"too many arguments ({arg_count} > {sig.max_pos})"
    for idx, req_keys in ((i, p.required_obj_keys) for i, p in enumerate(sig.params)):
        if req_keys and idx in obj_lit_keys_by_idx:
            missing_keys = sorted(req_keys - obj_lit_keys_by_idx[idx])
            if missing_keys:
                return (
                    False,
                    f"missing required property {missing_keys[0]!r} in argument {idx + 1}",
                )
    return True, ""


def _binds_any_ts_overload(
    sig_tuple: tuple[_TsFnSig, ...],
    arg_count: int,
    obj_lit_keys_by_idx: Mapping[int, frozenset[str]],
) -> tuple[bool, str]:
    first_err = ""
    for sig in sig_tuple:
        ok, err = _binds_ts_sig(sig, arg_count, obj_lit_keys_by_idx)
        if ok:
            return True, ""
        if not first_err:
            first_err = err
    return False, first_err or "signature_mismatch"


def _collect_ts_pattern_names(node: tree_sitter.Node, raw: bytes, out: set[str]) -> None:
    if node.type == "identifier":
        out.add(_ntext(node, raw))
        return
    for ch in node.named_children:
        if ch.type == "pair_pattern":
            val = ch.child_by_field_name("value")
            if val is not None:
                _collect_ts_pattern_names(val, raw, out)
        else:
            _collect_ts_pattern_names(ch, raw, out)


def _iter_ts_calls(
    node: tree_sitter.Node,
    raw: bytes,
    local_scope: frozenset[str],
    out: list[tuple[tree_sitter.Node, frozenset[str]]],
    *,
    is_root: bool = False,
) -> None:
    if node.type == "call_expression":
        out.append((node, local_scope))
    if not is_root and node.type in (
        "function_declaration", "function_expression", "arrow_function", "method_definition"
    ):
        fn_scope = set(local_scope)
        params_n = node.child_by_field_name("parameters")
        if params_n is not None:
            for p in params_n.named_children:
                pat = p.child_by_field_name("pattern")
                if pat is not None:
                    _collect_ts_pattern_names(pat, raw, fn_scope)
                elif p.type == "rest_parameter":
                    for gc in p.named_children:
                        _collect_ts_pattern_names(gc, raw, fn_scope)
        single_p = node.child_by_field_name("parameter")
        if single_p is not None:
            fn_scope.add(_ntext(single_p, raw))
        body = node.child_by_field_name("body")
        if body is not None:
            _iter_ts_calls(body, raw, frozenset(fn_scope), out)
        return
    # Track inner lexical declarations inside blocks (excluding root module imports).
    inner_scope = set(local_scope)
    if not is_root and node.type in ("statement_block", "block"):
        for st in node.named_children:
            if st.type in ("lexical_declaration", "variable_declaration"):
                for dec in st.named_children:
                    if dec.type == "variable_declarator" and (
                        nm_n := dec.child_by_field_name("name")
                    ):
                        _collect_ts_pattern_names(nm_n, raw, inner_scope)
            elif st.type in ("function_declaration", "class_declaration") and (
                nm_n := st.child_by_field_name("name")
            ):
                inner_scope.add(_ntext(nm_n, raw))
    cur_scope = frozenset(inner_scope)
    for ch in node.named_children:
        _iter_ts_calls(ch, raw, cur_scope, out)


def _extract_call_args(
    call_node: tree_sitter.Node, raw: bytes
) -> tuple[bool, int, dict[int, frozenset[str]]]:
    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return False, 0, {}
    obj_keys: dict[int, frozenset[str]] = {}
    count = 0
    for idx, ch in enumerate(args_node.named_children):
        if ch.type == "spread_element":
            return True, count, obj_keys
        if ch.type == "object":
            keys: set[str] = set()
            has_spread = False
            for prop in ch.named_children:
                if prop.type == "spread_element":
                    has_spread = True
                    break
                if prop.type == "shorthand_property_identifier":
                    keys.add(_ntext(prop, raw))
                elif prop.type == "pair" and (kn := prop.child_by_field_name("key")) is not None:
                    keys.add(_ntext(kn, raw).strip("'\""))
            if not has_spread:
                obj_keys[idx] = frozenset(keys)
        count += 1
    return False, count, obj_keys


def _match_ts_call(
    call_node: tree_sitter.Node,
    raw: bytes,
    local_scope: frozenset[str],
    sym_matching: Mapping[str, str],
    ns_aliases: Mapping[str, str],
    producer_file: str,
) -> str | None:
    fn = call_node.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "identifier":
        nm = _ntext(fn, raw)
        if nm not in local_scope and nm in sym_matching:
            return sym_matching[nm]
        return None
    if fn.type == "member_expression":
        obj = fn.child_by_field_name("object")
        prop = fn.child_by_field_name("property")
        if obj is not None and prop is not None and obj.type == "identifier":
            obj_nm = _ntext(obj, raw)
            if obj_nm not in local_scope and ns_aliases.get(obj_nm) == producer_file:
                return _ntext(prop, raw)
    return None


def check_ts_function_signature_contracts(
    producer_file: str,
    old_src: str,
    new_src: str,
    consumer_sources: Mapping[str, str],
    imported_module_aliases: Mapping[str, Mapping[str, tuple[str, str]]],
    *,
    old_consumer_sources: Mapping[str, str] | None = None,
    old_imported_module_aliases: Mapping[str, Mapping[str, tuple[str, str]]] | None = None,
    module_namespaces: Mapping[str, Mapping[str, str]] | None = None,
    old_module_namespaces: Mapping[str, Mapping[str, str]] | None = None,
    producer_exists: bool | None = None,
) -> list[ContractFinding]:
    """Compare pre/post TS/JS exported function signatures against imported/barrel callers."""
    from blastradius.contract_checks import ContractFinding

    old_sigs, old_inelig = extract_ts_fn_sigs(producer_file, old_src)
    new_sigs, new_inelig = extract_ts_fn_sigs(producer_file, new_src)
    if not old_sigs and not new_sigs:
        return []

    findings: list[ContractFinding] = []
    for cfile, csrc in sorted(consumer_sources.items()):
        matching = {
            loc: orig
            for loc, (tgt, orig) in imported_module_aliases.get(cfile, {}).items()
            if tgt == producer_file
        }
        ns_map = (module_namespaces or {}).get(cfile, {})
        has_ns = producer_file in ns_map.values()
        if not matching and not has_ns:
            continue

        raw = csrc.encode("utf-8")
        tree = parse_ts_tree(cfile, raw)
        calls: list[tuple[tree_sitter.Node, frozenset[str]]] = []
        _iter_ts_calls(tree.root_node, raw, frozenset(), calls, is_root=True)

        old_broken: Counter[tuple[str, int]] = Counter()
        old_csrc = (old_consumer_sources or {}).get(cfile)
        if old_csrc is not None:
            o_raw = old_csrc.encode("utf-8")
            o_tree = parse_ts_tree(cfile, o_raw)
            o_matching = {
                loc: orig
                for loc, (tgt, orig) in (
                    old_imported_module_aliases or imported_module_aliases
                )
                .get(cfile, {})
                .items()
                if tgt == producer_file
            }
            o_ns_map = (old_module_namespaces or module_namespaces or {}).get(cfile, {})
            o_calls: list[tuple[tree_sitter.Node, frozenset[str]]] = []
            _iter_ts_calls(o_tree.root_node, o_raw, frozenset(), o_calls, is_root=True)
            for onode, olocal in o_calls:
                oorig = _match_ts_call(
                    onode, o_raw, olocal, o_matching, o_ns_map, producer_file
                )
                if oorig is None or oorig not in old_sigs:
                    continue
                ospread, ocount, oobjs = _extract_call_args(onode, o_raw)
                if not ospread:
                    ok_old, _ = _binds_any_ts_overload(old_sigs[oorig], ocount, oobjs)
                    if not ok_old:
                        old_broken[(oorig, ocount)] += 1

        for node, local_sc in calls:
            orig = _match_ts_call(node, raw, local_sc, matching, ns_map, producer_file)
            if orig is None:
                continue
            if (
                orig not in old_sigs
                and orig not in new_sigs
                and orig not in old_inelig
                and orig not in new_inelig
            ):
                continue
            ln = node.start_point[0] + 1
            ev = {"function": orig, "producer_file": producer_file}
            has_spread, arg_cnt, obj_keys = _extract_call_args(node, raw)

            if orig in old_inelig or orig in new_inelig:
                rsn = new_inelig.get(orig) or old_inelig.get(orig) or "ineligible_producer"
                findings.append(
                    ContractFinding("ts_function_signature", "indeterminate", cfile, ln, rsn, ev)
                )
            elif orig not in old_sigs:
                if orig not in new_sigs:
                    if producer_exists is not False and new_src:
                        findings.append(
                            ContractFinding(
                                "ts_function_signature",
                                "confirmed_break",
                                cfile,
                                ln,
                                f"missing symbol {orig!r} in {producer_file}",
                                ev,
                            )
                        )
                    continue
                if has_spread:
                    findings.append(
                        ContractFinding(
                            "ts_function_signature", "indeterminate", cfile, ln, "call_spread", ev
                        )
                    )
                else:
                    ok_n, err_n = _binds_any_ts_overload(new_sigs[orig], arg_cnt, obj_keys)
                    st_n: ContractStatus = "compatible" if ok_n else "confirmed_break"
                    findings.append(
                        ContractFinding(
                            "ts_function_signature",
                            st_n,
                            cfile,
                            ln,
                            "signature_compatible" if ok_n else err_n,
                            ev,
                        )
                    )
            elif orig not in new_sigs:
                if has_spread:
                    findings.append(
                        ContractFinding(
                            "ts_function_signature", "indeterminate", cfile, ln, "call_spread", ev
                        )
                    )
                else:
                    findings.append(
                        ContractFinding(
                            "ts_function_signature",
                            "confirmed_break",
                            cfile,
                            ln,
                            f"deleted declaration {orig!r} in {producer_file}",
                            ev,
                        )
                    )
            elif has_spread:
                findings.append(
                    ContractFinding(
                        "ts_function_signature", "indeterminate", cfile, ln, "call_spread", ev
                    )
                )
            else:
                ok_new, err_new = _binds_any_ts_overload(new_sigs[orig], arg_cnt, obj_keys)
                if ok_new:
                    findings.append(
                        ContractFinding(
                            "ts_function_signature",
                            "compatible",
                            cfile,
                            ln,
                            "signature_compatible",
                            ev,
                        )
                    )
                elif old_csrc is not None and old_broken[(orig, arg_cnt)] > 0:
                    old_broken[(orig, arg_cnt)] -= 1
                    findings.append(
                        ContractFinding(
                            "ts_function_signature",
                            "indeterminate",
                            cfile,
                            ln,
                            "pre_existing_mismatch",
                            ev,
                        )
                    )
                elif (
                    old_csrc is None
                    and not _binds_any_ts_overload(old_sigs[orig], arg_cnt, obj_keys)[0]
                ):
                    findings.append(
                        ContractFinding(
                            "ts_function_signature",
                            "indeterminate",
                            cfile,
                            ln,
                            "pre_existing_mismatch",
                            ev,
                        )
                    )
                else:
                    findings.append(
                        ContractFinding(
                            "ts_function_signature", "confirmed_break", cfile, ln, err_new, ev
                        )
                    )
    return findings
