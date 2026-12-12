"""Closed-type TSX prop contract checker and untyped JSX unused-prop observer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import tree_sitter

from blastradius.ts_parser import parse_ts_tree
from blastradius.tsx_type_props import (
    TsxTypeContext,
    collect_file_types,
    extract_fc_type_arg,
    resolve_type_node,
    ts_node_text,
)

if TYPE_CHECKING:
    from blastradius.contract_checks import ContractFinding


@dataclass(frozen=True)
class _JsxPropsContract:
    kind: Literal["closed", "untyped", "indeterminate"]
    required: frozenset[str] = frozenset()
    allowed: frozenset[str] = frozenset()
    read_props: frozenset[str] = frozenset()
    reason: str = ""


def _inspect_component_params(
    filepath: str,
    p_n: tree_sitter.Node | None,
    b_n: tree_sitter.Node | None,
    type_ctx: TsxTypeContext,
    *,
    fc_type_node: tree_sitter.Node | None = None,
    var_type_err: str | None = None,
) -> _JsxPropsContract:
    src = type_ctx.src
    defaulted, read_props, has_rest = set(), set(), False
    type_ann: tree_sitter.Node | None = None
    if p_n is not None and p_n.named_children:
        p0 = p_n.named_children[0]
        pat, type_ann = p0.child_by_field_name("pattern") or p0, p0.child_by_field_name("type")
        if pat.type == "object_pattern":
            for ch in pat.named_children:
                if ch.type == "rest_pattern":
                    has_rest = True
                elif ch.type == "shorthand_property_identifier_pattern":
                    read_props.add(ts_node_text(ch, src))
                elif ch.type == "pair_pattern" and (k := ch.child_by_field_name("key")):
                    read_props.add(ts_node_text(k, src))
                elif ch.type == "object_assignment_pattern" and (
                    lf := ch.child_by_field_name("left")
                ):
                    pn = ts_node_text(lf, src)
                    read_props.add(pn)
                    defaulted.add(pn)
        elif pat.type == "identifier" and b_n is not None:
            pident = ts_node_text(pat, src)
            for tok in ts_node_text(b_n, src).split(f"{pident}.")[1:]:
                if ident := "".join(c for c in tok if c.isalnum() or c == "_"):
                    read_props.add(ident)
    elif fc_type_node is None and var_type_err is None:
        return _JsxPropsContract("untyped" if filepath.endswith((".jsx", ".js")) else "closed")
    if has_rest:
        return _JsxPropsContract("indeterminate", reason="props_rest_spread")
    if var_type_err is not None:
        return _JsxPropsContract("indeterminate", reason=var_type_err)
    param_tn = (
        (type_ann.named_children[0] if type_ann.named_children else type_ann)
        if type_ann is not None
        else None
    )
    if fc_type_node is not None and param_tn is not None:
        if ts_node_text(fc_type_node, src) != ts_node_text(param_tn, src):
            return _JsxPropsContract("indeterminate", reason="conflicting_props_type")
    tn = fc_type_node if fc_type_node is not None else param_tn
    if tn is not None:
        ok, req, allowed, rsn = resolve_type_node(tn, type_ctx)
        if not ok:
            return _JsxPropsContract("indeterminate", reason=rsn)
        return _JsxPropsContract(
            "closed", frozenset(req - defaulted),
            frozenset(set(allowed) | ({"children"} if fc_type_node is not None else set())),
            frozenset(read_props)
        )
    if filepath.endswith((".jsx", ".js")):
        return _JsxPropsContract("untyped", read_props=frozenset(read_props))
    return _JsxPropsContract("indeterminate", reason="untyped_tsx_component")


def _collect_jsx_components(
    filepath: str,
    source: str,
    extra_sources: dict[str, str] | None = None,
) -> dict[str, _JsxPropsContract]:
    src = source.encode("utf-8")
    tree = parse_ts_tree(filepath, src)
    extra = extra_sources or {}
    local_decls, imported, _ = collect_file_types(filepath, tree, src, extra)
    type_ctx = TsxTypeContext(filepath, src, local_decls, imported, extra, {})
    out: dict[str, _JsxPropsContract] = {}
    default_refs: list[str] = []
    export_aliases: list[tuple[str, str]] = []

    for child in tree.root_node.children:
        is_exp = child.type == "export_statement"
        is_def = is_exp and any(c.type == "default" for c in child.children)
        node = child.child_by_field_name("declaration") if is_exp else child
        if is_exp and node is None:
            if is_def:
                fn_expr = next(
                    (
                        c
                        for c in child.named_children
                        if c.type in ("function_expression", "arrow_function")
                    ),
                    None,
                )
                if fn_expr is not None:
                    out["default"] = _inspect_component_params(
                        filepath,
                        fn_expr.child_by_field_name("parameters"),
                        fn_expr.child_by_field_name("body"),
                        type_ctx,
                    )
                elif (val := child.child_by_field_name("value")) and val.type == "identifier":
                    default_refs.append(ts_node_text(val, src))
                elif val is not None and val.type == "call_expression":
                    ft = ts_node_text(val.child_by_field_name("function") or val, src)
                    out["default"] = _JsxPropsContract(
                        "indeterminate", reason=f"wrapped_component:{ft}"
                    )
            elif child.child_by_field_name("source") is None:
                ec = next((c for c in child.named_children if c.type == "export_clause"), None)
                if ec is not None:
                    for sp in ec.named_children:
                        if sp.type == "export_specifier" and (
                            nm_n := sp.child_by_field_name("name")
                        ):
                            al_n = sp.child_by_field_name("alias")
                            orig_s = ts_node_text(nm_n, src)
                            alias_s = ts_node_text(al_n or nm_n, src)
                            export_aliases.append((orig_s, alias_s))
            continue
        if node is None:
            continue
        if node.type == "function_declaration":
            comp = _inspect_component_params(
                filepath,
                node.child_by_field_name("parameters"),
                node.child_by_field_name("body"),
                type_ctx,
            )
            if (nm := node.child_by_field_name("name")) is not None:
                out[ts_node_text(nm, src)] = comp
            if is_def:
                out["default"] = comp
        elif node.type in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                if d.type == "variable_declarator" and nm and val:
                    cname = ts_node_text(nm, src)
                    if val.type in ("arrow_function", "function_expression"):
                        fc_tn, var_err = extract_fc_type_arg(d, src)
                        out[cname] = _inspect_component_params(
                            filepath,
                            val.child_by_field_name("parameters"),
                            val.child_by_field_name("body"),
                            type_ctx,
                            fc_type_node=fc_tn,
                            var_type_err=var_err,
                        )
                    elif val.type == "call_expression":
                        ft = ts_node_text(val.child_by_field_name("function") or val, src)
                        out[cname] = _JsxPropsContract(
                            "indeterminate", reason=f"wrapped_component:{ft}"
                        )
    for ref in default_refs:
        if ref in out:
            out["default"] = out[ref]
    for orig, alias in export_aliases:
        if orig in out:
            out[alias] = out[orig]
    return out


def check_jsx_prop_contracts(
    producer_file: str,
    old_src: str,
    new_src: str,
    consumer_sources: dict[str, str],
    imported_components: dict[str, dict[str, tuple[str, str]]],
    *,
    old_type_sources: dict[str, str] | None = None,
    new_type_sources: dict[str, str] | None = None,
) -> list[ContractFinding]:
    """Check closed-type TSX prop contracts and untyped JSX unused-prop observations."""
    from blastradius.contract_checks import ContractFinding

    old_comps = _collect_jsx_components(producer_file, old_src, old_type_sources)
    new_comps = _collect_jsx_components(producer_file, new_src, new_type_sources)
    findings: list[ContractFinding] = []
    for cfile, csrc in sorted(consumer_sources.items()):
        cmap = {
            loc: orig
            for loc, (tgt, orig) in imported_components.get(cfile, {}).items()
            if tgt == producer_file
        }
        if not cmap:
            continue
        raw = csrc.encode("utf-8")
        stack = [parse_ts_tree(cfile, raw).root_node]
        while stack:
            n = stack.pop()
            open_node: tree_sitter.Node | None = None
            has_jsx_children = False
            if n.type == "jsx_element":
                for ch in n.children:
                    if ch.type == "jsx_opening_element" and open_node is None:
                        open_node = ch
                    elif ch.type in (
                        "jsx_element",
                        "jsx_self_closing_element",
                        "jsx_expression",
                        "jsx_fragment",
                    ):
                        has_jsx_children = True
                    elif ch.type == "jsx_text" and ts_node_text(ch, raw).strip():
                        has_jsx_children = True
            elif n.type == "jsx_self_closing_element":
                open_node = n

            if open_node is not None and (nm := open_node.child_by_field_name("name")):
                if (loc := ts_node_text(nm, raw)) in cmap:
                    orig, ln = cmap[loc], open_node.start_point[0] + 1
                    ev = {"component": orig, "producer_file": producer_file}
                    old_c, new_c = old_comps.get(orig), new_comps.get(orig)
                    if old_c is not None and new_c is None:
                        findings.append(
                            ContractFinding(
                                "jsx_props",
                                "confirmed_break" if old_c.kind == "closed" else "indeterminate",
                                cfile,
                                ln,
                                f"deleted component {orig!r} in {producer_file}",
                                ev,
                            )
                        )
                    elif old_c is not None and new_c is not None:
                        has_sp = any(
                            c.type == "jsx_expression" and "..." in ts_node_text(c, raw)
                            for c in open_node.children
                        )
                        passed = {
                            ts_node_text(ch.named_children[0], raw)
                            for ch in open_node.children
                            if ch.type == "jsx_attribute"
                            and ch.named_children
                            and ts_node_text(ch.named_children[0], raw) not in ("key", "ref")
                        }
                        if has_jsx_children:
                            passed.add("children")
                        if has_sp or "indeterminate" in (old_c.kind, new_c.kind):
                            rsn = (
                                "jsx_spread"
                                if has_sp
                                else (new_c.reason or old_c.reason or "indeterminate_props")
                            )
                            findings.append(
                                ContractFinding("jsx_props", "indeterminate", cfile, ln, rsn, ev)
                            )
                        elif new_c.kind == "untyped":
                            dropped = sorted(
                                p
                                for p in passed
                                if p in old_c.read_props and p not in new_c.read_props
                            )
                            if dropped:
                                findings.append(
                                    ContractFinding(
                                        "unused_prop_observation",
                                        "indeterminate",
                                        cfile,
                                        ln,
                                        f"prop(s) {dropped} no longer read",
                                        {**ev, "unused_props": dropped},
                                    )
                                )
                            else:
                                findings.append(
                                    ContractFinding(
                                        "jsx_props",
                                        "compatible",
                                        cfile,
                                        ln,
                                        "untyped_jsx_compatible",
                                        ev,
                                    )
                                )
                        elif old_c.kind == "closed" and new_c.kind == "closed":
                            old_ok = (
                                old_c.required.issubset(passed) and passed.issubset(old_c.allowed)
                            )
                            rem = sorted(passed - new_c.allowed)
                            miss = sorted(new_c.required - passed)
                            if old_ok and (rem or miss):
                                msg = "; ".join(
                                    ([f"removed {rem}"] if rem else [])
                                    + ([f"missing {miss}"] if miss else [])
                                )
                                findings.append(
                                    ContractFinding(
                                        "jsx_props", "confirmed_break", cfile, ln, msg, ev
                                    )
                                )
                            elif not rem and not miss:
                                findings.append(
                                    ContractFinding(
                                        "jsx_props",
                                        "compatible",
                                        cfile,
                                        ln,
                                        "jsx_props_compatible",
                                        ev,
                                    )
                                )
                            else:
                                findings.append(
                                    ContractFinding(
                                        "jsx_props",
                                        "indeterminate",
                                        cfile,
                                        ln,
                                        "pre_existing_mismatch",
                                        ev,
                                    )
                                )
            stack.extend(reversed(n.children))
    return findings
