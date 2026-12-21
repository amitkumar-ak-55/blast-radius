"""Bounded Next.js App Router catch-all API proxy route extraction."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from blastradius.extractors.models import NextRewrite
from blastradius.extractors.nextjs_proxy_scope import (
    STATIC_TEMPLATE_CHILD_TYPES,
    direct_calls as _iter_calls_in,
    exported_handler_functions,
    function_variable_inits,
    helper_param_provenance,
    module_function_defs,
    module_variable_inits,
    node_text as _text,
    reachable_functions,
    suffix_is_query_only as _suffix_is_query_only,
    suffix_nodes_are_query_only as _suffix_nodes_are_query_only,
    template_suffix as _template_suffix,
)

if TYPE_CHECKING:
    import tree_sitter

_CATCHALL_SEG_RE = re.compile(r"^\[(?:\[\.\.\.|\.\.\.)([A-Za-z_][A-Za-z0-9_]*)\]\]?$")
_SCHEME_ORIGIN_RE = re.compile(r"^https?://[^/]+")


def _strip_quotes(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"', "`"):
        return raw[1:-1]
    return raw


def _unwrap_expr(node: tree_sitter.Node) -> tree_sitter.Node:
    cur = node
    while cur.type in (
        "parenthesized_expression",
        "non_null_expression",
        "as_expression",
        "type_assertion",
    ):
        if not cur.named_children:
            break
        cur = cur.named_children[0]
    return cur


def parse_app_router_catchall(file_posix: str) -> tuple[str, str] | None:
    """Return ``(prefix_path, param_name)`` for an App Router catch-all route file."""
    parts = file_posix.split("/")
    if len(parts) < 4:
        return None
    stem, sep, ext = parts[-1].partition(".")
    if not sep or stem != "route" or ext not in ("ts", "tsx", "js", "jsx", "mjs", "cjs"):
        return None
    match = _CATCHALL_SEG_RE.match(parts[-2])
    if match is None or "app" not in parts[:-2]:
        return None
    app_idx = max(i for i, part in enumerate(parts[:-2]) if part == "app")
    prefix_segs: list[str] = []
    for seg in parts[app_idx + 1 : -2]:
        if seg.startswith("(") and seg.endswith(")"):
            continue
        if seg.startswith("["):
            return None
        prefix_segs.append(seg)
    if not prefix_segs:
        return None
    return "/" + "/".join(prefix_segs), match.group(1)


def _is_param_join(
    node: tree_sitter.Node,
    param_name: str,
    var_inits: dict[str, list[tree_sitter.Node]],
    src_bytes: bytes,
    depth: int = 0,
    trusted_params: frozenset[str] = frozenset(),
) -> bool:
    cur = _unwrap_expr(node)
    if cur.type == "identifier":
        if depth >= 3:
            return False
        ident = _text(cur, src_bytes)
        return any(
            _is_param_join(rhs, param_name, var_inits, src_bytes, depth + 1, trusted_params)
            for rhs in var_inits.get(ident, ())
        )
    if cur.type != "call_expression":
        return False
    fn = cur.child_by_field_name("function")
    args = cur.child_by_field_name("arguments")
    if (
        fn is None
        or fn.type != "member_expression"
        or args is None
        or len(args.named_children) != 1
    ):
        return False
    prop = fn.child_by_field_name("property")
    if prop is None or _text(prop, src_bytes) != "join":
        return False
    sep_node = _unwrap_expr(args.named_children[0])
    if sep_node.type not in ("string", "template_string"):
        return False
    if _strip_quotes(_text(sep_node, src_bytes)) != "/":
        return False
    obj = fn.child_by_field_name("object")
    if obj is None:
        return False
    obj = _unwrap_expr(obj)
    if obj.type == "identifier":
        obj_name = _text(obj, src_bytes)
        if obj_name in trusted_params:
            return obj_name not in var_inits
        if trusted_params:
            return False
        if obj_name != param_name:
            return False
        source = src_bytes.decode("utf-8", errors="replace")
        pattern = (
            rf"\b(?:const|let|var)\s*\{{[^}}]*\b{re.escape(param_name)}\b[^}}]*\}}"
            r"\s*=\s*(?:await\s+)?(?:\w+\.)?params\b"
        )
        return re.search(pattern, source) is not None
    if obj.type == "member_expression":
        tail = obj.child_by_field_name("property")
        receiver = obj.child_by_field_name("object")
        if tail is None or receiver is None or _text(tail, src_bytes) != param_name:
            return False
        recv = _unwrap_expr(receiver)
        if recv.type == "await_expression" and recv.named_children:
            awaited = _unwrap_expr(recv.named_children[0])
            if awaited.type == "identifier" and _text(awaited, src_bytes) == "params":
                return True
            if awaited.type == "member_expression":
                a_prop = awaited.child_by_field_name("property")
                return a_prop is not None and _text(a_prop, src_bytes) == "params"
            return False
        return _text(recv, src_bytes) == "params"
    return False


def _dest_prefix_from_parts(parts: list[str | None], prefix_path: str) -> str | None:
    """Inspect parts before `<param>.join("/")` and return stripped dest prefix or None."""
    dyn_indices = [i for i, part in enumerate(parts) if part is None]
    if len(dyn_indices) > 1:
        return None
    if not dyn_indices:
        static_after_origin = _SCHEME_ORIGIN_RE.sub(
            "", "".join(p for p in parts if p is not None)
        )
    else:
        dyn_idx = dyn_indices[0]
        leading = "".join(p for p in parts[:dyn_idx] if p is not None).strip()
        if leading not in ("", "http://", "https://"):
            return None
        static_after_origin = "".join(p for p in parts[dyn_idx + 1 :] if p is not None)
        if leading == "" and not static_after_origin.startswith("/"):
            return None
        slash_idx = static_after_origin.find("/")
        if slash_idx == -1:
            return None
        static_after_origin = static_after_origin[slash_idx:]
    if "?" in static_after_origin or "#" in static_after_origin:
        return None
    if not static_after_origin.endswith("/"):
        return None
    dest_prefix = static_after_origin.rstrip("/")
    if dest_prefix == prefix_path or dest_prefix.startswith(prefix_path + "/"):
        return None
    return dest_prefix


def _flatten_plus(node: tree_sitter.Node) -> list[tree_sitter.Node]:
    cur = _unwrap_expr(node)
    if cur.type == "binary_expression":
        lf = cur.child_by_field_name("left")
        rt = cur.child_by_field_name("right")
        if lf is not None and rt is not None:
            return [*_flatten_plus(lf), *_flatten_plus(rt)]
    return [cur]


def _extract_proxy_dest_from_url(
    node: tree_sitter.Node,
    prefix_path: str,
    param_name: str,
    var_inits: dict[str, list[tree_sitter.Node]],
    src_bytes: bytes,
    depth: int = 0,
    trusted_params: frozenset[str] = frozenset(),
) -> tuple[str, int] | None:
    cur = _unwrap_expr(node)
    if cur.type == "identifier":
        if depth >= 4:
            return None
        for rhs in var_inits.get(_text(cur, src_bytes), ()):
            hit = _extract_proxy_dest_from_url(
                rhs, prefix_path, param_name, var_inits, src_bytes, depth + 1, trusted_params
            )
            if hit is not None:
                return hit
        return None
    if cur.type == "new_expression":
        ctor = cur.child_by_field_name("constructor")
        args = cur.child_by_field_name("arguments")
        if ctor is not None and _text(ctor, src_bytes) == "URL" and args and args.named_children:
            return _extract_proxy_dest_from_url(
                args.named_children[0], prefix_path, param_name, var_inits,
                src_bytes, depth + 1, trusted_params,
            )
        return None
    if cur.type == "template_string":
        parts: list[str | None] = []
        children = list(cur.children)
        for idx, ch in enumerate(children):
            if ch.type in STATIC_TEMPLATE_CHILD_TYPES:
                parts.append(_text(ch, src_bytes))
            elif ch.type == "template_substitution":
                inner = ch.named_children[0] if ch.named_children else None
                if inner is not None and _is_param_join(
                    inner, param_name, var_inits, src_bytes,
                    trusted_params=trusted_params,
                ):
                    dest_prefix = _dest_prefix_from_parts(parts, prefix_path)
                    if dest_prefix is None:
                        return None
                    suffix = _template_suffix(children, idx + 1, src_bytes)
                    if not _suffix_is_query_only(suffix):
                        return None
                    return dest_prefix, cur.start_point.row + 1
                parts.append(None)
        return None
    if cur.type == "binary_expression":
        op = cur.child_by_field_name("operator")
        if op is None or _text(op, src_bytes) != "+":
            return None
        parts_b: list[str | None] = []
        items = _flatten_plus(cur)
        for idx, item in enumerate(items):
            if _is_param_join(
                item, param_name, var_inits, src_bytes,
                trusted_params=trusted_params,
            ):
                dest_prefix = _dest_prefix_from_parts(parts_b, prefix_path)
                if dest_prefix is None:
                    return None
                if not _suffix_nodes_are_query_only(items[idx + 1 :], src_bytes):
                    return None
                return dest_prefix, cur.start_point.row + 1
            if item.type == "string":
                parts_b.append(_strip_quotes(_text(item, src_bytes)))
            else:
                parts_b.append(None)
        return None
    return None


def extract_app_router_proxy_rewrites(
    root: tree_sitter.Node,
    file_posix: str,
    src_bytes: bytes,
) -> list[NextRewrite]:
    """Emit app-scoped proxy strip rules for Next.js catch-all ``fetch`` forwarders."""
    parsed = parse_app_router_catchall(file_posix)
    if parsed is None:
        return []
    handlers = exported_handler_functions(root, src_bytes)
    if not handlers:
        return []
    prefix_path, param_name = parsed
    module_inits = module_variable_inits(root, src_bytes)
    mod_defs = module_function_defs(root, src_bytes)
    unit_funcs = reachable_functions(handlers, mod_defs, src_bytes)
    trusted_by_func = helper_param_provenance(handlers, mod_defs, param_name, src_bytes)
    rewrites: list[NextRewrite] = []
    seen: set[tuple[str, str, int]] = set()
    for func in unit_funcs:
        var_inits = {**module_inits, **function_variable_inits(func, src_bytes)}
        for cur in _iter_calls_in(func):
            fn = cur.child_by_field_name("function")
            args = cur.child_by_field_name("arguments")
            if (
                fn is None
                or _text(fn, src_bytes) != "fetch"
                or not args
                or not args.named_children
            ):
                continue
            hit = _extract_proxy_dest_from_url(
                args.named_children[0], prefix_path, param_name, var_inits, src_bytes,
                trusted_params=frozenset(
                    trusted_by_func.get((func.start_byte, func.end_byte), ())
                ),
            )
            if hit is None:
                continue
            dest_prefix, _expr_line = hit
            line_no = cur.start_point.row + 1
            source = f"{prefix_path}/:path*"
            destination = f"{dest_prefix}/:path*"
            key = (source, destination, line_no)
            if key in seen:
                continue
            seen.add(key)
            rewrites.append(
                NextRewrite(
                    source=source,
                    destination=destination,
                    file=file_posix,
                    line=line_no,
                )
            )
    return rewrites
