"""Alembic ``op.*`` migration reference extraction helpers."""

from __future__ import annotations

import ast

from blastradius.extractors.db_sql_helpers import (
    ast_const_str,
    ast_expr_name,
    ast_kw_node,
    ast_kw_str,
    extract_column_call_names,
    is_column_call,
)
from blastradius.extractors.models import DbTableRef

ALEMBIC_TABLE_METHODS: frozenset[str] = frozenset({"create_table", "drop_table", "rename_table"})
ALEMBIC_COLUMN_METHODS: frozenset[str] = frozenset({"add_column", "drop_column", "alter_column"})
ALEMBIC_INDEX_METHODS: frozenset[str] = frozenset({"create_index", "drop_index"})
ALEMBIC_EXTRA_METHODS: frozenset[str] = frozenset({
    "bulk_insert",
    "create_foreign_key",
    "drop_constraint",
    "create_unique_constraint",
})


def _arg_or_kw_str(call: ast.Call, idx: int, *kw_names: str) -> str | None:
    for kw_name in kw_names:
        val = ast_kw_str(call, kw_name)
        if val:
            return val
    if len(call.args) > idx:
        return ast_const_str(call.args[idx]) or ast_expr_name(call.args[idx])
    return None


def _column_name_from_arg(expr: ast.expr) -> str | None:
    literal = ast_const_str(expr)
    if literal:
        return literal
    if is_column_call(expr, ("Column",)):
        assert isinstance(expr, ast.Call)
        cols = extract_column_call_names(expr)
        return cols[0] if cols else None
    return ast_expr_name(expr)


def extract_alembic_refs(
    node: ast.Call,
    short: str,
    file_posix: str,
    caller_symbol: str,
) -> list[DbTableRef]:
    """Extract Alembic ``op.*`` migration references preserving table and column names."""
    refs: list[DbTableRef] = []
    line = node.lineno

    def add(table: str, col_name: str | None = None) -> None:
        refs.append(
            DbTableRef(
                table_name=table,
                column_name=col_name,
                caller_symbol=caller_symbol,
                file=file_posix,
                line=line,
                access_kind="migration",
            )
        )

    def add_cols(tbl_name: str, cols_node: ast.expr | None) -> None:
        added = False
        if isinstance(cols_node, (ast.List, ast.Tuple)):
            for elt in cols_node.elts:
                c_name = ast_const_str(elt)
                if c_name:
                    add(tbl_name, c_name)
                    added = True
        if not added:
            add(tbl_name, None)

    if short == "create_table":
        tbl = _arg_or_kw_str(node, 0, "table_name", "table")
        if tbl:
            add(tbl, None)
            for arg in node.args[1:]:
                if is_column_call(arg, ("Column",)):
                    assert isinstance(arg, ast.Call)
                    for col_item in extract_column_call_names(arg):
                        add(tbl, col_item)
        return refs

    if short == "drop_table":
        tbl = _arg_or_kw_str(node, 0, "table_name", "table")
        if tbl:
            add(tbl, None)
        return refs

    if short == "rename_table":
        old_tbl = _arg_or_kw_str(node, 0, "old_table_name", "table_name")
        new_tbl = _arg_or_kw_str(node, 1, "new_table_name")
        if old_tbl:
            add(old_tbl, None)
        if new_tbl and new_tbl != old_tbl:
            add(new_tbl, None)
        return refs

    if short in ALEMBIC_COLUMN_METHODS:
        tbl = _arg_or_kw_str(node, 0, "table_name", "table")
        if not tbl:
            return refs
        col_val: str | None = ast_kw_str(node, "column_name") or ast_kw_str(node, "column")
        if col_val is None:
            kw_col = ast_kw_node(node, "column")
            if kw_col is not None:
                col_val = _column_name_from_arg(kw_col)
        if col_val is None and len(node.args) > 1:
            col_val = _column_name_from_arg(node.args[1])
        add(tbl, col_val)
        new_col = ast_kw_str(node, "new_column_name")
        if new_col and new_col != col_val:
            add(tbl, new_col)
        return refs

    if short in ALEMBIC_INDEX_METHODS:
        tbl = ast_kw_str(node, "table_name") or (
            ast_const_str(node.args[1]) if len(node.args) > 1 else None
        )
        if not tbl:
            return refs
        cols_node = ast_kw_node(node, "columns") or (
            node.args[2] if short == "create_index" and len(node.args) > 2 else None
        )
        add_cols(tbl, cols_node)
        return refs

    if short == "bulk_insert":
        tbl = _arg_or_kw_str(node, 0, "table", "table_name")
        if tbl is None and node.args and isinstance(node.args[0], ast.Call) and node.args[0].args:
            tbl = ast_const_str(node.args[0].args[0])
        if tbl:
            add(tbl, None)
    elif short == "drop_constraint":
        tbl = _arg_or_kw_str(node, 1, "table_name", "table")
        if tbl:
            add(tbl, None)
    elif short == "create_unique_constraint":
        tbl = _arg_or_kw_str(node, 1, "table_name", "table")
        if tbl:
            add_cols(
                tbl,
                ast_kw_node(node, "columns") or (node.args[2] if len(node.args) > 2 else None),
            )
    elif short == "create_foreign_key":
        src = _arg_or_kw_str(node, 1, "source_table")
        ref_tbl = _arg_or_kw_str(node, 2, "referent_table")
        if src:
            add_cols(
                src,
                ast_kw_node(node, "local_cols") or (node.args[3] if len(node.args) > 3 else None),
            )
        if ref_tbl:
            add_cols(
                ref_tbl,
                ast_kw_node(node, "remote_cols") or (node.args[4] if len(node.args) > 4 else None),
            )
    return refs
