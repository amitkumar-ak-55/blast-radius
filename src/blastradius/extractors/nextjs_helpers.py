"""Shared Tree-sitter and URL helpers for Next.js / React extraction and resolution."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from blastradius.config_io import read_contained_config_bytes
from blastradius.extractors.models import ComponentPropSpec, NextRewrite

if TYPE_CHECKING:
    import tree_sitter

    from blastradius.indexer import FileFacts

TsFileResolver = Callable[[str, str], str | None]

_APP_ROUTER_FILES: frozenset[str] = frozenset({
    "layout",
    "page",
    "loading",
    "error",
    "middleware",
    "route",
})
_NEXT_PARAM_RE = re.compile(r"\[(?:\.\.\.)?([^\]]+)\]")
_REWRITE_CATCHALL_RE = re.compile(r":[A-Za-z0-9_]+\*")


def _text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8")


def _strip_quotes(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"', "`"):
        return raw[1:-1]
    return raw


def _callee(node: tree_sitter.Node, src_bytes: bytes) -> str | None:
    ntype = node.type
    if ntype in ("identifier", "property_identifier", "type_identifier", "this", "super"):
        return _text(node, src_bytes)
    if ntype == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None:
            left = _callee(obj, src_bytes)
            if left:
                return f"{left}.{_text(prop, src_bytes)}"
    if (
        ntype in ("parenthesized_expression", "await_expression", "non_null_expression")
        and node.named_children
    ):
        return _callee(node.named_children[0], src_bytes)
    return None


def _snippet_at(lines: list[str], ln: int) -> str:
    if not lines or ln < 1 or ln > len(lines):
        return ""
    return "\n".join(lines[ln - 1 : min(len(lines), ln + 1)])


def _detect_app_router_role(file_posix: str) -> str:
    base = posixpath.basename(file_posix)
    stem = base.split(".", 1)[0]
    if stem in _APP_ROUTER_FILES:
        return stem
    return ""


def _route_path_for_app_route(file_posix: str) -> str | None:
    """Convert `app/api/orders/[id]/route.ts` or `src/app/...` to `/api/orders/{id}`."""
    parts = file_posix.split("/")
    if not parts or not parts[-1].startswith("route."):
        return None
    if "app" not in parts[:-1]:
        return None
    app_idx = parts.index("app")
    route_segs: list[str] = []
    for seg in parts[app_idx + 1 : -1]:
        if seg.startswith("(") and seg.endswith(")"):
            continue
        route_segs.append(_NEXT_PARAM_RE.sub(r"{\1}", seg))
    return "/" + "/".join(route_segs)


def _collect_type_members(root: tree_sitter.Node, src_bytes: bytes) -> dict[str, tuple[str, ...]]:
    """Collect interface and object-type property names declared in the module."""
    members: dict[str, tuple[str, ...]] = {}

    def _props_from_object_type(body: tree_sitter.Node | None) -> tuple[str, ...]:
        if body is None:
            return ()
        names: list[str] = []
        for ch in body.named_children:
            if ch.type == "property_signature":
                name_node = ch.child_by_field_name("name")
                if name_node is not None:
                    names.append(_text(name_node, src_bytes))
        return tuple(names)

    for stmt in root.named_children:
        target = (
            stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
        )
        if target is None:
            continue
        if target.type == "interface_declaration":
            nm = target.child_by_field_name("name")
            body = target.child_by_field_name("body")
            if nm is not None:
                props = _props_from_object_type(body)
                if props:
                    members[_text(nm, src_bytes)] = props
        elif target.type == "type_alias_declaration":
            nm = target.child_by_field_name("name")
            val = target.child_by_field_name("value")
            if nm is not None and val is not None and val.type == "object_type":
                props = _props_from_object_type(val)
                if props:
                    members[_text(nm, src_bytes)] = props
    return members


def _extract_component_props(
    fn_node: tree_sitter.Node,
    comp_qname: str,
    type_members: dict[str, tuple[str, ...]],
    src_bytes: bytes,
) -> ComponentPropSpec | None:
    """Extract typed/destructured JSX prop names accepted by a React component."""
    params = fn_node.child_by_field_name("parameters")
    if params is None or not params.named_children:
        return None
    first_param = params.named_children[0]
    if first_param.type not in ("required_parameter", "optional_parameter"):
        return None

    props: list[str] = []
    props_type = ""
    pat = first_param.child_by_field_name("pattern")
    if pat is None:
        for ch in first_param.named_children:
            if ch.type in ("identifier", "object_pattern"):
                pat = ch
                break
    if pat is not None and pat.type == "object_pattern":
        for sub in pat.named_children:
            if sub.type == "shorthand_property_identifier_pattern":
                props.append(_text(sub, src_bytes))
            elif sub.type == "pair_pattern":
                key = sub.child_by_field_name("key")
                if key is not None:
                    props.append(_text(key, src_bytes))

    type_node = first_param.child_by_field_name("type")
    if type_node is None:
        for ch in first_param.named_children:
            if ch.type == "type_annotation":
                type_node = ch
                break
    if type_node is not None:
        for sub in type_node.named_children:
            if sub.type == "type_identifier":
                tname = _text(sub, src_bytes)
                props_type = tname
                for pname in type_members.get(tname, ()):
                    if pname not in props:
                        props.append(pname)
            elif sub.type == "object_type":
                for m in sub.named_children:
                    if m.type == "property_signature":
                        nm = m.child_by_field_name("name")
                        if nm is not None and _text(nm, src_bytes) not in props:
                            props.append(_text(nm, src_bytes))

    if not props and not props_type:
        return None
    return ComponentPropSpec(
        component_symbol=comp_qname,
        prop_names=tuple(sorted(set(props))),
        props_type=props_type,
    )


def _collect_str_consts(root: tree_sitter.Node, src_bytes: bytes) -> dict[str, str]:
    """Collect simple top-level string constants in a TS/JS config file."""
    consts: dict[str, str] = {}
    for stmt in root.named_children:
        target = (
            stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
        )
        if target is None or target.type not in ("lexical_declaration", "variable_declaration"):
            continue
        for ch in target.named_children:
            if ch.type != "variable_declarator":
                continue
            nm = ch.child_by_field_name("name")
            val = ch.child_by_field_name("value")
            if (
                nm is not None
                and nm.type == "identifier"
                and val is not None
                and val.type == "string"
            ):
                consts[_text(nm, src_bytes)] = _strip_quotes(_text(val, src_bytes)).strip()
    return consts


def _extract_rewrite_str(
    node: tree_sitter.Node,
    consts: dict[str, str],
    src_bytes: bytes,
    *,
    allow_dynamic_origin: bool,
) -> str:
    """Extract static rewrite source/destination path or origin-stripped path suffix."""
    if node.type == "string":
        return _strip_quotes(_text(node, src_bytes)).strip()
    if node.type == "identifier":
        return consts.get(_text(node, src_bytes), "")
    if node.type == "binary_expression":
        op = node.child_by_field_name("operator")
        lf, rt = node.child_by_field_name("left"), node.child_by_field_name("right")
        if op is not None and _text(op, src_bytes) == "+" and lf is not None and rt is not None:
            rval = _extract_rewrite_str(rt, consts, src_bytes, allow_dynamic_origin=False)
            lval = _extract_rewrite_str(lf, consts, src_bytes, allow_dynamic_origin=False)
            if lval and rval:
                return lval + rval
            if allow_dynamic_origin and rval.startswith("/"):
                return rval
        return ""
    if node.type == "template_string":
        children = [
            ch for ch in node.children if ch.type in ("string_fragment", "template_substitution")
        ]
        resolved_parts: list[str] = []
        last_sub_idx = -1
        for idx, ch in enumerate(children):
            if ch.type == "string_fragment":
                resolved_parts.append(_text(ch, src_bytes))
                continue
            inner = ch.named_children[0] if ch.named_children else None
            if inner is not None:
                sub_val = _extract_rewrite_str(
                    inner, consts, src_bytes, allow_dynamic_origin=False
                )
                if sub_val:
                    resolved_parts.append(sub_val)
                    continue
            last_sub_idx = idx
            resolved_parts.append("")
        if last_sub_idx == -1:
            return "".join(resolved_parts).strip()
        if not allow_dynamic_origin:
            return ""
        # Leading dynamic origin (${ORIGIN}/:path* or http://${HOST}:8080/:path*):
        # allow only when all text before the unresolved substitution is scheme/host and
        # the remaining suffix is purely static starting with '/'.
        before = "".join(resolved_parts[:last_sub_idx]).strip()
        after = "".join(resolved_parts[last_sub_idx + 1 :]).strip()
        if not after:
            return ""
        if before == "" or before in ("http://", "https://"):
            if after.startswith("/"):
                return after
            slash_idx = after.find("/")
            if slash_idx != -1 and before in ("http://", "https://"):
                return after[slash_idx:]
        return ""
    return ""


def _collect_rewrites_subtrees(
    root: tree_sitter.Node, src_bytes: bytes
) -> list[tree_sitter.Node]:
    """Return AST subtrees belonging strictly to ``rewrites`` config entries/methods."""
    top_defs: dict[str, tree_sitter.Node] = {}
    for stmt in root.named_children:
        target = (
            stmt.child_by_field_name("declaration") if stmt.type == "export_statement" else stmt
        )
        if target is None:
            continue
        if target.type in ("function_declaration", "generator_function_declaration"):
            nm = target.child_by_field_name("name")
            if nm is not None:
                top_defs[_text(nm, src_bytes)] = target
        elif target.type in ("lexical_declaration", "variable_declaration"):
            for d in target.named_children:
                if d.type == "variable_declarator":
                    nm = d.child_by_field_name("name")
                    val = d.child_by_field_name("value")
                    if nm is not None and nm.type == "identifier" and val is not None:
                        top_defs[_text(nm, src_bytes)] = val

    subtrees: list[tree_sitter.Node] = []
    stack = [root]
    while stack:
        cur = stack.pop()
        if cur.type == "method_definition":
            nm = cur.child_by_field_name("name")
            if nm is not None and _text(nm, src_bytes).strip() == "rewrites":
                subtrees.append(cur)
                continue
        elif cur.type == "pair":
            k = cur.child_by_field_name("key")
            v = cur.child_by_field_name("value")
            if (
                k is not None
                and v is not None
                and _strip_quotes(_text(k, src_bytes)).strip() == "rewrites"
            ):
                if v.type == "identifier":
                    target_def = top_defs.get(_text(v, src_bytes))
                    if target_def is not None:
                        subtrees.append(target_def)
                else:
                    subtrees.append(v)
                continue
        elif (
            cur.type == "shorthand_property_identifier"
            and _text(cur, src_bytes).strip() == "rewrites"
        ):
            target_def = top_defs.get("rewrites")
            if target_def is not None:
                subtrees.append(target_def)
            continue
        stack.extend(reversed(cur.named_children))
    return subtrees


def _extract_next_rewrites(
    root: tree_sitter.Node,
    file_posix: str,
    src_bytes: bytes,
) -> list[NextRewrite]:
    """Extract static ``{ source, destination }`` pairs inside ``rewrites`` blocks only."""
    rewrites: list[NextRewrite] = []
    if not posixpath.basename(file_posix).startswith("next.config."):
        return rewrites
    consts = _collect_str_consts(root, src_bytes)
    stack = _collect_rewrites_subtrees(root, src_bytes)
    while stack:
        cur = stack.pop()
        if cur.type == "object":
            src_val = ""
            dst_val = ""
            for ch in cur.named_children:
                if ch.type != "pair":
                    continue
                k = ch.child_by_field_name("key")
                v = ch.child_by_field_name("value")
                if k is None or v is None:
                    continue
                key = _strip_quotes(_text(k, src_bytes)).strip()
                if key == "source":
                    src_val = _extract_rewrite_str(
                        v, consts, src_bytes, allow_dynamic_origin=False
                    )
                elif key == "destination":
                    dst_val = _extract_rewrite_str(
                        v, consts, src_bytes, allow_dynamic_origin=True
                    )
            if src_val.startswith("/") and dst_val:
                rewrites.append(
                    NextRewrite(
                        source=src_val,
                        destination=dst_val,
                        file=file_posix,
                        line=cur.start_point.row + 1,
                    )
                )
        stack.extend(reversed(cur.named_children))
    return rewrites


def _unwrap_hoc(node: tree_sitter.Node, src_bytes: bytes) -> tree_sitter.Node | None:
    cur = node
    seen = False
    while cur.type == "call_expression":
        fn = cur.child_by_field_name("function")
        callee_name = _callee(fn, src_bytes) if fn is not None else None
        if callee_name not in ("memo", "React.memo", "forwardRef", "React.forwardRef"):
            return None
        args = cur.child_by_field_name("arguments")
        if args is None or not args.named_children:
            return None
        cur = args.named_children[0]
        seen = True
    if seen and cur.type in ("arrow_function", "function_expression"):
        return cur
    return None


def _extract_base_url(
    args: tree_sitter.Node | None,
    str_consts: dict[str, str],
    src_bytes: bytes,
) -> str | None:
    if args is None or not args.named_children:
        return None
    obj = args.named_children[0]
    if obj.type != "object":
        return None
    for prop in obj.named_children:
        if prop.type != "pair":
            continue
        k = prop.child_by_field_name("key")
        v = prop.child_by_field_name("value")
        if k is None or v is None:
            continue
        if _strip_quotes(_text(k, src_bytes)).strip() != "baseURL":
            continue
        if v.type in ("string", "template_string"):
            return _strip_quotes(_text(v, src_bytes)).strip()
        if v.type == "identifier":
            ident = _text(v, src_bytes)
            return str_consts[ident] if ident in str_consts else f"$ref:{ident}"
    return None


def _join_http_url(base_url: str, rel_path: str) -> str:
    """Combine an axios baseURL with a relative call path into a normalized '/' path."""
    cleaned_base = base_url.strip()
    if cleaned_base.startswith(("http://", "https://")):
        cleaned_base = urlparse(cleaned_base).path or "/"
    b = cleaned_base.strip("/")
    r = rel_path.strip("/")
    if not b and not r:
        return "/"
    if not b:
        return "/" + r
    if not r:
        return "/" + b
    return f"/{b}/{r}"


def _apply_rewrites_with_rules(
    path: str, rewrites: list[NextRewrite]
) -> list[tuple[str, NextRewrite]]:
    """Apply static next.config.* rewrite patterns, returning ``(rewritten_path, rule)`` pairs."""
    results: list[tuple[str, NextRewrite]] = []
    for rw in rewrites:
        src = rw.source.strip()
        dst = rw.destination.strip()
        if dst.startswith(("http://", "https://")):
            dst = urlparse(dst).path or "/"
        if src == path:
            results.append((dst, rw))
            continue
        m_src = _REWRITE_CATCHALL_RE.search(src)
        m_dst = _REWRITE_CATCHALL_RE.search(dst)
        if m_src is not None and m_dst is not None:
            src_prefix = src[: m_src.start()].rstrip("/")
            dst_prefix = dst[: m_dst.start()].rstrip("/")
            if path == src_prefix or path.startswith(src_prefix + "/"):
                tail = path[len(src_prefix) :]
                results.append(((dst_prefix + tail) or "/", rw))
    return results


def _apply_rewrites(path: str, rewrites: list[NextRewrite]) -> list[str]:
    """Apply static next.config.* rewrite patterns to an outbound HTTP path."""
    return [rewritten for rewritten, _ in _apply_rewrites_with_rules(path, rewrites)]


def load_contained_next_rewrites(repo_root: Path, cfg_path: Path) -> list[NextRewrite]:
    """Read and extract rewrites from a repo-contained ``next.config.*`` (<= 1 MiB)."""
    raw_bytes, reason = read_contained_config_bytes(repo_root, cfg_path)
    if reason is not None or raw_bytes is None:
        return []
    try:
        raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return []
    from blastradius.ts_parser import parse_ts_tree

    root_resolved = repo_root.resolve()
    try:
        rel_posix = cfg_path.resolve().relative_to(root_resolved).as_posix()
    except ValueError:
        return []
    tree = parse_ts_tree(rel_posix, raw_bytes)
    return _extract_next_rewrites(tree.root_node, rel_posix, raw_bytes)


def _resolve_const_value(
    base_url: str,
    from_file: str,
    file_facts: dict[str, FileFacts],
    resolve_ts_file: TsFileResolver,
) -> str:
    """Resolve `$ref:NAME` constants from local or imported module assignments."""
    if not base_url.startswith("$ref:"):
        return base_url
    ident = base_url[5:]
    facts = file_facts.get(from_file)
    if facts is None:
        return ""
    for imp in facts.imports:
        tgt_file = resolve_ts_file(from_file, imp.module)
        if tgt_file is None:
            continue
        for orig, alias in imp.names:
            if (alias or orig) == ident:
                tgt_facts = file_facts.get(tgt_file)
                if tgt_facts is None:
                    continue
                for assign in tgt_facts.assignments:
                    if assign.name == orig:
                        return assign.value_source.strip("'\"` ")
    return ""
