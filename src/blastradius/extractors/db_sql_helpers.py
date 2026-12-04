"""Shared AST, SQL, ORM-schema, and Alembic helpers for database contracts."""

from __future__ import annotations

import ast
import re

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


def _strip_identifier(part: str) -> str:
    return part.strip().strip('"\'`[]')


def normalize_table_name(name: str) -> str:
    """Canonical table key preserving an explicit schema qualifier."""
    parts = [_strip_identifier(part) for part in name.strip().split(".")]
    parts = [part for part in parts if part]
    if not parts:
        return ""
    return ".".join(parts[-2:]).lower()


def extract_sql_table_names(sql: str) -> list[str]:
    """Return deduplicated table names referenced in a SQL string."""
    if not SQL_DML_DDL_RE.search(sql):
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _SQL_KEYWORD_RE.finditer(sql):
        table_name = normalize_table_name(match.group(1))
        if table_name and table_name not in seen:
            seen.add(table_name)
            found.append(table_name)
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


def _extract_sa_schema(node: ast.ClassDef) -> str | None:
    for stmt in node.body:
        if not isinstance(stmt, ast.Assign):
            continue
        if not any(isinstance(t, ast.Name) and t.id == "__table_args__" for t in stmt.targets):
            continue
        val = stmt.value
        if isinstance(val, ast.Tuple) and val.elts and isinstance(val.elts[-1], ast.Dict):
            val = val.elts[-1]
        if isinstance(val, ast.Dict):
            for k, v in zip(val.keys, val.values, strict=True):
                if k is not None and ast_const_str(k) == "schema":
                    schema = ast_const_str(v)
                    if schema and schema.strip():
                        return schema.strip()
    return None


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
    schema = _extract_sa_schema(node)
    if tablename_value and tablename_value.strip():
        tbl = tablename_value.strip()
        return (f"{schema}.{tbl}" if schema and "." not in tbl else tbl), False
    if sqlmodel_base:
        if not _has_sqlmodel_table_true(node):
            return None, False
        tbl = node.name.lower()
        return (f"{schema}.{tbl}" if schema else tbl), False
    if any(is_sqlalchemy_base(b) for b in node.bases) and has_markers:
        tbl = node.name.lower()
        return (f"{schema}.{tbl}" if schema else tbl), False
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
