"""Tree-sitter TypeScript/TSX blind-spot extraction."""

from __future__ import annotations

from typing import TYPE_CHECKING

from blastradius.extractors.db_sql_helpers import SQL_DML_DDL_RE
from blastradius.extractors.models import (
    HTTP_VERBS,
    BlindSpot,
    finalize_blind_spots,
    line_snippet,
)

if TYPE_CHECKING:
    import tree_sitter


def _ts_text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8")


def _ts_callee(node: tree_sitter.Node, src_bytes: bytes) -> str | None:
    ntype = node.type
    if ntype in ("identifier", "property_identifier", "import", "this", "super"):
        return _ts_text(node, src_bytes)
    if ntype == "member_expression":
        obj = node.child_by_field_name("object")
        prop = node.child_by_field_name("property")
        if obj is not None and prop is not None:
            left = _ts_callee(obj, src_bytes)
            if left:
                return f"{left}.{_ts_text(prop, src_bytes)}"
    if (
        ntype in ("parenthesized_expression", "await_expression", "non_null_expression")
        and node.named_children
    ):
        return _ts_callee(node.named_children[0], src_bytes)
    return None


def extract_ts_blind_spots(
    root: tree_sitter.Node,
    file_posix: str,
    mod_prefix: str,
    src_bytes: bytes,
    lines: list[str],
) -> tuple[BlindSpot, ...]:
    """Detect TS/TSX `: any`, `as any`, dynamic `import()`, lazy, spreads, and URLs."""
    spots: list[BlindSpot] = []
    dynamic_import_names: set[str] = set()

    for ch in root.named_children:
        if ch.type == "import_statement":
            src_node = ch.child_by_field_name("source")
            src_val = _ts_text(src_node, src_bytes).strip("'\"") if src_node is not None else ""
            if src_val == "next/dynamic":
                clause = next((c for c in ch.named_children if c.type == "import_clause"), None)
                if clause is not None:
                    for sub in clause.named_children:
                        if sub.type == "identifier":
                            dynamic_import_names.add(_ts_text(sub, src_bytes))

    def _enclosing(scope_stack: list[str]) -> str:
        return f"{mod_prefix}.{'.'.join(scope_stack)}" if scope_stack else mod_prefix

    def _add(line: int, kind: str, severity: str, scope_stack: list[str]) -> None:
        spots.append(
            BlindSpot(
                file=file_posix,
                enclosing_symbol=_enclosing(scope_stack),
                line=line,
                kind=kind,
                snippet=line_snippet(lines, line),
                severity=severity,
            )
        )

    def _walk(
        node: tree_sitter.Node,
        scope_stack: list[str],
        kind_stack: list[str],
    ) -> None:
        ntype = node.type
        if ntype in ("function_declaration", "generator_function_declaration"):
            name_node = node.child_by_field_name("name")
            name = _ts_text(name_node, src_bytes) if name_node is not None else "default"
            pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
            next_scope = (
                [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
            )
            next_kind = [*kind_stack, "function"]
            for ch in node.children:
                _walk(ch, next_scope, next_kind)
            return

        if ntype in ("class_declaration", "abstract_class_declaration"):
            name_node = node.child_by_field_name("name")
            name = _ts_text(name_node, src_bytes) if name_node is not None else "default"
            pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
            next_scope = (
                [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
            )
            next_kind = [*kind_stack, "class"]
            for ch in node.children:
                _walk(ch, next_scope, next_kind)
            return

        if ntype == "method_definition":
            name_node = node.child_by_field_name("name")
            name = _ts_text(name_node, src_bytes) if name_node is not None else ""
            if name:
                next_scope = [*scope_stack, name]
                next_kind = [*kind_stack, "method"]
                for ch in node.children:
                    _walk(ch, next_scope, next_kind)
                return

        if ntype == "variable_declarator":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if (
                name_node is not None
                and name_node.type == "identifier"
                and val_node is not None
                and val_node.type in ("arrow_function", "function_expression")
            ):
                name = _ts_text(name_node, src_bytes)
                pushed_locals = bool(kind_stack and kind_stack[-1] in ("function", "method"))
                next_scope = (
                    [*scope_stack, "<locals>", name] if pushed_locals else [*scope_stack, name]
                )
                next_kind = [*kind_stack, "function"]
                for ch in node.children:
                    _walk(ch, next_scope, next_kind)
                return

        if ntype == "predefined_type" and _ts_text(node, src_bytes) == "any":
            _add(node.start_point.row + 1, "ts_any", "medium", scope_stack)
        elif ntype == "jsx_expression":
            if any(ch.type == "spread_element" for ch in node.named_children):
                _add(node.start_point.row + 1, "jsx_prop_spread", "medium", scope_stack)
        elif ntype == "call_expression":
            fn = node.child_by_field_name("function")
            args = node.child_by_field_name("arguments")
            ln = node.start_point.row + 1
            if fn is not None:
                callee = _ts_callee(fn, src_bytes) or ""
                short = callee.rsplit(".", 1)[-1]
                if fn.type == "import" or callee == "import":
                    if args is not None and args.named_children:
                        arg0 = args.named_children[0]
                        if arg0.type != "string":
                            _add(ln, "dynamic_import", "high", scope_stack)
                    else:
                        _add(ln, "dynamic_import", "high", scope_stack)
                elif callee == "React.lazy" or callee == "lazy" or callee in dynamic_import_names:
                    _add(ln, "dynamic_lazy_component", "medium", scope_stack)
                elif callee in ("fetch", "axios") or (
                    callee.startswith("axios.")
                    and callee.rsplit(".", 1)[-1].lower() in HTTP_VERBS
                ):
                    if args is not None and args.named_children:
                        arg0 = args.named_children[0]
                        if arg0.type == "template_string":
                            raw_t = _ts_text(arg0, src_bytes).strip("`")
                            if not raw_t.startswith("/"):
                                _add(ln, "computed_url", "medium", scope_stack)
                        elif arg0.type != "string":
                            _add(ln, "computed_url", "medium", scope_stack)
                # Raw SQL through client.query(...) / client.raw(...) with an
                # interpolated template string or string concat containing SQL.
                elif short in ("query", "raw") and args is not None and args.named_children:
                    arg0 = args.named_children[0]
                    has_subst = arg0.type == "template_string" and any(
                        ch.type == "template_substitution" for ch in arg0.named_children
                    )
                    if (has_subst or arg0.type == "binary_expression") and SQL_DML_DDL_RE.search(
                        _ts_text(arg0, src_bytes)
                    ):
                        _add(ln, "dynamic_sql", "high", scope_stack)
                # Unsafe Prisma raw SQL tagged templates are parsed as
                # call_expression (tag`...`) by tree-sitter-typescript:
                # prisma.$queryRawUnsafe`SELECT * FROM ...`
                elif callee.rsplit(".", 1)[-1] in ("$queryRawUnsafe", "$executeRawUnsafe"):
                    _add(ln, "dynamic_sql", "high", scope_stack)

        for ch in node.children:
            _walk(ch, scope_stack, kind_stack)

    _walk(root, [], [])
    return finalize_blind_spots(spots)
