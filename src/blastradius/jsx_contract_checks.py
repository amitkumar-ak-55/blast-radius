"""Closed-type TSX prop contract checker and untyped JSX unused-prop observer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import tree_sitter

from blastradius.ts_parser import parse_ts_tree

if TYPE_CHECKING:
    from blastradius.contract_checks import ContractFinding


@dataclass(frozen=True)
class _JsxPropsContract:
    kind: Literal["closed", "untyped", "indeterminate"]
    required: frozenset[str] = frozenset()
    allowed: frozenset[str] = frozenset()
    read_props: frozenset[str] = frozenset()
    reason: str = ""


def _ts_text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _inspect_component_params(
    filepath: str,
    p_n: tree_sitter.Node | None,
    b_n: tree_sitter.Node | None,
    type_bodies: dict[str, tree_sitter.Node],
    src: bytes,
) -> _JsxPropsContract:
    if p_n is None or not p_n.named_children:
        return _JsxPropsContract("untyped" if filepath.endswith((".jsx", ".js")) else "closed")
    p0 = p_n.named_children[0]
    pat, type_ann = p0.child_by_field_name("pattern") or p0, p0.child_by_field_name("type")
    defaulted, read_props, has_rest = set(), set(), False
    if pat.type == "object_pattern":
        for ch in pat.named_children:
            if ch.type == "rest_pattern":
                has_rest = True
            elif ch.type == "shorthand_property_identifier_pattern":
                read_props.add(_ts_text(ch, src))
            elif ch.type == "pair_pattern" and (k := ch.child_by_field_name("key")):
                read_props.add(_ts_text(k, src))
            elif ch.type == "object_assignment_pattern" and (lf := ch.child_by_field_name("left")):
                pn = _ts_text(lf, src)
                read_props.add(pn)
                defaulted.add(pn)
    elif pat.type == "identifier" and b_n is not None:
        pident = _ts_text(pat, src)
        for tok in _ts_text(b_n, src).split(f"{pident}.")[1:]:
            if ident := "".join(c for c in tok if c.isalnum() or c == "_"):
                read_props.add(ident)
    if has_rest:
        return _JsxPropsContract("indeterminate", reason="props_rest_spread")
    if type_ann is not None:
        tn = type_ann.named_children[0] if type_ann.named_children else type_ann
        if tn.type == "type_identifier":
            if (tname := _ts_text(tn, src)) not in type_bodies:
                return _JsxPropsContract("indeterminate", reason="unresolved_props_type")
            tn = type_bodies[tname]
        if tn.type not in ("object_type", "interface_body"):
            return _JsxPropsContract("indeterminate", reason="non_closed_props_type")
        req, allowed = set(), set()
        for ch in tn.named_children:
            if ch.type == "index_signature":
                return _JsxPropsContract("indeterminate", reason="open_index_signature")
            if ch.type == "property_signature" and (nm := ch.child_by_field_name("name")):
                pn = _ts_text(nm, src).strip("'\"")
                allowed.add(pn)
                opt = any(c.type == "?" or _ts_text(c, src) == "?" for c in ch.children)
                if not opt and pn not in defaulted:
                    req.add(pn)
        return _JsxPropsContract(
            "closed", frozenset(req), frozenset(allowed), frozenset(read_props)
        )
    if filepath.endswith((".jsx", ".js")):
        return _JsxPropsContract("untyped", read_props=frozenset(read_props))
    return _JsxPropsContract("indeterminate", reason="untyped_tsx_component")


def _collect_jsx_components(filepath: str, source: str) -> dict[str, _JsxPropsContract]:
    src = source.encode("utf-8")
    tree = parse_ts_tree(filepath, src)
    type_bodies: dict[str, tree_sitter.Node] = {}
    out: dict[str, _JsxPropsContract] = {}
    for n in tree.root_node.children:
        nm = n.child_by_field_name("name")
        if n.type == "interface_declaration" and nm and (bd := n.child_by_field_name("body")):
            type_bodies[_ts_text(nm, src)] = bd
        elif n.type == "type_alias_declaration" and nm and (v := n.child_by_field_name("value")):
            if v.type == "object_type":
                type_bodies[_ts_text(nm, src)] = v

    for child in tree.root_node.children:
        node = (
            child.child_by_field_name("declaration")
            if child.type == "export_statement"
            else child
        )
        if node is None:
            continue
        if node.type == "function_declaration" and (nm := node.child_by_field_name("name")):
            out[_ts_text(nm, src)] = _inspect_component_params(
                filepath,
                node.child_by_field_name("parameters"),
                node.child_by_field_name("body"),
                type_bodies,
                src,
            )
        elif node.type in ("lexical_declaration", "variable_declaration"):
            for d in node.named_children:
                nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                if d.type == "variable_declarator" and nm and val:
                    if val.type in ("arrow_function", "function_expression"):
                        out[_ts_text(nm, src)] = _inspect_component_params(
                            filepath,
                            val.child_by_field_name("parameters"),
                            val.child_by_field_name("body"),
                            type_bodies,
                            src,
                        )
                    elif val.type == "call_expression":
                        ft = _ts_text(val.child_by_field_name("function") or val, src)
                        out[_ts_text(nm, src)] = _JsxPropsContract(
                            "indeterminate", reason=f"wrapped_component:{ft}"
                        )
    return out


def check_jsx_prop_contracts(
    producer_file: str,
    old_src: str,
    new_src: str,
    consumer_sources: dict[str, str],
    imported_components: dict[str, dict[str, tuple[str, str]]],
) -> list[ContractFinding]:
    """Check closed-type TSX prop contracts and untyped JSX unused-prop observations."""
    from blastradius.contract_checks import ContractFinding

    old_comps = _collect_jsx_components(producer_file, old_src)
    new_comps = _collect_jsx_components(producer_file, new_src)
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
                    elif ch.type == "jsx_text" and _ts_text(ch, raw).strip():
                        has_jsx_children = True
            elif n.type == "jsx_self_closing_element":
                open_node = n

            if open_node is not None and (nm := open_node.child_by_field_name("name")):
                if (loc := _ts_text(nm, raw)) in cmap:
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
                            c.type == "jsx_expression" and "..." in _ts_text(c, raw)
                            for c in open_node.children
                        )
                        passed = {
                            _ts_text(ch.named_children[0], raw)
                            for ch in open_node.children
                            if ch.type == "jsx_attribute"
                            and ch.named_children
                            and _ts_text(ch.named_children[0], raw) not in ("key", "ref")
                        }
                        if has_jsx_children:
                            passed.add("children")
                        if has_sp or "indeterminate" in (old_c.kind, new_c.kind):
                            rsn = "jsx_spread" if has_sp else (
                                new_c.reason or old_c.reason or "indeterminate_props"
                            )
                            findings.append(
                                ContractFinding("jsx_props", "indeterminate", cfile, ln, rsn, ev)
                            )
                        elif new_c.kind == "untyped":
                            dropped = sorted(
                                p for p in passed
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
                                        "jsx_props", "compatible", cfile, ln,
                                        "untyped_jsx_compatible", ev,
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
                                        "jsx_props", "compatible", cfile, ln,
                                        "jsx_props_compatible", ev,
                                    )
                                )
                            else:
                                findings.append(
                                    ContractFinding(
                                        "jsx_props", "indeterminate", cfile, ln,
                                        "pre_existing_mismatch", ev,
                                    )
                                )
            stack.extend(reversed(n.children))
    return findings
