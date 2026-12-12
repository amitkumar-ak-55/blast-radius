"""Conservative closed-type prop resolution for TSX components."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath

import tree_sitter

from blastradius.ts_parser import parse_ts_tree

_FC_NAMES = frozenset({"React.FC", "FC", "React.FunctionComponent", "FunctionComponent"})
_TS_TYPE_EXTS = (".ts", ".tsx", ".d.ts", "/index.ts", "/index.tsx")

ParsedFileTypes = tuple[dict[str, tree_sitter.Node], dict[str, str], bytes]


@dataclass(frozen=True)
class TsxTypeContext:
    """Resolved same-file and 1-hop relative type declarations for a TSX producer."""

    filepath: str
    src: bytes
    local_decls: dict[str, tree_sitter.Node]
    imported: dict[str, tuple[str, str]]
    extra_sources: dict[str, str]
    parsed_extra: dict[str, ParsedFileTypes]


def ts_node_text(node: tree_sitter.Node, src: bytes) -> str:
    return src[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def resolve_rel_ts_path(
    from_file: str,
    spec: str,
    extra_sources: dict[str, str],
) -> str | None:
    """Resolve a static relative TS import specifier against in-memory repo sources."""
    if not (spec.startswith("./") or spec.startswith("../")):
        return None
    parts: list[str] = list(PurePosixPath(from_file).parent.parts)
    for seg in spec.replace("\\", "/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not parts or parts == ["."]:
                return None
            parts.pop()
        else:
            parts.append(seg)
    base = "/".join(p for p in parts if p != ".")
    cands = [base, *(f"{base}{ext}" for ext in _TS_TYPE_EXTS)]
    for jext in (".js", ".jsx"):
        if base.endswith(jext):
            stem = base[: -len(jext)]
            cands.extend((f"{stem}.ts", f"{stem}.tsx"))
    for c in cands:
        if c in extra_sources:
            return c
    return None


def collect_file_types(
    filepath: str,
    tree: tree_sitter.Tree,
    src: bytes,
    extra_sources: dict[str, str],
) -> tuple[dict[str, tree_sitter.Node], dict[str, tuple[str, str]], dict[str, str]]:
    """Collect local type declarations, relative named type imports, and type exports."""
    decls: dict[str, tree_sitter.Node] = {}
    imported: dict[str, tuple[str, str]] = {}
    exported: dict[str, str] = {}
    for stmt in tree.root_node.children:
        if stmt.type == "import_statement":
            src_n = stmt.child_by_field_name("source")
            if src_n is None:
                continue
            spec = ts_node_text(src_n, src).strip("'\"")
            tgt = resolve_rel_ts_path(filepath, spec, extra_sources)
            if tgt is None:
                continue
            clause = next((c for c in stmt.named_children if c.type == "import_clause"), None)
            ni = (
                next((c for c in clause.named_children if c.type == "named_imports"), None)
                if clause is not None
                else None
            )
            if ni is None:
                continue
            for sp in ni.named_children:
                if sp.type == "import_specifier" and (orig_n := sp.child_by_field_name("name")):
                    orig = ts_node_text(orig_n, src)
                    alias_n = sp.child_by_field_name("alias")
                    alias = ts_node_text(alias_n, src) if alias_n is not None else orig
                    imported[alias] = (tgt, orig)
            continue
        is_exp = stmt.type == "export_statement"
        node = stmt.child_by_field_name("declaration") if is_exp else stmt
        if is_exp and node is None and stmt.child_by_field_name("source") is None:
            ec = next((c for c in stmt.named_children if c.type == "export_clause"), None)
            if ec is not None:
                for sp in ec.named_children:
                    if sp.type == "export_specifier" and (nm_n := sp.child_by_field_name("name")):
                        al_n = sp.child_by_field_name("alias")
                        exported[ts_node_text(al_n or nm_n, src)] = ts_node_text(nm_n, src)
            continue
        if node is not None and node.type in ("interface_declaration", "type_alias_declaration"):
            if (nm := node.child_by_field_name("name")) is not None:
                tname = ts_node_text(nm, src)
                decls[tname] = node
                if is_exp:
                    exported[tname] = tname
    return decls, imported, exported


def resolve_type_node(
    node: tree_sitter.Node,
    ctx: TsxTypeContext,
    hop: int = 0,
    visiting: frozenset[tuple[str, str]] = frozenset(),
) -> tuple[bool, frozenset[str], frozenset[str], str]:
    """Resolve a closed object/interface/alias type node, or abstain cleanly."""
    if len(visiting) > 16:
        return (False, frozenset(), frozenset(), "recursive_props_type")
    nt, src = node.type, ctx.src
    if nt in ("object_type", "interface_body"):
        req: set[str] = set()
        allowed: set[str] = set()
        for ch in node.named_children:
            if ch.type == "index_signature":
                return (False, frozenset(), frozenset(), "open_index_signature")
            if ch.type in ("call_signature", "construct_signature"):
                return (False, frozenset(), frozenset(), "non_closed_props_type")
            if ch.type in ("property_signature", "method_signature"):
                if (nm := ch.child_by_field_name("name")) is not None:
                    pn = ts_node_text(nm, src).strip("'\"")
                    allowed.add(pn)
                    if not any(c.type == "?" or ts_node_text(c, src) == "?" for c in ch.children):
                        req.add(pn)
        return (True, frozenset(req), frozenset(allowed), "")
    if nt == "parenthesized_type" and node.named_children:
        return resolve_type_node(node.named_children[0], ctx, hop, visiting)
    if nt == "type_identifier":
        tname = ts_node_text(node, src)
        key = (ctx.filepath, tname)
        if key in visiting:
            return (False, frozenset(), frozenset(), "recursive_props_type")
        if tname in ctx.local_decls:
            return resolve_type_node(ctx.local_decls[tname], ctx, hop, visiting | {key})
        if hop == 0 and tname in ctx.imported:
            tgt_file, orig_name = ctx.imported[tname]
            if tgt_file not in ctx.parsed_extra:
                tsrc = ctx.extra_sources[tgt_file].encode("utf-8")
                tdecls, _, texp = collect_file_types(
                    tgt_file, parse_ts_tree(tgt_file, tsrc), tsrc, {}
                )
                ctx.parsed_extra[tgt_file] = (tdecls, texp, tsrc)
            tdecls, texp, tsrc = ctx.parsed_extra[tgt_file]
            if (loc := texp.get(orig_name)) and loc in tdecls:
                tgt_ctx = TsxTypeContext(
                    tgt_file, tsrc, tdecls, {}, ctx.extra_sources, ctx.parsed_extra
                )
                return resolve_type_node(tdecls[loc], tgt_ctx, 1, visiting | {key})
        return (False, frozenset(), frozenset(), "unresolved_props_type")
    if nt == "interface_declaration":
        if node.child_by_field_name("type_parameters") is not None:
            return (False, frozenset(), frozenset(), "non_closed_props_type")
        nm = node.child_by_field_name("name")
        vnext = visiting | ({(ctx.filepath, ts_node_text(nm, src))} if nm else frozenset())
        req_all: set[str] = set()
        allowed_all: set[str] = set()
        for ch in node.named_children:
            if ch.type == "extends_type_clause":
                if not ch.named_children:
                    return (False, frozenset(), frozenset(), "unresolved_props_type")
                for base in ch.named_children:
                    if base.type != "type_identifier":
                        return (False, frozenset(), frozenset(), "unresolved_props_type")
                    ok, breq, ballowed, rsn = resolve_type_node(base, ctx, hop, vnext)
                    if not ok:
                        return (False, frozenset(), frozenset(), rsn)
                    req_all |= breq
                    allowed_all |= ballowed
        bd = node.child_by_field_name("body")
        if bd is None:
            return (False, frozenset(), frozenset(), "unresolved_props_type")
        ok, breq, ballowed, rsn = resolve_type_node(bd, ctx, hop, vnext)
        if not ok:
            return (False, frozenset(), frozenset(), rsn)
        return (True, frozenset(req_all | breq), frozenset(allowed_all | ballowed), "")
    if nt == "type_alias_declaration":
        if node.child_by_field_name("type_parameters") is not None:
            return (False, frozenset(), frozenset(), "non_closed_props_type")
        val = node.child_by_field_name("value")
        if val is None:
            return (False, frozenset(), frozenset(), "unresolved_props_type")
        nm = node.child_by_field_name("name")
        vnext = visiting | ({(ctx.filepath, ts_node_text(nm, src))} if nm else frozenset())
        return resolve_type_node(val, ctx, hop, vnext)
    if nt == "intersection_type" and node.named_children:
        req_i: set[str] = set()
        allowed_i: set[str] = set()
        for br in node.named_children:
            ok, breq, ballowed, rsn = resolve_type_node(br, ctx, hop, visiting)
            if not ok:
                return (False, frozenset(), frozenset(), rsn)
            req_i |= breq
            allowed_i |= ballowed
        return (True, frozenset(req_i), frozenset(allowed_i), "")
    return (False, frozenset(), frozenset(), "non_closed_props_type")


def extract_fc_type_arg(
    var_decl: tree_sitter.Node, src: bytes
) -> tuple[tree_sitter.Node | None, str | None]:
    """Extract prop type node from React.FC<T> / FC<T>, or a non-FC abstention reason."""
    t_ann = var_decl.child_by_field_name("type")
    if t_ann is None or not t_ann.named_children:
        return (None, None)
    tn = t_ann.named_children[0]
    if tn.type == "generic_type":
        nm = tn.child_by_field_name("name")
        args = tn.child_by_field_name("type_arguments")
        if nm is not None and ts_node_text(nm, src) in _FC_NAMES:
            if args is not None and len(args.named_children) == 1:
                return (args.named_children[0], None)
            return (None, "unresolved_props_type")
    elif ts_node_text(tn, src) in _FC_NAMES:
        return (None, None)
    return (None, "non_closed_props_type")
