"""Shared AST, SQL, ORM-schema, and Alembic helpers for database contracts."""

from __future__ import annotations

import ast
import re

from blastradius.extractors.models import DbTableRef

_SQL_KEYWORD_RE = re.compile(
    r"\b(?:FROM|JOIN|INTO|UPDATE|ALTER\s+TABLE|TRUNCATE\s+TABLE)\s+"
    r"([`\"']?[A-Za-z_][A-Za-z0-9_]*(?:\.[`\"']?[A-Za-z_][A-Za-z0-9_]*[`\"']?)?[`\"']?)",
    re.IGNORECASE,
)
SQL_DML_DDL_RE = re.compile(
    r"\b(?:SELECT|INSERT|UPDATE|DELETE|ALTER|TRUNCATE|CREATE|DROP)\b",
    re.IGNORECASE,
)
RAW_SQL_SINKS: frozenset[str] = frozenset({
    "text",
    "execute",
    "executemany",
    "executescript",
    "exec_driver_sql",
    "fetch",
    "fetchrow",
    "fetchval",
    "fetchall",
    "fetchone",
    "raw",
})
ALEMBIC_TABLE_METHODS: frozenset[str] = frozenset({"create_table", "drop_table", "rename_table"})
ALEMBIC_COLUMN_METHODS: frozenset[str] = frozenset({"add_column", "drop_column", "alter_column"})
ALEMBIC_INDEX_METHODS: frozenset[str] = frozenset({"create_index", "drop_index"})

_SQLALCHEMY_BASES: frozenset[str] = frozenset({
    "Base",
    "DeclarativeBase",
    "DeclarativeMeta",
    "SQLModel",
    "Model",
})
_SQLALCHEMY_DOTTED_BASES: frozenset[str] = frozenset({
    "db.Model",
    "sqlalchemy.orm.DeclarativeBase",
    "sqlalchemy.ext.declarative.DeclarativeBase",
    "sqlmodel.SQLModel",
})


def extract_sql_table_names(sql: str) -> list[str]:
    """Return deduplicated table names referenced in a SQL string."""
    if not SQL_DML_DDL_RE.search(sql):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _SQL_KEYWORD_RE.finditer(sql):
        raw_ident = match.group(1)
        part = raw_ident.split(".")[-1].strip('"`\'')
        if part and part not in seen:
            seen.add(part)
            found.append(part)
    return found


def ast_const_str(node: ast.expr) -> str | None:
    """Return string value for constant literals or concatenated constant literals."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = ast_const_str(node.left)
        right = ast_const_str(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def ast_expr_name(node: ast.expr) -> str | None:
    """Return dotted identifier path for Name / Attribute nodes."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parts: list[str] = []
        cur: ast.expr = node
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def ast_kw_node(call: ast.Call, name: str) -> ast.expr | None:
    """Return value expression node for keyword argument ``name``."""
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def ast_kw_str(call: ast.Call, name: str) -> str | None:
    """Return constant string value for keyword argument ``name``."""
    val = ast_kw_node(call, name)
    return ast_const_str(val) if val is not None else None


def extract_column_call_names(call: ast.Call) -> list[str]:
    """Return explicit column name(s) from Column(...) or mapped_column(...)."""
    names: list[str] = []
    kw_name = ast_kw_str(call, "name")
    if kw_name:
        names.append(kw_name)
    if call.args:
        arg0 = ast_const_str(call.args[0])
        if arg0 and arg0 not in names:
            names.append(arg0)
    return names


def is_column_call(node: ast.expr | None, target_names: tuple[str, ...]) -> bool:
    """Return True if node is a Call targeting one of ``target_names`` (bare or dotted)."""
    if not isinstance(node, ast.Call):
        return False
    name = ast_expr_name(node.func)
    if not name:
        return False
    return name.rsplit(".", 1)[-1] in target_names


def _is_sqlmodel_base(base: ast.expr) -> bool:
    name = ast_expr_name(base)
    return bool(name and name.rsplit(".", 1)[-1] == "SQLModel")


def _has_sqlmodel_table_true(node: ast.ClassDef) -> bool:
    return any(
        kw.arg == "table" and isinstance(kw.value, ast.Constant) and kw.value.value is True
        for kw in node.keywords
    )


def _is_abstract_model(node: ast.ClassDef) -> bool:
    for stmt in node.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__abstract__":
                    return isinstance(stmt.value, ast.Constant) and stmt.value.value is True
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "__abstract__":
                return (
                    stmt.value is not None
                    and isinstance(stmt.value, ast.Constant)
                    and stmt.value.value is True
                )
    return False


def is_mapped_annotation(ann: ast.expr | None) -> bool:
    """Return True if type annotation represents SQLAlchemy ``Mapped[...]``."""
    if ann is None:
        return False
    name = ast_expr_name(ann)
    if name and name.rsplit(".", 1)[-1] == "Mapped":
        return True
    if isinstance(ann, ast.Subscript):
        outer = ast_expr_name(ann.value)
        return bool(outer and outer.rsplit(".", 1)[-1] == "Mapped")
    return False


def is_sqlalchemy_base(base: ast.expr) -> bool:
    """Return True if class base inherits from a known SQLAlchemy/SQLModel base."""
    name = ast_expr_name(base)
    return bool(name and (name in _SQLALCHEMY_BASES or name in _SQLALCHEMY_DOTTED_BASES))


def has_sa_class_markers(node: ast.ClassDef) -> bool:
    """Return True if ClassDef contains SQLAlchemy column or ``__tablename__`` markers."""
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "__tablename__" or is_mapped_annotation(stmt.annotation):
                return True
            if is_column_call(stmt.value, ("mapped_column", "Column")):
                return True
        elif isinstance(stmt, ast.Assign):
            if any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in stmt.targets):
                return True
            if is_column_call(stmt.value, ("Column", "mapped_column")):
                return True
    return False


def resolve_sa_table_name(node: ast.ClassDef, has_markers: bool) -> tuple[str | None, bool]:
    """Return ``(table_name, is_dynamic_blind_spot)`` for a SQLAlchemy/SQLModel class."""
    if _is_abstract_model(node):
        return None, False
    sqlmodel_base = any(_is_sqlmodel_base(b) for b in node.bases)
    if not (any(is_sqlalchemy_base(b) for b in node.bases) or has_markers or sqlmodel_base):
        return None, False

    tablename_value: str | None = None
    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if stmt.target.id == "__tablename__" and stmt.value is not None:
                tablename_value = ast_const_str(stmt.value)
                if tablename_value is None:
                    return None, True
        elif isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "__tablename__":
                    tablename_value = ast_const_str(stmt.value)
                    if tablename_value is None:
                        return None, True
    if tablename_value and tablename_value.strip():
        return tablename_value.strip(), False
    if sqlmodel_base:
        return (node.name.lower(), False) if _has_sqlmodel_table_true(node) else (None, False)
    if any(is_sqlalchemy_base(b) for b in node.bases) and has_markers:
        return node.name.lower(), False
    return None, False


def extract_sa_columns(node: ast.ClassDef) -> list[str]:
    """Extract column names (attr name + explicit SQL Column/mapped_column name)."""
    columns: list[str] = []

    def add_col(col_name: str) -> None:
        if col_name and col_name not in columns:
            columns.append(col_name)

    for stmt in node.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            attr = stmt.target.id
            if attr.startswith("_") or attr == "__tablename__":
                continue
            if is_column_call(stmt.value, ("relationship",)):
                continue
            is_mapped = is_mapped_annotation(stmt.annotation)
            is_col_call = is_column_call(stmt.value, ("mapped_column", "Column", "Field"))
            if not (is_mapped or is_col_call):
                continue
            add_col(attr)
            if isinstance(stmt.value, ast.Call):
                for explicit in extract_column_call_names(stmt.value):
                    add_col(explicit)
        elif isinstance(stmt, ast.Assign):
            if not is_column_call(stmt.value, ("Column", "mapped_column")):
                continue
            assert isinstance(stmt.value, ast.Call)
            explicit_names = extract_column_call_names(stmt.value)
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                    add_col(tgt.id)
                    for explicit in explicit_names:
                        add_col(explicit)
    return columns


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
        added_col = False
        if isinstance(cols_node, (ast.List, ast.Tuple)):
            for elt in cols_node.elts:
                c_name = ast_const_str(elt)
                if c_name:
                    add(tbl, c_name)
                    added_col = True
        if not added_col:
            add(tbl, None)
    return refs
